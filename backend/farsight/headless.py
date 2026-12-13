"""Phase 7a: headless client sessions run by the backend, for the agent's in-game tests on DEV.

Rules enforced here (not by the caller):
- DEV realm only ([devtools] realm). STABLE is refused.
- Logs in only with Farsight's own service account (the RA credentials file); no other passwords are
  accepted or stored here. Player remote features (Phase 7c) are a separate path with their own rules.
- A few sessions at most, closed when idle or too old; every login, create, chat and logout is audited.
"""
from __future__ import annotations

import asyncio
import itertools
import re
import time

try:
    from farsight_client import AuthError, WorldError, WorldSession, login
except ImportError:  # the client package is installed by deploy/update.sh
    WorldSession = None  # type: ignore


class ClientError(Exception):
    pass


NAME_RX = re.compile(r"[A-Za-z]{2,12}")


class HeadlessClients:
    MAX_SESSIONS = 3
    IDLE_S = 30 * 60
    MAX_AGE_S = 4 * 3600

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.sessions: dict[int, dict] = {}
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    # ------------------------------------------------------------------ guards
    def _realm(self, realm: str):
        dev = self.cfg.devtools_realm
        if realm != dev or realm not in self.cfg.realms:
            raise ClientError(f"headless client sessions run on the {dev} realm only; {realm!r} refused")
        return self.cfg.realms[realm]

    def _creds(self) -> tuple[str, str]:
        f = self.cfg.ra_credentials_file
        if not f:
            raise ClientError("no service account configured ([commands] ra_credentials_file)")
        d = {}
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    d[k.strip()] = v.strip()
        if not d.get("user") or not d.get("password"):
            raise ClientError("service account file has no user=/password=")
        return d["user"], d["password"]

    def _get(self, sid: int) -> dict:
        s = self.sessions.get(sid)
        if not s:
            raise LookupError(f"no client session {sid}")
        s["used"] = time.time()
        return s

    # ------------------------------------------------------------------ lifecycle
    def start_reaper(self) -> None:
        if not self._reaper:
            self._reaper = asyncio.create_task(self._reap())

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.time()
            for sid, s in list(self.sessions.items()):
                w = s["world"]
                if w.state == "closed" or now - s["used"] > self.IDLE_S or now - s["started"] > self.MAX_AGE_S:
                    await self._close(sid, "idle or expired" if w.state != "closed" else "disconnected")

    async def _close(self, sid: int, reason: str) -> dict:
        s = self.sessions.pop(sid, None)
        if not s:
            raise LookupError(f"no client session {sid}")
        w = s["world"]
        out = {"id": sid, "closed": True, "reason": reason}
        try:
            if w.state == "in_world":
                out["logout"] = await w.logout()
        except Exception as e:  # noqa: BLE001
            out["logout_error"] = str(e)
        await w.close()
        self.store.audit(s["actor"], "client_close", {"session": sid, "reason": reason,
                                                     "character": w.character.name if w.character else None})
        return out

    async def shutdown(self) -> None:
        for sid in list(self.sessions):
            try:
                await self._close(sid, "backend stopping")
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ API
    def list(self) -> list[dict]:
        return [self._info(sid, s) for sid, s in self.sessions.items()]

    def _info(self, sid: int, s: dict) -> dict:
        return {"id": sid, "realm": s["realm"], "actor": s["actor"], **s["world"].status(),
                "idle_s": round(time.time() - s["used"])}

    async def open(self, realm: str, actor: str) -> dict:
        r = self._realm(realm)
        if WorldSession is None:
            raise ClientError("farsight_client is not installed (deploy/update.sh installs client/)")
        async with self._lock:
            if len(self.sessions) >= self.MAX_SESSIONS:
                raise ClientError(f"at most {self.MAX_SESSIONS} client sessions; close one first")
            user, pw = self._creds()
            if any(s["world"].account == user.upper() for s in self.sessions.values()):
                raise ClientError(f"a session for {user.upper()} is already open (a second login would kick it)")
            try:
                K, realms = await login(self.cfg.client_auth_host, self.cfg.client_auth_port, user, pw)
            except AuthError as e:
                raise ClientError(f"login failed: {e}") from e
            finally:
                del pw
            info = next((x for x in realms if x.id == r.id), None)
            if not info:
                raise ClientError(f"realm id {r.id} is not in the realm list")
            port = int(info.address.rsplit(":", 1)[1])
            w = WorldSession(self.cfg.client_world_host, port, user, K, r.id)
            try:
                await w.connect()
            except Exception as e:
                await w.close()
                raise ClientError(f"world connect failed: {e}") from e
            sid = next(self._ids)
            now = time.time()
            self.sessions[sid] = {"world": w, "realm": realm, "actor": actor, "started": now, "used": now}
        self.store.audit(actor, "client_open", {"session": sid, "realm": realm, "account": w.account})
        self.start_reaper()
        return self._info(sid, self.sessions[sid])

    async def characters(self, sid: int) -> list[dict]:
        w = self._get(sid)["world"]
        if w.state != "char_select":
            raise ClientError(f"session is {w.state}; log out to the character list first")
        return [c.out() for c in await w.enum_characters()]

    async def create(self, sid: int, actor: str, name: str, race: int, class_id: int, gender: int = 0) -> dict:
        if not NAME_RX.fullmatch(name):
            raise ClientError("name: 2-12 letters")
        w = self._get(sid)["world"]
        if w.state != "char_select":
            raise ClientError(f"session is {w.state}; log out to the character list first")
        res = await w.create_character(name.capitalize(), race, class_id, gender)
        self.store.audit(actor, "client_create", {"session": sid, "name": name, "race": race, "class": class_id,
                                                  "result": res})
        return {"name": name.capitalize(), "result": res}

    async def enter(self, sid: int, actor: str, name: str) -> dict:
        w = self._get(sid)["world"]
        if w.state != "char_select":
            raise ClientError(f"session is {w.state}; log out first")
        chars = await w.enum_characters()
        c = next((c for c in chars if c.name.lower() == name.lower()), None)
        if not c:
            raise LookupError(f"no character {name!r} on this account")
        try:
            res = await w.enter_world(c)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_enter", {"session": sid, "character": c.name})
        return res

    async def chat(self, sid: int, actor: str, channel: str, text: str, to: str | None = None) -> dict:
        w = self._get(sid)["world"]
        try:
            await w.chat(channel, text, to)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_chat", {"session": sid, "channel": channel, "to": to, "text": text[:255]})
        return {"sent": True, "channel": channel}

    async def logout(self, sid: int, actor: str) -> dict:
        w = self._get(sid)["world"]
        try:
            res = await w.logout()
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_logout", {"session": sid})
        return res

    async def close(self, sid: int) -> dict:
        return await self._close(sid, "closed by request")

    def events(self, sid: int, since: int = 0, kind: str | None = None, limit: int = 200) -> dict:
        s = self._get(sid)
        evs = [e.out() for e in s["world"].events if e.t * 1000 > since and (not kind or e.kind == kind)]
        return {"id": sid, "state": s["world"].state, "events": evs[-limit:]}

    def packets(self, sid: int) -> dict:
        w = self._get(sid)["world"]
        return {"id": sid, "counts": dict(sorted(w.counts.items(), key=lambda kv: -kv[1])),
                "unknown_opcodes": {f"0x{k:04X}": v for k, v in w.unknown_opcodes.items()}}
