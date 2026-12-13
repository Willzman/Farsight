"""Command layer (Phase 5): GM and playerbot commands over the worldserver's remote console (RA).

- DEV: any command.
- STABLE: only the allowlist below, each with its own argument check. Anything else is refused here,
  whatever the caller says. Chained commands (newlines) are refused everywhere.
- Every command, refused or not, goes to the audit log with who ran it and the output.

RA (`src/server/worldserver/RemoteAccess/RASocket.cpp`) listens on 127.0.0.1 only. We log in with
the GM account named in a credentials file (user=/password= lines, chmod 600, outside git); the
password is read when needed and never logged. The core runs RA commands on the world thread
(`World::ProcessCliCommands`), so a command can't race the map updates.
"""
from __future__ import annotations

import re
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

PROMPT = b"TC> "
NAME_RE = re.compile(r"^[^\W\d_]{2,12}$")
MAX_LEN = 255
MIN_RESTART_S = 300


class Refused(Exception):
    """The command isn't allowed (or its arguments aren't), with the reason."""


@dataclass
class Rule:
    key: str
    syntax: str
    help: str
    check: callable
    confirm: bool = False


def _text(args: str) -> None:
    if not args.strip():
        raise Refused("needs a message")
    if len(args) > 200:
        raise Refused("message longer than 200 characters")


def _none(args: str) -> None:
    if args.strip():
        raise Refused("takes no arguments")


def _kick(args: str) -> None:
    parts = args.split(maxsplit=1)
    if not parts or not NAME_RE.match(parts[0]):
        raise Refused("needs a character name")
    if len(parts) > 1 and len(parts[1]) > 100:
        raise Refused("reason longer than 100 characters")


def _unstuck(args: str) -> None:
    parts = args.split()
    if not parts or not NAME_RE.match(parts[0]):
        raise Refused("needs a character name")
    if len(parts) > 2 or (len(parts) == 2 and parts[1].lower() not in ("inn", "graveyard")):
        raise Refused("only 'inn' (hearthstone location, the default) or 'graveyard' on STABLE")


def _restart(args: str) -> None:
    parts = args.split()
    if len(parts) != 1 or not parts[0].isdigit():
        raise Refused("needs the delay in seconds, nothing else")
    s = int(parts[0])
    if s < MIN_RESTART_S or s > 86400:
        raise Refused(f"delay must be {MIN_RESTART_S} to 86400 seconds, so players get a warning")


STABLE_RULES = {r.key: r for r in [
    Rule("announce", "announce <message>", "Announce to everyone in chat", _text),
    Rule("notify", "notify <message>", "Notification on everyone's screen", _text),
    Rule("server info", "server info", "Uptime, players online, revision", _none),
    Rule("kick", "kick <character> [reason]", "Disconnect a character", _kick),
    Rule("unstuck", "unstuck <character> [inn|graveyard]", "Send a character to its hearthstone location or graveyard", _unstuck),
    Rule("server restart", "server restart <seconds>", f"Restart with an in-game countdown (at least {MIN_RESTART_S} s)", _restart, confirm=True),
    Rule("server restart cancel", "server restart cancel", "Cancel a pending restart", _none),
    Rule("server shutdown cancel", "server shutdown cancel", "Cancel a pending shutdown", _none),
]}


def normalize(command: str) -> str:
    c = command.strip()
    if any(ch in c for ch in "\r\n\x00"):
        raise Refused("one command at a time (no line breaks)")
    c = c.lstrip(".").strip()
    if not c:
        raise Refused("empty command")
    if len(c) > MAX_LEN:
        raise Refused(f"longer than {MAX_LEN} characters")
    if any(ord(ch) < 32 for ch in c):
        raise Refused("control characters")
    return re.sub(r"\s+", " ", c)


def stable_rule(command: str, allowlist: list[str]) -> tuple[Rule, str]:
    """The allowlist rule a STABLE command matches (longest name first) and its arguments."""
    words = command.split(" ")
    for n in (3, 2, 1):
        key = " ".join(words[:n]).lower()
        if key in STABLE_RULES:
            if key not in allowlist:
                raise Refused(f"'{key}' is switched off in the STABLE allowlist")
            rule = STABLE_RULES[key]
            args = " ".join(words[n:])
            # "server restart cancel" must not pass as "server restart" with argument "cancel"
            if key == "server restart" and args.lower() == "cancel":
                continue
            rule.check(args)
            return rule, args
    raise Refused("not on the STABLE allowlist; allowed: " + ", ".join(k for k in allowlist if k in STABLE_RULES))


def read_credentials(path: str) -> tuple[str, str]:
    p = Path(path)
    if not path or not p.is_file():
        raise RuntimeError("no RA credentials file configured ([commands] ra_credentials_file)")
    cfg = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    if not cfg.get("user") or not cfg.get("password"):
        raise RuntimeError("RA credentials file needs user= and password= lines")
    return cfg["user"], cfg["password"]


class RAClient:
    """One RA login per command (the console is cheap and this keeps no session state around)."""

    def __init__(self, port: int, credentials_file: str, timeout: float = 30):
        self.port, self.credentials_file, self.timeout = port, credentials_file, timeout
        self.lock = threading.Lock()

    def run(self, command: str) -> str:
        user, password = read_credentials(self.credentials_file)
        with self.lock, socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.settimeout(self.timeout)
            buf = bytearray()

            def until(*tokens: bytes) -> tuple[str, bytes]:
                nonlocal buf
                while True:
                    for t in tokens:
                        i = buf.find(t)
                        if i >= 0:
                            out, buf = bytes(buf[:i]), buf[i + len(t):]
                            return out.decode("utf-8", "replace"), t
                    data = s.recv(65536)
                    if not data:
                        raise RuntimeError("RA closed the connection")
                    buf += data

            until(b"Username: ")
            s.sendall(user.encode() + b"\r\n")
            until(b"Password: ")
            s.sendall(password.encode() + b"\r\n")
            _, tok = until(PROMPT, b"Authentication failed")
            if tok != PROMPT:
                raise RuntimeError("RA authentication failed for the configured account")
            s.sendall(command.encode("utf-8") + b"\r\n")
            out, _ = until(PROMPT)
            try:
                s.sendall(b"quit\r\n")
            except OSError:
                pass
        return out.replace("\r\n", "\n").strip()


class Commands:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        unknown = [k for k in cfg.stable_allowlist if k not in STABLE_RULES]
        self.allowlist = [k for k in cfg.stable_allowlist if k in STABLE_RULES]
        self.clients = {k: RAClient(r.ra_port, cfg.ra_credentials_file, cfg.command_timeout)
                        for k, r in cfg.realms.items() if r.ra_port}
        store.audit("farsight", "command_allowlist_loaded", {"stable": self.allowlist, "ignored_unknown": unknown})

    def stable_realm(self, realm: str) -> bool:
        return realm != self.cfg.devtools_realm

    def allowed(self, realm: str) -> dict:
        if realm not in self.cfg.realms:
            raise KeyError(realm)
        enabled = realm in self.clients
        if not self.stable_realm(realm):
            return {"realm": realm, "enabled": enabled, "any_command": True,
                    "note": "every GM and playerbot command; the account's GM level applies"}
        return {"realm": realm, "enabled": enabled, "any_command": False,
                "allowed": [{"command": r.key, "syntax": r.syntax, "help": r.help, "confirm": r.confirm}
                            for k, r in STABLE_RULES.items() if k in self.allowlist]}

    def run(self, actor: str, realm: str, command: str, confirm: bool = False, source: str = "cmd") -> dict:
        """Check, run and audit one command. Blocking (call in a thread)."""
        t0 = time.time()
        res = {"realm": realm, "command": command, "ok": False}
        try:
            if realm not in self.cfg.realms:
                raise Refused(f"unknown realm {realm!r}")
            c = normalize(command)
            res["command"] = c
            if self.stable_realm(realm):
                rule, _ = stable_rule(c, self.allowlist)
                if rule.confirm and not confirm:
                    res.update(needs_confirm=True, message=f"'{rule.key}' needs confirm=true")
            if not res.get("needs_confirm"):
                client = self.clients.get(realm)
                if not client:
                    raise Refused(f"commands are off for {realm} (no ra_port in config)")
                out = client.run(c)
                res.update(ok=True, output=out)
        except Refused as e:
            res.update(refused=True, error=str(e))
        except (OSError, RuntimeError) as e:
            res.update(error=f"{type(e).__name__}: {e}")
        res["ms"] = int((time.time() - t0) * 1000)
        self.store.audit(actor, "command", {"realm": realm, "source": source, "command": res["command"],
                                            "ok": res["ok"], "refused": res.get("refused", False),
                                            "error": res.get("error"), "output": (res.get("output") or "")[:4000],
                                            "needs_confirm": res.get("needs_confirm", False), "ms": res["ms"]})
        return res
