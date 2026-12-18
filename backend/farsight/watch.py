"""Watches the systemd units (realm up/down, exits, crashes with backtraces), module health, disk
space, and runs the daily retention job."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time

from .alerts import Alerts
from .config import Config
from .feed import RealmFeed
from .store import Store, now_ms

log = logging.getLogger("farsight.watch")

EXIT_RE = re.compile(r"Main process exited, code=(\w+), status=(\d+)(?:/(\w+))?")
CRASH_SIGNALS = {"SEGV", "ABRT", "BUS", "FPE", "ILL", "TRAP", "SYS"}
UNIT_PROPS = "ActiveState,SubState,MainPID,NRestarts,ExecMainStartTimestamp,Result"
MODULE_GRACE_S = 240  # a worldserver needs about a minute to load; give the module time to come up
DOWN_ALERT_S = 60


async def run_cmd(*args: str, timeout: float = 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "timeout"
    return proc.returncode, out.decode("utf-8", "replace")


def classify_exit(code: str, status: int, sig: str | None) -> str:
    if code == "exited":
        return {0: "shutdown", 2: "restart"}.get(status, "error_exit")
    if code == "dumped":
        return "crash"
    if code == "killed":
        if sig in CRASH_SIGNALS:
            return "crash"
        return "killed"
    return "unknown"


class Watcher:
    def __init__(self, cfg: Config, store: Store, alerts: Alerts, feeds: dict[str, RealmFeed]):
        self.cfg, self.store, self.alerts, self.feeds = cfg, store, alerts, feeds
        self.units: dict[str, dict] = {}
        self.unit_realm = {r.unit: k for k, r in cfg.realms.items() if r.unit}
        if cfg.auth_unit:
            self.unit_realm[cfg.auth_unit] = "auth"
        self._down_since: dict[str, float] = {}
        self._active_since: dict[str, float] = {}
        self._pid: dict[str, str] = {}
        self.disk: dict = {}
        self.last_prune: dict | None = store.get_meta("retention.last", None)

    def tasks(self) -> list:
        return [self.poll_units(), self.follow_journal(), self.poll_module_health(),
                self.disk_and_retention()]

    # ---------- unit state ----------
    async def poll_units(self) -> None:
        while True:
            for unit, realm in self.unit_realm.items():
                rc, out = await run_cmd("systemctl", "show", "-p", UNIT_PROPS, unit, timeout=10)
                props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
                props["unit"] = unit
                self.units[unit] = props
                now = time.time()
                active = props.get("ActiveState") == "active"
                if active:
                    if self._pid.get(unit) != props.get("MainPID"):
                        self._pid[unit] = props.get("MainPID")
                        self._active_since[unit] = now
                    self._down_since.pop(unit, None)
                    self.alerts.resolve("realm_down", realm)
                else:
                    self._active_since.pop(unit, None)
                    since = self._down_since.setdefault(unit, now)
                    rcfg = self.cfg.realms.get(realm)
                    if rcfg is not None and rcfg.on_demand:
                        pass   # started only for sweeps: being stopped is normal (crashes still alert)
                    elif now - since >= DOWN_ALERT_S:
                        what = "authserver" if realm == "auth" else f"{realm} worldserver"
                        self.alerts.raise_("realm_down", realm, "critical",
                                           f"{what} is {props.get('ActiveState')} ({props.get('SubState')})",
                                           {"unit": unit, "result": props.get("Result"),
                                            "down_since": int(since * 1000)})
            await asyncio.sleep(5)

    def active_for_s(self, unit: str) -> float | None:
        s = self._active_since.get(unit)
        return None if s is None else time.time() - s

    # ---------- exits and crashes ----------
    async def follow_journal(self) -> None:
        args = ["journalctl", "-f", "-o", "json", "--since", "now", "--no-pager"]
        for u in self.unit_realm:
            args += ["-u", u]
        while True:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL, limit=2**22)
            try:
                async for raw in proc.stdout:
                    try:
                        e = json.loads(raw)
                    except ValueError:
                        continue
                    if e.get("_PID") != "1":  # only systemd's own messages about the units
                        continue
                    msg = e.get("MESSAGE")
                    unit = e.get("UNIT") or e.get("_SYSTEMD_UNIT") or ""
                    unit = unit.removesuffix(".service")
                    if not isinstance(msg, str) or unit not in self.unit_realm:
                        continue
                    m = EXIT_RE.search(msg)
                    if m:
                        t = int(int(e.get("__REALTIME_TIMESTAMP", time.time() * 1e6)) / 1000)
                        asyncio.create_task(self.on_exit(unit, m.group(1), int(m.group(2)), m.group(3), t))
            except asyncio.CancelledError:
                proc.kill()
                raise
            except Exception as ex:  # noqa: BLE001
                log.warning("journal follower: %s", ex)
            proc.kill()
            await asyncio.sleep(5)

    async def on_exit(self, unit: str, code: str, status: int, sig: str | None, t: int) -> None:
        realm = self.unit_realm[unit]
        kind = classify_exit(code, status, sig)
        info = {"unit": unit, "code": code, "status": status, "signal": sig, "exit": kind, "exit_t": t}
        feed = self.feeds.get(realm)
        log.info("%s exited: %s", unit, info)
        if feed:
            feed.backend_event("server_exit", **info)
        else:
            self.store.add_event(realm, {"t": t, "type": "server_exit", "source": "backend", **info})
        if kind in ("shutdown", "restart"):
            return
        severity = "critical" if kind in ("crash", "error_exit") else "warning"
        what = "authserver" if realm == "auth" else f"{realm} worldserver"
        details = dict(info)
        details["last_log_lines"] = await self.last_lines(realm, unit, t)
        if kind == "crash":
            details["backtrace"] = await self.backtrace(realm, t)
        msg = f"{what} {kind.replace('_', ' ')} ({code} {sig or status})"
        self.alerts.raise_("crash", realm, severity, msg, details)
        if feed:
            feed.backend_event("crash", exit=kind, code=code, status=status, signal=sig)

    async def last_lines(self, realm: str, unit: str, t: int, n: int = 40) -> list[str]:
        lines = []
        if realm != "auth":
            lines = self.store.last_log_lines(realm, "Server", t + 2000, n)
        if not lines:  # fall back to the console output systemd captured
            rc, out = await run_cmd("journalctl", "-u", unit, "-n", str(n), "-o", "cat", "--no-pager",
                                    "--until", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t / 1000 + 2)))
            lines = [re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", ln) for ln in out.splitlines()]
        return lines[-n:]

    async def backtrace(self, realm: str, t: int) -> str:
        r = self.cfg.realms.get(realm)
        if not r or not r.binary:
            return "no binary configured"
        pid = None
        for _ in range(40):  # systemd-coredump may take a while to write a multi-GB core
            rc, out = await run_cmd("coredumpctl", "--no-pager", "--json=short", "list", r.binary,
                                    "--since", f"@{int(t / 1000) - 120}", timeout=20)
            try:
                items = json.loads(out) if rc == 0 else []
            except ValueError:
                items = []
            present = [i for i in items if i.get("corefile") == "present"]
            if present:
                pid = str(present[-1]["pid"])
                break
            if items and items[-1].get("corefile") not in (None, "present"):
                return f"core not stored ({items[-1].get('corefile')})"
            await asyncio.sleep(6)
        if not pid:
            return "no core dump found (check coredumpctl list)"
        rc, out = await run_cmd("coredumpctl", "--no-pager", "debug", pid, "--debugger=gdb",
                                "-A", "-batch -nx -ex 'set pagination off' -ex bt -ex 'info threads'",
                                timeout=300)
        keep = [ln for ln in out.splitlines() if ln.startswith(("#", "  Id", "* ", "Program terminated", "[Current thread"))
                or re.match(r"^\s+\d+\s+Thread", ln)]
        return ("\n".join(keep) or out)[-20000:]

    # ---------- module health ----------
    async def poll_module_health(self) -> None:
        while True:
            for key, feed in self.feeds.items():
                if not feed.cfg.feed_token:
                    continue
                h = await feed.fetch_health()
                up_for = self.active_for_s(feed.cfg.unit)
                if h is None:
                    if up_for is not None and up_for > MODULE_GRACE_S and feed.status != "live":
                        self.alerts.raise_("module_unreachable", key, "warning",
                                           "mod-farsight is not answering while the worldserver runs",
                                           {"error": feed.error})
                    continue
                self.alerts.resolve("module_unreachable", key)
                if not h.get("active"):
                    self.alerts.raise_("module_disabled", key, "critical",
                                       f"mod-farsight switched itself off: {h.get('disabled_reason')}",
                                       {"cost": h.get("cost"), "level": h.get("level")})
                else:
                    self.alerts.resolve("module_disabled", key)
                    if h.get("level", 0) > 0:
                        self.alerts.raise_("module_throttled", key, "info",
                                           f"mod-farsight is throttled (level {h.get('level')})",
                                           {"cost": h.get("cost")}, cooldown_s=3600)
                    else:
                        self.alerts.resolve("module_throttled", key)
            await asyncio.sleep(10)

    # ---------- disk + retention ----------
    async def disk_and_retention(self) -> None:
        while True:
            du = shutil.disk_usage(str(self.cfg.data_dir))
            pct = round(100.0 * du.used / du.total, 1)
            self.disk = {"path": str(self.cfg.data_dir), "used_pct": pct, "free_gb": round(du.free / 2**30, 1),
                         "db_mb": round(self.cfg.db_path.stat().st_size / 2**20, 1) if self.cfg.db_path.exists() else 0}
            if pct >= float(self.cfg.retention["disk_warn_percent"]):
                self.alerts.raise_("disk_low", None, "warning", f"disk {pct}% used, {self.disk['free_gb']} GB free",
                                   self.disk, cooldown_s=6 * 3600)
            else:
                self.alerts.resolve("disk_low", None)
            last_t = (self.last_prune or {}).get("t", 0)
            if now_ms() - last_t > 24 * 3600 * 1000:
                deleted = self.store.prune(self.cfg.retention)
                self.last_prune = {"t": now_ms(), "deleted": deleted}
                self.store.set_meta("retention.last", self.last_prune)
                log.info("retention: deleted %s", deleted)
            await asyncio.sleep(300)
