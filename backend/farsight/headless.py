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
import logging
import math
import os
import re
import secrets
import time
from pathlib import Path

try:
    from farsight_client import AuthError, WorldError, WorldSession, login
    from farsight_client import actions, auction, calendar, mail
except ImportError:  # the client package is installed by deploy/update.sh
    WorldSession = None  # type: ignore


log = logging.getLogger("farsight.headless")

class ClientError(Exception):
    pass


NAME_RX = re.compile(r"[A-Za-z]{2,12}")


class HeadlessClients:
    MAX_SESSIONS = 3               # admin sessions
    MAX_PLAYER_SESSIONS = 10
    IDLE_S = 30 * 60
    PLAYER_IDLE_S = 15 * 60
    CHATS_PER_MIN = 10
    MAX_AGE_S = 4 * 3600

    AH_SEARCH_GAP_S = 2.0          # the server's own search delay is about this
    AH_BIDS_PER_10MIN = 10
    CONFIRM_TTL_S = 120

    def __init__(self, cfg, store, names=None):
        self.cfg = cfg
        self.store = store
        self.names = names
        self.sessions: dict[int, dict] = {}
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None
        self._login_tries: dict[int, list[float]] = {}
        self._names_cache: dict[tuple[str, int], str | None] = {}
        self.clientdata = None  # set by main: ClientData, for checking ids in incoming packets

    # ------------------------------------------------------------------ guards
    def _realm(self, realm: str):
        if not self.cfg.test_realm(realm):
            raise ClientError(f"headless client sessions run on the test realms only "
                              f"({self.cfg.devtools_realm}, sweep realm); {realm!r} refused")
        return self.cfg.realms[realm]

    def _creds(self, f: str | None = None) -> tuple[str, str]:
        f = f or self.cfg.ra_credentials_file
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
                idle = self.PLAYER_IDLE_S if s["owner"] else self.IDLE_S
                if w.state == "closed" or now - s["used"] > idle or now - s["started"] > self.MAX_AGE_S:
                    await self._close(sid, "idle or expired" if w.state != "closed" else "disconnected")

    async def _close(self, sid: int, reason: str) -> dict:
        s = self.sessions.pop(sid, None)
        if not s:
            raise LookupError(f"no client session {sid}")
        w = s["world"]
        out = {"id": sid, "closed": True, "reason": reason}
        try:
            if w.state == "in_world":
                out["logout"] = await self._logout(s)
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

    async def shutdown_realm_sessions(self, realm: str) -> None:
        """Close every session on a realm (before a snapshot restore restarts it)."""
        for sid in [i for i, x in self.sessions.items() if x["realm"] == realm]:
            try:
                await self._close(sid, "realm restore")
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ API
    def list(self) -> list[dict]:
        return [self._info(sid, s) for sid, s in self.sessions.items()]

    def _info(self, sid: int, s: dict) -> dict:
        return {"id": sid, "realm": s["realm"], "actor": s["actor"], "remote": s["remote"],
                "player": bool(s["owner"]), **s["world"].status(),
                "idle_s": round(time.time() - s["used"])}

    def _remote_account(self, realm: str, account: str) -> tuple[str, str, bytes]:
        """Phase 7c, admin path: DEV only, and only the test player accounts listed in [remote].
        (The player path, Stable with a player's own account and password, is not open yet.)"""
        acc = account.upper()
        if acc not in self.cfg.remote_dev_accounts:
            raise ClientError(f"{acc} is not a DEV test player account ([remote] dev_test_accounts)")
        if not re.fullmatch(r"[A-Z0-9]{1,16}", acc):
            raise ClientError("bad account name")
        user, pw = self._creds(str(Path(self.cfg.remote_credentials_dir) / f"test-{acc}.cnf"))
        if user.upper() != acc:
            raise ClientError(f"credentials file for {acc} names another account")
        sf = self.cfg.remote_secret_files.get(realm)
        if not sf or not os.path.isfile(sf):
            raise ClientError(f"no mod-farsight-remote secret for {realm} ([remote] secret_files)")
        secret = Path(sf).read_text(encoding="utf-8").strip().encode()
        if len(secret) < 32:
            raise ClientError("mod-farsight-remote secret is too short")
        return user, pw, secret

    def _online_characters(self, realm: str, account: str) -> list[str]:
        if not self.names:
            return []
        r = self.cfg.realms[realm]
        rows = self.names.query(r.characters_db, "SELECT c.name FROM characters c JOIN " + self.cfg.auth_db +
                                ".account a ON a.id = c.account WHERE a.username = %s AND c.online = 1", (account,))
        return [x["name"] for x in rows]

    async def open(self, realm: str, actor: str, account: str | None = None, kick: bool = False,
                   gm_file: str | None = None) -> dict:
        """Admin path. account=None: Farsight's service account (7a). account=NAME: a remote session (7c)
        for a DEV test player account, flagged for mod-farsight-remote."""
        r = self._realm(realm)
        secret = None
        if account:
            user, pw, secret = self._remote_account(realm, account)
            await self._kick_check(realm, user, kick)
        else:
            user, pw = self._creds(gm_file)
        try:
            return await self._connect(realm, r, user, pw, secret, actor, owner=0)
        finally:
            del pw

    def _online_elsewhere(self, realm: str, user: str) -> list[str]:
        """Characters of account `user` online on the other test realms (DEV <-> sweep realm), as 'Name@realm'."""
        out = []
        for other in {self.cfg.devtools_realm, self.cfg.sweep_realm} - {realm, ""}:
            if other not in self.cfg.realms:
                continue
            try:
                rows = self.names.query(self.cfg.realms[other].characters_db,
                                        "SELECT c.name FROM characters c JOIN " + self.cfg.auth_db + ".account a "
                                        "ON a.id = c.account WHERE a.username = %s AND c.online = 1", (user,))
            except Exception:  # noqa: BLE001
                continue
            out += [f"{x['name']}@{other}" for x in rows]
        return out

    async def _kick_check(self, realm: str, user: str, kick: bool) -> None:
        online = await asyncio.to_thread(self._online_characters, realm, user.upper())
        if online and not kick:
            raise ClientError(f"{user.upper()} is in game ({', '.join(online)}); logging in remotely kicks it. "
                              "Repeat with kick=true to go ahead.")

    async def _connect(self, realm: str, r, user: str, pw: str, secret: bytes | None, actor: str, owner: int) -> dict:
        if WorldSession is None:
            raise ClientError("farsight_client is not installed (deploy/update.sh installs client/)")
        async with self._lock:
            admin_n = sum(1 for s in self.sessions.values() if not s["owner"])
            if not owner and admin_n >= self.MAX_SESSIONS:
                raise ClientError(f"at most {self.MAX_SESSIONS} admin client sessions; close one first")
            if owner and len(self.sessions) - admin_n >= self.MAX_PLAYER_SESSIONS:
                raise ClientError("too many remote sessions right now; try again in a few minutes")
            for osid, o in list(self.sessions.items()):
                if o["world"].account != user.upper():
                    continue
                if o["realm"] != realm and not o["owner"] and not o["remote"]:
                    # Farsight's own GM session left on the other test realm (DEV <-> sweep realm): tests run one
                    # at a time, so it is idle; close it rather than refuse (one account, one realm at a time)
                    await self._close(osid, f"needed on {realm}")
                    continue
                raise ClientError(f"a session for {user.upper()} is already open (a second login would kick it)")
            for attempt in range(8):
                try:
                    K, realms = await login(self.cfg.client_auth_host, self.cfg.client_auth_port, user, pw)
                except AuthError as e:
                    raise ClientError(f"login failed: {e}") from e
                info = next((x for x in realms if x.id == r.id), None)
                if not info:
                    raise ClientError(f"realm id {r.id} is not in the realm list")
                port = int(info.address.rsplit(":", 1)[1])
                w = WorldSession(self.cfg.client_world_host, port, user, K, r.id, remote_secret=secret)
                try:
                    await w.connect()
                    break
                except Exception as e:
                    await w.close()
                    elsewhere = [] if owner else await asyncio.to_thread(self._online_elsewhere, realm, user.upper())
                    if attempt < 7 and elsewhere:
                        # the account is still in the world on the other test realm (a sweep's session that is
                        # just closing, or a test there): the server refuses a second login until it has left (#20)
                        log.info("world connect for %s refused (%s still online on %s); retrying", user, elsewhere, realm)
                        await asyncio.sleep(5)
                        continue
                    hint = (f" ({user.upper()} is still in the world on another realm: {', '.join(elsewhere)}; "
                            "one account can be on one realm at a time)") if elsewhere else ""
                    raise ClientError(f"world connect failed: {e}{hint}") from e
            sid = next(self._ids)
            now = time.time()
            self.sessions[sid] = {"world": w, "realm": realm, "actor": actor, "started": now, "used": now,
                                  "remote": bool(secret), "owner": owner, "auctions": {}, "confirm": {},
                                  "bids": [], "chats": [], "last_search": 0.0}
        self.store.audit(actor, "client_open", {"session": sid, "realm": realm, "account": w.account,
                                                "remote": bool(secret), "player": bool(owner)})
        self.start_reaper()
        return self._info(sid, self.sessions[sid])

    # ------------------------------------------------------------------ player path (7c)
    def _player_account(self, realm: str, account_id: int) -> str:
        """The player's own account: a real player account (no GM level, not a bot or service account), on a
        realm players may use. The DEV realm only for the listed DEV test accounts."""
        if realm not in self.cfg.realms:
            raise LookupError(f"unknown realm {realm!r}")
        rows = self.names.query(self.cfg.auth_db, "SELECT username FROM account WHERE id = %s", (account_id,))
        if not rows:
            raise ClientError("unknown account")
        user = rows[0]["username"].upper()
        gm = self.names.query(self.cfg.auth_db, "SELECT MAX(gmlevel) AS g FROM account_access WHERE id = %s",
                              (account_id,))
        if gm and (gm[0]["g"] or 0) > 0:
            raise ClientError("remote features are for player accounts only")
        if any(user.startswith(p.upper()) for p in self.cfg.bot_prefixes) or \
                user in {a.upper() for a in self.cfg.service_accounts}:
            raise ClientError("remote features are for player accounts only")
        if realm == "stable":
            pass
        elif realm == self.cfg.devtools_realm and user in self.cfg.remote_dev_accounts:
            pass  # DEV test accounts may try the player path on DEV
        else:
            raise LookupError(f"unknown realm {realm!r}")
        return user

    def _login_rate(self, account_id: int) -> None:
        now = time.time()
        t = [x for x in self._login_tries.get(account_id, []) if x > now - 900]
        if len(t) >= 5:
            raise ClientError("too many remote logins; wait 15 minutes")
        t.append(now)
        self._login_tries[account_id] = t

    async def open_player(self, realm: str, account_id: int, password: str, character: str,
                          kick: bool = False) -> dict:
        """A player starts a remote session on their own account. The password is used for this login only
        and dropped; it is never stored or logged."""
        try:
            user = await asyncio.to_thread(self._player_account, realm, account_id)
            sf = self.cfg.remote_secret_files.get(realm)
            if not sf or not os.path.isfile(sf):
                raise ClientError("remote features are not turned on for this realm yet")
            secret = Path(sf).read_text(encoding="utf-8").strip().encode()
            chars = await asyncio.to_thread(self._own_chars, realm, account_id)
            if character.lower() not in chars:
                raise LookupError(f"no character {character!r} on your account")
            self._login_rate(account_id)
            await self._kick_check(realm, user, kick)
            info = await self._connect(realm, self.cfg.realms[realm], user, password, secret,
                                       f"player:{account_id}", owner=account_id)
        finally:
            password = ""  # noqa: F841  (drop the reference)
        sid = info["id"]
        try:
            world = await self.enter(sid, f"player:{account_id}", character)
            return {**self._info(sid, self.sessions[sid]), "world": world}
        except Exception:
            await self._close(sid, "enter world failed")
            raise

    def _own_chars(self, realm: str, account_id: int) -> set[str]:
        rows = self.names.query(self.cfg.realms[realm].characters_db,
                                "SELECT name FROM characters WHERE account = %s AND deleteDate IS NULL", (account_id,))
        return {x["name"].lower() for x in rows}

    def owned(self, sid: int, account_id: int | None) -> dict:
        """account_id None = admin (any session). Players only reach their own sessions."""
        s = self.sessions.get(sid)
        if not s or (account_id is not None and s["owner"] != account_id):
            raise LookupError(f"no client session {sid}")
        return s

    def player_session(self, account_id: int) -> dict | None:
        for sid, s in self.sessions.items():
            if s["owner"] == account_id:
                return self._info(sid, s)
        return None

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
        if not c:   # a list queued before a character create or a logout can answer first: ask once more
            await asyncio.sleep(1.0)
            chars = await w.enum_characters()
            c = next((c for c in chars if c.name.lower() == name.lower()), None)
        if not c:
            raise LookupError(f"no character {name!r} on this account")
        try:
            res = await w.enter_world(c)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_enter", {"session": sid, "character": c.name})
        return res

    async def party(self, sid: int, actor: str, action: str, name: str | None = None) -> dict:
        """invite NAME / leave. Group membership is read back from the characters DB (group_member)."""
        s = self._acting(sid)
        w = s["world"]
        try:
            if action == "invite":
                if not name:
                    raise ClientError("invite needs a name")
                await w.party_invite(name.capitalize())
            elif action == "leave":
                await w.party_leave()
            else:
                raise ClientError("action: invite or leave")
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_party", {"session": sid, "action": action, "name": name})
        return {"sent": True, "action": action, **({"name": name} if name else {})}

    async def chat(self, sid: int, actor: str, channel: str, text: str, to: str | None = None) -> dict:
        w = self._get(sid)["world"]
        try:
            await w.chat(channel, text, to)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_chat", {"session": sid, "channel": channel, "to": to, "text": text[:255]})
        return {"sent": True, "channel": channel}

    async def logout(self, sid: int, actor: str) -> dict:
        res = await self._logout(self._get(sid))
        self.store.audit(actor, "client_logout", {"session": sid})
        return res

    async def _logout(self, s: dict) -> dict:
        w = s["world"]
        tries = 0
        while True:
            try:
                res = await w.logout()
                break
            except WorldError as e:
                # refused (in combat: creatures brought back by .respawn attack the test character; or falling).
                # On the DEV realm, for Farsight's own GM-session characters: stop combat and try again, then kick.
                tries += 1
                cmds = getattr(self, "commands", None)
                name = w.character.name if w.character else None
                own = cmds and name and not s["owner"] and not s["remote"] and self.cfg.test_realm(s["realm"])
                if own and "timed out" in str(e):
                    # the server dropped the request (the character is between maps after a far teleport and
                    # stays stuck there): kick it and drop the connection, so the next test starts clean
                    await asyncio.to_thread(cmds.run, "farsight", s["realm"], f"kick {name}", True, "logout")
                    await w.close()
                    res = {"logged_out": True, "kicked": True, "reason": str(e)}
                    break
                if "logout refused" not in str(e) or not own or tries > 3:
                    raise ClientError(str(e)) from e
                cmd = f"combatstop {name}" if tries < 3 else f"kick {name}"
                await asyncio.to_thread(cmds.run, "farsight", s["realm"], cmd, True, "logout")
                if tries == 3:     # kicked: wait for the server to drop the connection
                    for _ in range(40):
                        if w.state != "in_world":
                            break
                        await asyncio.sleep(0.5)
                    res = {"logged_out": True, "kicked": True}
                    break
                await asyncio.sleep(2)
            except ValueError as e:
                raise ClientError(str(e)) from e
        return res

    async def close(self, sid: int) -> dict:
        return await self._close(sid, "closed by request")

    def events(self, sid: int, since: int = 0, kind: str | None = None, limit: int = 200) -> dict:
        s = self.sessions.get(sid)  # reading events does not count as use (an open page must not keep it alive)
        if not s:
            raise LookupError(f"no client session {sid}")
        evs = [e.out() for e in s["world"].events if e.t * 1000 > since and (not kind or e.kind == kind)]
        for e in evs:
            if e["kind"] == "chat" and not e.get("sender") and e.get("sender_guid"):
                e["sender"] = self._char_name(s["realm"], e["sender_guid"])
        return {"id": sid, "state": s["world"].state, "events": evs[-limit:]}

    def _char_name(self, realm: str, guid: int) -> str | None:
        key = (realm, guid)
        if key not in self._names_cache:
            if len(self._names_cache) > 5000:
                self._names_cache.clear()
            try:
                rows = self.names.query(self.cfg.realms[realm].characters_db,
                                        "SELECT name FROM characters WHERE guid = %s", (guid,))
            except Exception:  # noqa: BLE001
                return None
            self._names_cache[key] = rows[0]["name"] if rows else None
        return self._names_cache[key]

    def packets(self, sid: int) -> dict:
        s = self._get(sid)
        w = s["world"]
        return {"id": sid, "counts": dict(sorted(w.counts.items(), key=lambda kv: -kv[1])),
                "unknown_opcodes": {f"0x{k:04X}": v for k, v in w.unknown_opcodes.items()},
                # packets whose handler raised (a Farsight bug: the data from them is missing)
                "parse_errors": {k: {"count": n, "last": e} for k, (n, e) in getattr(w, "parse_errors", {}).items()},
                "id_checks": self.id_checks(s["realm"], w)}

    def spells(self, sid: int, names=None) -> dict:
        """Spells the logged-in character knows (the server's SMSG_SEND_KNOWN_SPELLS plus spells learned since)."""
        s = self._get(sid)
        w = s["world"]
        if w.state != "in_world" or not w.character:
            raise ClientError("not in the world")
        ids = sorted(getattr(w, "known_spells", set()))
        out = [{"id": i, "name": names(i)["name"]} if names else {"id": i} for i in ids]
        return {"id": sid, "character": w.character.name, "count": len(ids), "spells": out}

    def auras(self, sid: int, spawn: int | None = None, names=None) -> dict:
        """Buffs/debuffs as the client last saw them (SMSG_AURA_UPDATE): on the character itself, on a
        creature spawn, or (spawn=0) a list of every unit it has auras for."""
        from farsight_client.auras import spawn_of
        s = self._get(sid)
        w = s["world"]
        if w.state != "in_world" or not w.character:
            raise ClientError("not in the world")

        def named(lst):
            return [{**a, "name": names(a["spell"])["name"]} if names else a for a in lst]
        if spawn == 0:
            units = []
            for g in w.auras:
                sp = spawn_of(g)
                units.append({"unit": g, "self": g == w.character.guid,
                              **({"spawn": sp[0], "entry": sp[1]} if sp else {}), "auras": len(w.auras[g])})
            return {"id": sid, "units": units}
        if spawn:
            g = next((g for g in w.auras if (spawn_of(g) or (None,))[0] == spawn), None)
            return {"id": sid, "spawn": spawn, "seen": g is not None, "auras": named(w.auras_on(g)) if g else []}
        return {"id": sid, "character": w.character.name, "auras": named(w.auras_on(w.character.guid))}

    def unit_auras(self, sid: int, spawn: int | None) -> list[dict]:
        """Raw auras on the character (spawn None) or a creature spawn, for the test runner."""
        from farsight_client.auras import spawn_of
        w = self._get(sid)["world"]
        if not spawn:
            return w.auras_on(w.character.guid) if w.character else []
        g = next((g for g in w.auras if (spawn_of(g) or (None,))[0] == spawn), None)
        return w.auras_on(g) if g else []

    def id_checks(self, realm: str, w) -> dict:
        """Spell, item and map ids seen in incoming packets, checked against the client's own files:
        an id the server sends that the client doesn't have is a broken spell/item/map in game. Items the
        client lacks but item_template has are `server_only` (the client asks the server about those)."""
        cd = self.clientdata.ensure() if self.clientdata else None
        if cd is None or cd.error:
            return {"error": "client data not loaded" + (f": {cd.error}" if cd else "")}
        known = {"spell": cd.spells, "map": cd.maps}
        out = {}
        for kind, seen in w.seen_ids.items():
            ids = list(seen)
            if kind == "item":
                missing = [i for i in ids if i not in cd.items and i not in cd.items_sparse]
            else:
                missing = [i for i in ids if i not in known[kind]]
            res = {"seen": len(ids), "not_in_client": [{"id": i, "count": seen[i][0], "opcode": seen[i][1]}
                                                      for i in sorted(missing)[:50]]}
            if kind == "item" and missing and self.names:
                ph = ",".join(["%s"] * len(missing))
                on_server = {r["entry"] for r in self.names.query(
                    self.cfg.realms[realm].world_db, f"SELECT entry FROM item_template WHERE entry IN ({ph})",
                    tuple(missing))}
                for x in res["not_in_client"]:
                    x["server_only"] = x["id"] in on_server
            out[kind] = res
        out["note"] = ("creature and quest ids are not checked: the 5.4.8 client has no file for them (it asks "
                       "the server)")
        return out

    # ------------------------------------------------------------------ Auction House (remote sessions)
    def _remote(self, sid: int) -> dict:
        s = self._get(sid)
        if not s["remote"]:
            raise ClientError("not a remote session (Auction House needs a test player account session)")
        if s["world"].state != "in_world":
            raise ClientError("enter the world first")
        return s

    async def ah_search(self, sid: int, search: str = "", page: int = 0, **filters) -> dict:
        s = self._remote(sid)
        wait = s["last_search"] + self.AH_SEARCH_GAP_S - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        s["last_search"] = time.time()
        try:
            res = await auction.list_items(s["world"], search, page, **filters)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        for a in res["auctions"]:
            s["auctions"][a["id"]] = a
        if len(s["auctions"]) > 5000:
            for k in list(s["auctions"])[:1000]:
                del s["auctions"][k]
        return res

    async def ah_bid(self, sid: int, actor: str, auction_id: int, price: int | None = None,
                     confirm: str | None = None) -> dict:
        """Spending gold is two steps: without confirm, returns what would be spent and a confirm token
        (valid 2 minutes, for this auction and price only); with it, places the bid. price=None means buyout."""
        s = self._remote(sid)
        a = s["auctions"].get(auction_id)
        if not a:
            raise LookupError(f"auction {auction_id} not seen in this session; search for it first")
        if price is None:
            if not a["buyout"]:
                raise ClientError("this auction has no buyout; give a bid price")
            price = a["buyout"]
        kind = "buyout" if a["buyout"] and price >= a["buyout"] else "bid"
        if not confirm:
            tok = secrets.token_urlsafe(12)
            s["confirm"] = {tok: (auction_id, price, time.time() + self.CONFIRM_TTL_S)}
            return {"confirm_needed": True, "confirm": tok, "auction": auction_id, "item": a["item"],
                    "count": a["count"], "price": price, "kind": kind,
                    "note": "repeat with confirm=<token> within 2 minutes to spend this gold"}
        want = s["confirm"].pop(confirm, None)
        if not want or want[0] != auction_id or want[1] != price or want[2] < time.time():
            raise ClientError("confirm token missing, expired or for another auction/price")
        now = time.time()
        s["bids"] = [t for t in s["bids"] if t > now - 600]
        if len(s["bids"]) >= self.AH_BIDS_PER_10MIN:
            raise ClientError(f"rate limit: at most {self.AH_BIDS_PER_10MIN} bids per 10 minutes")
        s["bids"].append(now)
        try:
            res = await auction.place_bid(s["world"], auction_id, price)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "remote_ah_" + kind, {"session": sid, "account": s["world"].account,
                                                     "character": s["world"].character.name,
                                                     "auction": auction_id, "item": a["item"], "count": a["count"],
                                                     "price": price, "result": res["result"]})
        return {"auction": auction_id, "item": a["item"], "price": price, "kind": kind, **res}

    # ------------------------------------------------------------------ mail
    def _mailbox_guid(self, realm: str, spawn: int | None) -> int:
        if not spawn:
            return 0
        rows = self.names.query(self.cfg.realms[realm].world_db,
                                "SELECT g.id FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
                                "WHERE g.guid = %s AND t.type = 19", (spawn,))
        if not rows:
            raise LookupError(f"gameobject spawn {spawn} is not a mailbox")
        return mail.gameobject_guid(spawn, rows[0]["id"])

    async def mail_list(self, sid: int, mailbox: int | None = None) -> dict:
        """mailbox: a mailbox spawn the character stands at; none = remote (auction mail only to take)."""
        s = self._get(sid)
        if s["world"].state != "in_world":
            raise ClientError("enter the world first")
        if not mailbox and not s["remote"]:
            raise ClientError("not a remote session: give the mailbox spawn the character stands at")
        guid = await asyncio.to_thread(self._mailbox_guid, s["realm"], mailbox)
        try:
            return await mail.mail_list(s["world"], guid)
        except (WorldError, ValueError) as e:
            raise ClientError(f"{e} (no answer: not at that mailbox, or not a remote session)") from e

    async def mail_take(self, sid: int, actor: str, mail_id: int, money: int | None = None,
                        item_guid: int | None = None, mailbox: int | None = None) -> dict:
        s = self._get(sid)
        if s["world"].state != "in_world":
            raise ClientError("enter the world first")
        if (money is None) == (item_guid is None):
            raise ClientError("give either money (the mail's amount) or item_guid")
        if not mailbox and not s["remote"]:
            raise ClientError("not a remote session: give the mailbox spawn the character stands at")
        guid = await asyncio.to_thread(self._mailbox_guid, s["realm"], mailbox)
        try:
            if money is not None:
                res = await mail.take_money(s["world"], mail_id, money, guid)
            else:
                res = await mail.take_item(s["world"], mail_id, item_guid, guid)
        except (WorldError, ValueError) as e:
            raise ClientError(f"{e} (no answer: not at that mailbox, not auction mail, or not a remote session)") from e
        self.store.audit(actor, "client_mail_take", {"session": sid, "account": s["world"].account,
                                                    "mail": mail_id, "money": money, "item_guid": item_guid,
                                                    "mailbox": mailbox, "result": res["result"]})
        return res

    def _bag_item(self, realm: str, char_guid: int, item_low: int) -> dict | None:
        rows = self.names.query(self.cfg.realms[realm].characters_db,
                                "SELECT ii.itemEntry AS item, ii.count, ci.bag, ci.slot FROM character_inventory ci "
                                "JOIN item_instance ii ON ii.guid = ci.item WHERE ci.guid = %s AND ci.item = %s",
                                (char_guid, item_low))
        return rows[0] if rows else None

    def _bags(self, realm: str, char_guid: int) -> list[dict]:
        """Items in the backpack and the 4 bags (not equipped, not bank), as last saved by the server."""
        return self.names.query(self.cfg.realms[realm].characters_db,
                                "SELECT ci.item AS item_guid, ii.itemEntry AS item, ii.count, (ii.flags & 1) AS soulbound "
                                "FROM character_inventory ci JOIN item_instance ii ON ii.guid = ci.item WHERE ci.guid = %s "
                                "AND ((ci.bag = 0 AND ci.slot BETWEEN 23 AND 38) OR ci.bag IN (SELECT item FROM "
                                "character_inventory WHERE guid = %s AND bag = 0 AND slot BETWEEN 19 AND 22)) "
                                "ORDER BY ci.bag, ci.slot", (char_guid, char_guid))

    async def bags(self, sid: int) -> dict:
        s = self._remote(sid)
        w = s["world"]
        rows = await asyncio.to_thread(self._bags, s["realm"], w.character.guid & 0xFFFFFFFF)
        for r in rows:
            r["soulbound"] = bool(r["soulbound"])
        return {"character": w.character.name, "note": "as last saved by the server (saves every few minutes)",
                "items": rows}

    async def ah_sell(self, sid: int, actor: str, item: int, count: int, bid: int, buyout: int = 0,
                      hours: int = 12, confirm: str | None = None) -> dict:
        """Post one stack from the bags. Two steps like bids: posting costs a deposit."""
        s = self._remote(sid)
        w = s["world"]
        it = await asyncio.to_thread(self._bag_item, s["realm"], w.character.guid & 0xFFFFFFFF, item)
        if not it:
            # not in the last saved inventory (e.g. just taken from mail): the server checks ownership itself
            it = {"item": None, "count": count, "unsaved": True}
        if count > it["count"]:
            raise ClientError(f"the stack has only {it['count']}")
        key = ("sell", item, count, bid, buyout, hours)
        if not confirm:
            tok = secrets.token_urlsafe(12)
            s["confirm"] = {tok: (key, None, time.time() + self.CONFIRM_TTL_S)}
            return {"confirm_needed": True, "confirm": tok, "item_guid": item, "item": it["item"], "count": count,
                    "bid": bid, "buyout": buyout, "hours": hours, **({"note_item": "not in the last saved "
                    "inventory; the server checks that the character owns it"} if it.get("unsaved") else {}),
                    "note": "posting costs a deposit (kept if the auction does not sell); repeat with confirm=<token>"}
        want = s["confirm"].pop(confirm, None)
        if not want or want[0] != key or want[2] < time.time():
            raise ClientError("confirm token missing, expired or for another item/price")
        now = time.time()
        s["bids"] = [t for t in s["bids"] if t > now - 600]
        if len(s["bids"]) >= self.AH_BIDS_PER_10MIN:
            raise ClientError(f"rate limit: at most {self.AH_BIDS_PER_10MIN} AH actions per 10 minutes")
        s["bids"].append(now)
        try:
            res = await auction.sell_item(w, item, count, bid, buyout, hours)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "remote_ah_sell", {"session": sid, "account": w.account, "character": w.character.name,
                                                  "item_guid": item, "item": it["item"], "count": count, "bid": bid,
                                                  "buyout": buyout, "hours": hours, "result": res["result"]})
        return {"item": it["item"], "count": count, "bid": bid, "buyout": buyout, **res}

    # ------------------------------------------------------------------ move, interact, cast (7a, testing)
    def _acting(self, sid: int) -> dict:
        """Move/interact/cast: admin testing sessions only, never remote sessions (characters are never moved
        for remote features, and remote sessions are for AH, mail, guild chat and calendar only)."""
        s = self._get(sid)
        if s["remote"] or s["owner"]:
            raise ClientError("move, interact and cast are for testing sessions only, not remote sessions")
        if s["world"].state != "in_world":
            raise ClientError("enter the world first")
        return s

    def _npc(self, realm: str, w, spawn: int | None, entry: int | None) -> tuple[int, dict]:
        db = self.cfg.realms[realm].world_db
        p = w.position
        if spawn:
            rows = self.names.query(db, "SELECT guid, id, map, position_x AS x, position_y AS y, position_z AS z "
                                        "FROM creature WHERE guid = %s", (spawn,))
        elif entry:
            rows = self.names.query(db, "SELECT guid, id, map, position_x AS x, position_y AS y, position_z AS z "
                                        "FROM creature WHERE id = %s AND map = %s ORDER BY POW(position_x - %s, 2) + "
                                        "POW(position_y - %s, 2) LIMIT 1", (entry, p.get("map"), p["x"], p["y"]))
        else:
            raise ClientError("give an NPC spawn id or entry")
        if not rows:
            raise LookupError("no such creature spawn" + (" on this map" if entry else ""))
        r = rows[0]
        if r["map"] != p.get("map"):
            raise ClientError(f"creature spawn {r['guid']} is on map {r['map']}, not the character's")
        veh = self.names.query(db, "SELECT VehicleId FROM creature_template WHERE entry = %s", (r["id"],))
        high = 0xF15 if veh and veh[0]["VehicleId"] else 0xF13      # a creature with a vehicle kit has a vehicle guid
        guid = (r["guid"] & 0xFFFFFFFF) | ((r["id"] & 0xFFFFF) << 32) | (high << 52)
        dist = ((r["x"] - p["x"]) ** 2 + (r["y"] - p["y"]) ** 2 + (r["z"] - p["z"]) ** 2) ** 0.5
        return guid, {"spawn": r["guid"], "entry": r["id"], "spawn_pos": {"x": r["x"], "y": r["y"], "z": r["z"]},
                      "distance": round(dist, 1)}

    async def _path(self, realm: str, w, x: float, y: float, z: float) -> dict:
        """mod-farsight GET /v1/path: the server's navmesh path from the character to (x, y, z)."""
        import httpx
        rc = self.cfg.realms[realm]
        if not rc.feed_url or not rc.feed_token:
            raise ClientError("no mod-farsight feed configured for path queries")
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(rc.feed_url + "/v1/path", headers={"Authorization": f"Bearer {rc.feed_token}"},
                                params={"guid": w.character.guid & 0xFFFFFFFF, "x": x, "y": y, "z": z})
        except httpx.HTTPError as e:
            raise ClientError(f"path query failed: {e}") from e
        if r.status_code == 404 and "not found" in r.text:
            raise ClientError("this worldserver's mod-farsight has no /v1/path; use path=false for a straight line")
        if r.status_code != 200:
            raise ClientError(f"path query: {r.status_code} {r.text[:200]}")
        return r.json()

    async def _npc_live(self, realm: str, w, spawn: int | None, entry: int | None) -> tuple[int, dict]:
        """_npc, then the guid of the creature the character really sees: several phased copies of an NPC
        often stand on one spot (one per phase), and only the one in the character's phase answers."""
        try:
            guid, info = await asyncio.to_thread(self._npc, realm, w, spawn, entry)
        except LookupError:
            # no spawn in the database: a creature a script summoned
            live = (await self.units(realm, w.character.guid, entry, 60)).get("units", []) if entry else []
            live = sorted((x for x in live if x.get("alive")), key=lambda x: x.get("dist", 0))
            if not live:
                raise
            x = live[0]
            pos = {"x": x["pos"][0], "y": x["pos"][1], "z": x["pos"][2]}
            return int(x["guid"]), {"spawn": 0, "entry": entry, "summoned": True, "spawn_pos": pos, "live_pos": pos,
                                    "distance": round(x.get("dist", 0), 1)}
        try:
            u = (await self.units(realm, w.character.guid, info["entry"], 60)).get("units", [])
        except (ClientError, ValueError, KeyError):
            return guid, info
        sp = info["spawn_pos"]
        same = [x for x in u if x.get("spawn") == info["spawn"]]
        if not same:
            # the chosen spawn is not visible: a visible copy on the same spot, or (by entry) the nearest one
            same = [x for x in u if abs(x["pos"][0] - sp["x"]) < 1 and abs(x["pos"][1] - sp["y"]) < 1] \
                or ([] if spawn else sorted(u, key=lambda x: x.get("dist", 0)))
        if same:
            x = same[0]
            guid = int(x["guid"])
            if x.get("spawn") and x["spawn"] != info["spawn"]:
                info = {**info, "spawn": x["spawn"], "visible_copy_of": info["spawn"]}
            if x.get("pos"):   # where it is now: NPCs on a waypoint path are rarely at their spawn point
                info = {**info, "live_pos": {"x": x["pos"][0], "y": x["pos"][1], "z": x["pos"][2]}}
        return guid, info

    async def units(self, realm: str, char_guid: int, entry: int | None = None, radius: float = 50,
                    objects: bool = False) -> dict:
        """mod-farsight GET /v1/units: live creatures near an online character, with their in-map guids
        (inside instances these differ from the DB spawn guid). `objects`: the game objects instead (`objects`
        in the answer; `spawned` false: hidden, like a chest that waits for its boss)."""
        import httpx
        rc = self.cfg.realms[realm]
        if not rc.feed_url or not rc.feed_token:
            raise ClientError("no mod-farsight feed configured")
        params = {"guid": char_guid & 0xFFFFFFFF, "radius": radius, **({"entry": entry} if entry else {}),
                  **({"objects": 1} if objects else {})}
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(rc.feed_url + "/v1/units", headers={"Authorization": f"Bearer {rc.feed_token}"},
                                params=params)
        except httpx.HTTPError as e:
            raise ClientError(f"units query failed: {e}") from e
        if r.status_code == 404 and "not found" in r.text:
            raise ClientError("this worldserver's mod-farsight has no /v1/units")
        if r.status_code != 200:
            raise ClientError(f"units query: {r.status_code} {r.text[:200]}")
        return r.json()

    async def player_info(self, realm: str, char_guid: int, quests: list[int] | None = None) -> dict | None:
        """mod-farsight GET /v1/player: an online character's live stats, equipment, bags and quest state (the
        reward state included), as the server has them now rather than as last saved. None when the
        worldserver's module has no /v1/player yet or the character is offline (callers fall back to the DB)."""
        import httpx
        rc = self.cfg.realms[realm]
        if not rc.feed_url or not rc.feed_token:
            return None
        params = {"guid": char_guid & 0xFFFFFFFF}
        if quests:
            params["quests"] = ",".join(str(int(q)) for q in quests[:50])
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(rc.feed_url + "/v1/player", headers={"Authorization": f"Bearer {rc.feed_token}"},
                                params=params)
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        return r.json()

    async def move(self, sid: int, actor: str, x: float, y: float, z: float, path: bool = True) -> dict:
        s = self._acting(sid)
        w = s["world"]
        try:
            if path:
                pr = await self._path(s["realm"], w, x, y, z)
                kinds = pr.get("type_names", [])
                if not pr.get("points") or "nopath" in kinds:
                    raise ClientError(f"no path on the navmesh to that point ({', '.join(kinds) or 'empty'}); "
                                      "path=false runs a straight line")
                res = await actions.move_path(w, pr["points"][1:] if len(pr["points"]) > 1 else pr["points"])
                end = pr["points"][-1]
                res.update(path=kinds, reached=math.dist(end, (x, y, z)) < 3.0)
            else:
                res = await actions.move_to(w, x, y, z)
                res["path"] = ["straight"]
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_move", {"session": sid, "to": [x, y, z], "yards": res["yards"],
                                                "path": res["path"]})
        return res

    async def interact(self, sid: int, actor: str, spawn: int | None = None, entry: int | None = None,
                       approach: bool = False) -> dict:
        s = self._acting(sid)
        w = s["world"]
        guid, info = await self._npc_live(s["realm"], w, spawn, entry)
        tries = 3 if approach else 1
        for attempt in range(tries):
            # walk to where the NPC is now (a walking NPC leaves its spawn point; the server answers within 5 yd)
            sp = info.get("live_pos") or info["spawn_pos"]
            p = w.position
            d = math.dist((p["x"], p["y"], p["z"]), (sp["x"], sp["y"], sp["z"]))
            info["distance"] = round(d, 1)
            if approach and d > 4:
                f = (d - 2.5) / d
                await self.move(sid, actor, p["x"] + (sp["x"] - p["x"]) * f, p["y"] + (sp["y"] - p["y"]) * f,
                                p["z"] + (sp["z"] - p["z"]) * f)
                info["distance"] = 2.5
            try:
                res = await actions.gossip_hello(w, guid)
                break
            except WorldError as e:
                if attempt + 1 < tries:
                    guid, info = await self._npc_live(s["realm"], w, spawn, entry)   # it may have walked on
                    continue
                where = "live position" if info.get("live_pos") else "spawn position"
                raise ClientError(f"{e}; NPC is {info['distance']} yards away ({where})") from e
        if attempt:
            info["tries"] = attempt + 1
        s["npc"] = guid
        self.store.audit(actor, "client_interact", {"session": sid, **{k: info[k] for k in ("spawn", "entry")}})
        return {**info, **res}

    async def spell_click(self, sid: int, actor: str, spawn: int | None = None, entry: int | None = None,
                          approach: bool = True) -> dict:
        """Spell click an NPC (a launcher, a vehicle to board): walk to where it is now, then click it."""
        s = self._acting(sid)
        w = s["world"]
        guid, info = await self._npc_live(s["realm"], w, spawn, entry)
        sp = info.get("live_pos") or info["spawn_pos"]
        p = w.position
        d = math.dist((p["x"], p["y"], p["z"]), (sp["x"], sp["y"], sp["z"]))
        if approach and d > 4:
            f = (d - 2.5) / d
            await self.move(sid, actor, p["x"] + (sp["x"] - p["x"]) * f, p["y"] + (sp["y"] - p["y"]) * f,
                            p["z"] + (sp["z"] - p["z"]) * f)
            d = 2.5
        try:
            # the click's spell may ask to face it (rescue spells with a cast time)
            await self._face_point(w, sp)
            await actions.spell_click(w, guid)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_spell_click", {"session": sid, **{k: info[k] for k in ("spawn", "entry")}})
        return {**info, "distance": round(d, 1), "clicked": True}

    async def area_trigger(self, sid: int, actor: str, trigger: int, enter: bool = True) -> dict:
        """Report an area trigger as the client does on walking in; the server checks that the character stands in it."""
        s = self._acting(sid)
        try:
            await actions.area_trigger(s["world"], trigger, enter)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_area_trigger", {"session": sid, "trigger": trigger, "enter": enter})
        return {"trigger": trigger, "enter": enter}

    async def use_object(self, sid: int, actor: str, spawn: int | None = None, entry: int | None = None,
                         spell: int | None = None, take: bool = False, approach: bool = True,
                         wait: float = 6.0, radius: float = 60) -> dict:
        """Use the nearest live game object (spawn, or entry): click it, or with `spell` cast that opening spell on
        it (chests, veins, quest objects). `loot`: what its loot window showed; `take`: take the items."""
        s = self._acting(sid)
        w = s["world"]
        u = (await self.units(s["realm"], w.character.guid, entry, radius, objects=True)).get("objects", [])
        near = sorted((x for x in u if x.get("spawned", True) and (not spawn or x.get("spawn") == spawn)),
                      key=lambda x: x.get("dist", 0))
        if not near:
            raise ClientError(f"no spawned game object {spawn or entry} within {radius:.0f} yards")
        go = near[0]
        guid = int(go["guid"])
        if approach and go["dist"] > 3:
            x, y, z = go["pos"]
            p = w.position
            d = math.dist((p["x"], p["y"], p["z"]), (x, y, z))
            f = max(0.0, (d - 2.0) / d)
            await self.move(sid, actor, p["x"] + (x - p["x"]) * f, p["y"] + (y - p["y"]) * f, p["z"] + (z - p["z"]) * f)
        out = {"object": go.get("entry"), "name": go.get("name"), "spawn": go.get("spawn"), "distance": go["dist"]}
        n0 = w.event_count
        try:
            if spell:
                out["cast"] = await actions.cast(w, int(spell), guid, wait, on_object=True)
                if not out["cast"]["ok"]:
                    return {**out, "ok": False, "result": out["cast"]["result"]}
            else:
                await actions.object_use(w, guid)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2.5:
                ev = [e for e in w.events_since(n0) if e.kind == "loot" and e.data["guid"] == guid]
                if ev:
                    out["loot"] = {k: ev[-1].data[k] for k in ("items", "gold", "currencies")}
                    if take and out["loot"]["items"]:
                        await actions.loot_take(w, guid, [i["slot"] for i in out["loot"]["items"]])
                        await asyncio.sleep(1)
                    await actions.loot_release(w, guid)
                    break
                await asyncio.sleep(0.1)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_use_object", {"session": sid, "entry": go.get("entry"), "spell": spell})
        return {**out, "ok": True, "result": "used"}

    async def gossip(self, sid: int, actor: str, index: int, menu: int | None = None, code: str = "") -> dict:
        s = self._acting(sid)
        if not s.get("npc"):
            raise ClientError("talk to an NPC first (interact)")
        try:
            res = await actions.gossip_select(s["world"], s["npc"], menu or 0, index, code)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_gossip", {"session": sid, "menu": menu, "index": index})
        return res

    CHARTER_ITEM = 5863

    async def charter(self, sid: int, actor: str, action: str, name: str = "") -> dict:
        """Guild charters: buy (from the registrar interacted with last), offer to a player, status, turn-in."""
        s = self._acting(sid)
        w = s["world"]
        me = w.character.guid & 0xFFFFFFFF
        db = self.cfg.realms[s["realm"]].characters_db
        out = {"action": action}
        try:
            if action == "buy":
                if not s.get("npc"):
                    raise ClientError("talk to a guild registrar first (interact)")
                await actions.petition_buy(w, s["npc"], name)
                await asyncio.sleep(1.5)
            petition = await asyncio.to_thread(
                self.names.query, db, "SELECT petitionguid, name FROM petition WHERE ownerguid = %s", (me,))
            if not petition:
                raise ClientError("this character has no charter" + (
                    " (needs 10 silver, no guild and a free, valid name)" if action == "buy" else ""))
            low = int(petition[0]["petitionguid"])
            if action == "offer":
                row = await asyncio.to_thread(self.names.query, db, "SELECT guid FROM characters WHERE name = %s", (name,))
                if not row:
                    raise ClientError(f"no character called {name}")
                await actions.petition_offer(w, low, int(row[0]["guid"]))
                await asyncio.sleep(3)
            elif action == "turn-in":
                out.update(await actions.petition_turn_in(w, low))
        except WorldError as e:
            raise ClientError(str(e)) from e
        signed = await asyncio.to_thread(
            self.names.query, db, "SELECT c.name FROM petition_sign s JOIN characters c ON c.guid = s.playerguid "
            "WHERE s.petitionguid = %s", (low,))
        self.store.audit(actor, "client_charter", {"session": sid, "action": action, "name": name})
        return {**out, "guild": petition[0]["name"], "signed_by": [r["name"] for r in signed]}

    async def battleground(self, sid: int, actor: str, action: str, bg_type: int = 0) -> dict:
        """Battleground queue of the character: join (type id, 32 = random), accept, leave-queue, leave."""
        w = self._acting(sid)["world"]
        out = {"action": action}
        try:
            if action == "join":
                out.update(await actions.bg_join(w, bg_type))
            elif action in ("accept", "leave-queue"):
                await actions.bg_port(w, action == "accept")
                await asyncio.sleep(3)
            elif action == "leave":
                await actions.bg_leave(w)
                await asyncio.sleep(3)
            else:
                raise ClientError("action: join, accept, leave-queue or leave")
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_battleground", {"session": sid, "action": action, "type": bg_type})
        return {**out, "position": w.position}

    async def quest(self, sid: int, actor: str, action: str, quest: int, reward: int = 0) -> dict:
        """Accept or hand in a quest at the NPC talked to last (interact first)."""
        s = self._acting(sid)
        if not s.get("npc"):
            raise ClientError("talk to the quest giver first (interact)")
        try:
            if action == "accept":
                res = await actions.quest_accept(s["world"], s["npc"], quest)
            elif action == "complete":
                res = await actions.quest_complete(s["world"], s["npc"], quest, reward)
            else:
                raise ClientError("action: accept or complete")
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, f"client_quest_{action}", {"session": sid, "quest": quest, "result": res["result"]})
        return res

    async def quest_from_item(self, sid: int, actor: str, item_low: int, quest: int) -> dict:
        """Accept a quest that an item in the bags starts (the item's guid as the quest giver)."""
        s = self._acting(sid)
        try:
            res = await actions.quest_accept(s["world"], item_low | (0x400 << 52), quest)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_quest_accept_item", {"session": sid, "quest": quest, "result": res["result"]})
        return {**res, "from_item": item_low}

    async def item_pos_wait(self, realm: str, char_guid: int, entry: int, timeout: float = 15.0) -> dict | None:
        """Where an item of `entry` is in the bags. Live from mod-farsight's /v1/player when it has it; else
        _item_pos after a .save, polled (the save reaches the DB in the background, sometimes seconds later)."""
        info = await self.player_info(realm, char_guid)
        if info is not None:
            for b in info.get("bags", []):
                if int(b["item"]) == int(entry):
                    rows = await asyncio.to_thread(
                        self.names.query, self.cfg.realms[realm].world_db,
                        "SELECT spellid_1, spellid_2, name FROM item_template WHERE entry = %s", (int(entry),))
                    it = rows[0] if rows else {"spellid_1": 0, "spellid_2": 0, "name": None}
                    return {"item_low": int(b["guid"]), "item": int(entry), "bag": b["bag"], "slot": b["slot"],
                            "pkt_bag": int(b["bag"]), "pkt_slot": int(b["slot"]), **it, "live": True}
            return None
        t_end = time.monotonic() + timeout
        while True:
            pos = await asyncio.to_thread(self._item_pos, realm, char_guid, entry)
            if pos or time.monotonic() >= t_end:
                return pos
            await asyncio.sleep(0.5)

    def _item_pos(self, realm: str, char_guid: int, entry: int) -> dict | None:
        """Where an item of `entry` is in the bags, as CMSG_USE_ITEM addresses it: backpack items are bag 255,
        slot 23-38; items in an equipped bag are bag 19-22 (the bag's own slot), slot 0-35. Saved data: .save first."""
        rows = self.names.query(
            self.cfg.realms[realm].characters_db,
            "SELECT ci.item AS item_low, ci.bag, ci.slot, ii.itemEntry AS item, it.spellid_1, it.spellid_2, it.name, "
            "(SELECT b.slot FROM character_inventory b WHERE b.guid = ci.guid AND b.bag = 0 AND b.item = ci.bag) AS bag_slot "
            "FROM character_inventory ci JOIN item_instance ii ON ii.guid = ci.item "
            "LEFT JOIN " + self.cfg.realms[realm].world_db + ".item_template it ON it.entry = ii.itemEntry "
            "WHERE ci.guid = %s AND ii.itemEntry = %s ORDER BY ci.bag, ci.slot", (char_guid, entry))
        for r in rows:
            if r["bag"] == 0 and 23 <= r["slot"] <= 38:
                return {**r, "pkt_bag": 255, "pkt_slot": r["slot"]}
            if r["bag"] and r["bag_slot"] is not None and 19 <= r["bag_slot"] <= 22:
                return {**r, "pkt_bag": r["bag_slot"], "pkt_slot": r["slot"]}
        return None

    async def use_item(self, sid: int, actor: str, entry: int, target_spawn: int | None = None,
                       target_entry: int | None = None, target_self: bool = False, wait: float = 6.0) -> dict:
        """Use the first item of `entry` in the bags, on an NPC (spawn, or the nearest live one of an entry),
        on the character, or with no target."""
        s = self._acting(sid)
        w = s["world"]
        cg = w.character.guid & 0xFFFFFFFF
        try:
            await actions.gm(w, "save", 1.0)
        except WorldError as e:
            raise ClientError(str(e)) from e
        pos = await self.item_pos_wait(s["realm"], cg, entry)
        if not pos:
            raise ClientError(f"item {entry} is not in {w.character.name}'s backpack or bags")
        spell = int(pos["spellid_1"] or pos["spellid_2"] or 0)
        target = 0
        if target_spawn or target_entry:
            target, info = await self._npc_live(s["realm"], w, target_spawn, target_entry)
            await self._face_point(w, info.get("live_pos") or info["spawn_pos"])
        elif target_self:
            target = w.character.guid
        try:
            res = await actions.use_item(w, pos["pkt_bag"], pos["pkt_slot"], pos["item_low"] | (0x400 << 52), spell,
                                         target, max(0.5, min(float(wait), 30.0)))
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_use_item", {"session": sid, "item": entry, "spell": spell,
                                                    "target_spawn": target_spawn, "target_entry": target_entry,
                                                    "result": res["result"]})
        return {**res, "item": entry, "name": pos["name"], "bag": pos["pkt_bag"], "slot": pos["pkt_slot"]}

    async def cast(self, sid: int, actor: str, spell: int, target_spawn: int | None = None,
                   target_self: bool = False, face: bool = True, wait: float = 6.0,
                   target_guid: int | None = None) -> dict:
        s = self._acting(sid)
        w = s["world"]
        target = 0
        if target_guid:
            target = int(target_guid)      # a unit by its full guid (e.g. a summoned test dummy)
        elif target_spawn:
            target, info = await self._npc_live(s["realm"], w, target_spawn, None)
            if face:
                await self._face_point(w, info["spawn_pos"])   # turn to it first, as a player would
        elif target_self:
            target = w.character.guid
        try:
            res = await actions.cast(w, spell, target, max(0.5, min(float(wait), 30.0)))
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_cast", {"session": sid, "spell": spell, "target_spawn": target_spawn,
                                                "result": res["result"]})
        return res

    async def attack(self, sid: int, actor: str, spawn: int | None = None, entry: int | None = None,
                     stop: bool = False, approach: bool = False) -> dict:
        """Start auto attack on an NPC (facing it first; approach: walk into melee range of where it is now
        first), or stop it."""
        s = self._acting(sid)
        w = s["world"]
        dist = None
        try:
            if stop:
                await actions.attack_stop(w)
                return {"attack": "stopped"}
            guid, info = await self._npc_live(s["realm"], w, spawn, entry)
            sp = info.get("live_pos") or info["spawn_pos"]
            p = w.position
            dist = math.dist((p["x"], p["y"], p["z"]), (sp["x"], sp["y"], sp["z"]))
            if approach and dist > 3.5:
                f = (dist - 2) / dist
                await self.move(sid, actor, p["x"] + (sp["x"] - p["x"]) * f, p["y"] + (sp["y"] - p["y"]) * f,
                                p["z"] + (sp["z"] - p["z"]) * f)
            elif approach and dist < 1.5:
                # standing on top of it (teleported to its spawn point): facing it is then any direction and
                # the swings miss ("facing the wrong way"); step 2 yards back first
                await self.move(sid, actor, sp["x"] - 2.0, sp["y"], p["z"])
            await self._face_point(w, sp)
            s["attack_ev0"] = w.event_count
            await actions.attack(w, guid)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_attack", {"session": sid, "spawn": spawn, "entry": entry})
        return {"attack": "started", "guid": guid, "distance": round(dist, 1) if dist is not None else None,
                **({"approached": True} if approach and dist is not None and (dist > 3.5 or dist < 1.5) else {})}

    def attack_events(self, sid: int) -> list[str]:
        """What the server said about the auto attack since it was last started: swing errors
        (not_in_range, bad_facing, dead_target, cant_attack) and stops."""
        s = self._acting(sid)
        w = s["world"]
        out = []
        for e in w.events_since(s.get("attack_ev0", w.event_count)):
            if e.kind == "attack_error":
                out.append(e.data["error"])
            elif e.kind == "attack_stop":
                out.append("stopped_by_server")
        return out

    async def vehicle_info(self, sid: int) -> dict:
        """The vehicle the character controls (SMSG_CLIENT_CONTROL_UPDATE), with its entry, live position and
        action bar spells (creature_template spell1-8), or {"vehicle": None}."""
        s = self._acting(sid)
        w = s["world"]
        g = getattr(w, "mover", None)
        if not g:
            return {"vehicle": None}
        u = (await self.units(s["realm"], w.character.guid, None, 30)).get("units", [])
        me = next((x for x in u if int(x["guid"]) == g), None)
        if not me:
            return {"vehicle": g, "entry": None, "note": "the vehicle is not in the live units list"}
        rows = await asyncio.to_thread(self.names.query, self.cfg.realms[s["realm"]].world_db,
                                       "SELECT " + ", ".join(f"spell{i}" for i in range(1, 9)) +
                                       " FROM creature_template WHERE entry = %s", (me["entry"],))
        spells = [int(rows[0][f"spell{i}"]) for i in range(1, 9)] if rows else []
        return {"vehicle": g, "entry": me["entry"], "name": me["name"], "pos": me["pos"], "spells": spells}

    async def drive(self, sid: int, actor: str, x: float, y: float, z: float, speed: float = 7.0) -> dict:
        """Drive the controlled vehicle to (x, y, z) in straight legs of up to 250 yards (its own movement
        packets, as the client sends them for the unit it moves)."""
        s = self._acting(sid)
        w = s["world"]
        v = await self.vehicle_info(sid)
        if not v.get("vehicle") or not v.get("pos"):
            raise ClientError("the character controls no vehicle" if not v.get("vehicle") else v["note"])
        start = tuple(v["pos"])
        total, legs = math.dist(start, (x, y, z)), 0
        try:
            while True:
                d = math.dist(start, (x, y, z))
                if d < 1:
                    break
                f = min(1.0, 250.0 / d)
                to = tuple(a + (b - a) * f for a, b in zip(start, (x, y, z)))
                await actions.move_to(w, *to, speed=speed, mover=v["vehicle"], start=start)
                start, legs = to, legs + 1
        except WorldError as e:
            raise ClientError(str(e)) from e
        v2 = await self.vehicle_info(sid)
        self.store.audit(actor, "client_drive", {"session": sid, "vehicle": v.get("entry"), "to": [x, y, z]})
        return {"vehicle": v.get("entry"), "yards": round(total, 1), "legs": legs, "now": v2.get("pos")}

    async def vehicle_exit(self, sid: int, actor: str) -> dict:
        s = self._acting(sid)
        try:
            await actions.vehicle_exit(s["world"])
        except WorldError as e:
            raise ClientError(str(e)) from e
        await asyncio.sleep(1.0)
        return {"exited": getattr(s["world"], "mover", None) is None}

    async def _face_point(self, w, pt: dict) -> float:
        p = w.position
        o = math.atan2(pt["y"] - p["y"], pt["x"] - p["x"]) % (2 * math.pi)
        if abs((p.get("o") or 0) - o) > 0.02:
            await actions.face(w, o)
            await asyncio.sleep(0.15)
        return o

    async def face(self, sid: int, actor: str, spawn: int | None = None, o: float | None = None) -> dict:
        """Turn to an NPC spawn, or to orientation o (radians)."""
        s = self._acting(sid)
        w = s["world"]
        try:
            if spawn:
                _, info = await asyncio.to_thread(self._npc, s["realm"], w, spawn, None)
                o = await self._face_point(w, info["spawn_pos"])
            elif o is not None:
                await actions.face(w, float(o) % (2 * math.pi))
                await asyncio.sleep(0.15)
            else:
                raise ClientError("give spawn or o")
        except WorldError as e:
            raise ClientError(str(e)) from e
        return {"o": round(w.position.get("o") or o, 3)}

    async def bags(self, sid: int) -> dict:
        """The session character's equipment and bags, live from mod-farsight /v1/player (#13), with item names."""
        s = self._get(sid)
        w = s["world"]
        if w.state != "in_world" or not w.character:
            raise ClientError("enter the world first")
        info = await self.player_info(s["realm"], w.character.guid & 0xFFFFFFFF)
        if info is None:
            raise ClientError("this worldserver's mod-farsight has no /v1/player (or the character is not online)")
        ids = sorted({int(x["item"]) for x in info.get("equipment", []) + info.get("bags", [])})
        names = {}
        if ids:
            rows = await asyncio.to_thread(
                self.names.query, self.cfg.realms[s["realm"]].world_db,
                "SELECT entry, name FROM item_template WHERE entry IN (" + ",".join(["%s"] * len(ids)) + ")", tuple(ids))
            names = {int(r["entry"]): r["name"] for r in rows}
        for x in info.get("equipment", []) + info.get("bags", []):
            x["name"] = names.get(int(x["item"]))
        return {"session": sid, "character": w.character.name, "equipment": info.get("equipment", []),
                "bags": info.get("bags", [])}

    async def equip(self, sid: int, actor: str, bag: int, slot: int, to: int | None = None,
                    item: int | None = None) -> dict:
        s = self._acting(sid)
        if item:
            # by item id: find it in the bags (live) and equip it from there
            pos = await self.item_pos_wait(s["realm"], s["world"].character.guid & 0xFFFFFFFF, int(item))
            if not pos:
                raise ClientError(f"item {item} is not in {s['world'].character.name}'s backpack or bags")
            bag, slot = int(pos["pkt_bag"]), int(pos["pkt_slot"])
        try:
            res = await actions.equip(s["world"], bag, slot, to)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_equip", {"session": sid, "bag": bag, "slot": slot, "to": to, **res})
        return res

    # ------------------------------------------------------------------ GM session (DEV): time controls, testchar
    def _gm_files(self) -> dict[str, str | None]:
        """Farsight's GM accounts for test characters: {USERNAME: credentials file}, the main one (None) first."""
        out = {self._creds()[0].upper(): None}
        for f in self.cfg.client_extra_gm_files:
            out.setdefault(self._creds(f)[0].upper(), f)
        return out

    def _account_chars(self, realm: str, users: list[str]) -> dict[str, int]:
        rows = self.names.query(self.cfg.realms[realm].characters_db,
                                "SELECT a.username, COUNT(c.guid) AS n FROM " + self.cfg.auth_db + ".account a "
                                "LEFT JOIN characters c ON c.account = a.id AND c.deleteDate IS NULL "
                                "WHERE a.username IN (" + ",".join(["%s"] * len(users)) + ") GROUP BY a.username",
                                tuple(users))
        n = {r["username"].upper(): int(r["n"]) for r in rows}
        return {u: n.get(u, 0) for u in users}

    async def _gm_account_for(self, realm: str, character: str | None, new: bool = False) -> str:
        """Which of Farsight's GM accounts a session needs: the one that owns `character`; for a new
        character the first one with a free slot; otherwise the main account (its GM character)."""
        files = self._gm_files()
        main = next(iter(files))
        if new:
            counts = await asyncio.to_thread(self._account_chars, realm, list(files))
            free = [u for u in files if counts[u] < self.cfg.client_chars_per_account]
            if not free:
                # make room: erase the least recently played quest-test character that a restore brings back
                saves = getattr(self, "charsaves", None)
                try:
                    gone = await saves.evict("farsight", realm, list(files)) if saves else None
                except Exception as e:  # noqa: BLE001  (SaveError)
                    raise ClientError(f"all of Farsight's GM accounts are full and freeing a slot failed: {e}") from e
                if gone:
                    counts = await asyncio.to_thread(self._account_chars, realm, list(files))
                    free = [u for u in files if counts[u] < self.cfg.client_chars_per_account]
            if not free:
                raise ClientError(f"all of Farsight's GM accounts are full ({self.cfg.client_chars_per_account} "
                                  "characters each); add one to [client] extra_gm_credentials_files")
            return free[0]
        if character:
            try:
                c = await asyncio.to_thread(self._char_row, realm, character)
            except LookupError:
                return main
            if (c["username"] or "").upper() in files:
                return c["username"].upper()
        return main

    async def _gm_session(self, realm: str, actor: str, character: str | None = None,
                          new: bool = False) -> tuple[int, dict]:
        """An admin testing session on one of Farsight's own GM accounts (the one that owns `character`),
        in the world as `character` (default the configured GM character). Reused while it stays open.
        new=True: a session at character select on an account with a free character slot."""
        self._realm(realm)
        cur = None if (character or new) else next(
            (x["world"].account for x in self.sessions.values() if not x["owner"] and not x["remote"]
             and x["realm"] == realm and x["world"].state in ("in_world", "char_select")), None)
        user = cur or await self._gm_account_for(realm, character, new)   # no character: stay on the open session
        sid = next((i for i, x in self.sessions.items() if not x["owner"] and not x["remote"] and x["realm"] == realm
                    and x["world"].account == user and x["world"].state in ("in_world", "char_select")), None)
        if sid is None:
            # one GM session at a time: close the other accounts' (each holds a world connection)
            for i, x in list(self.sessions.items()):
                if not x["owner"] and not x["remote"] and x["realm"] == realm:
                    await self._close(i, "switching GM test account")
            sid = (await self.open(realm, actor, gm_file=self._gm_files()[user]))["id"]
        if new:
            s = self.sessions[sid]
            if s["world"].state == "in_world":
                await self.logout(sid, actor)
            if s["world"].state != "char_select":     # kicked out of a refused logout: start over
                await self._close(sid, "kicked after a refused logout")
                return await self._gm_session(realm, actor, character, new)
            return sid, s
        s = self.sessions[sid]
        w = s["world"]
        want = character or (w.character.name if w.state == "in_world" and w.character else self.cfg.client_gm_character)
        if w.state == "in_world" and w.character and w.character.name.lower() != want.lower():
            await self.logout(sid, actor)
            if w.state != "char_select":
                await self._close(sid, "kicked after a refused logout")
                return await self._gm_session(realm, actor, character, new)
        if w.state == "char_select":
            await self.enter(sid, actor, want)
        return sid, s

    async def gm(self, realm: str, actor: str, command: str, target: int = 0, character: str | None = None,
                 wait: float | None = 1.5) -> dict:
        """wait=None: return as soon as the server has run it (actions.gm)."""
        sid, s = await self._gm_session(realm, actor, character)
        w = s["world"]
        try:
            actions.set_selection(w, target)
            out = await actions.gm(w, command, wait)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_gm", {"session": sid, "realm": realm, "command": command, "target": target})
        return {"session": sid, "as": w.character.name, "command": command, "output": out}

    def _char_row(self, realm: str, name: str) -> dict:
        rows = self.names.query(self.cfg.realms[realm].characters_db,
                                "SELECT c.guid, c.name, c.online, c.account, a.username FROM characters c "
                                "LEFT JOIN " + self.cfg.auth_db + ".account a ON a.id = c.account "
                                "WHERE c.name = %s AND c.deleteDate IS NULL", (name,))
        if not rows:
            raise LookupError(f"no character {name!r} on {realm}")
        return rows[0]

    async def _target(self, realm: str, actor: str, name: str) -> tuple[int, str | None]:
        """Who the GM command acts on: an online character is selected; an offline character of Farsight's
        own account is logged in instead (so the command applies to itself). Others must be online."""
        c = await asyncio.to_thread(self._char_row, realm, name)
        if (c["username"] or "").upper() in self._gm_files():
            return 0, c["name"]
        if not c["online"]:
            raise ClientError(f"{c['name']} is offline; the server keeps cooldowns and instance binds of online "
                              "characters in memory, so log it in first")
        return c["guid"], None

    async def reset_cooldowns(self, realm: str, actor: str, name: str) -> dict:
        target, own = await self._target(realm, actor, name)
        return {"character": name, **await self.gm(realm, actor, "cooldown", target, own)}

    async def unbind(self, realm: str, actor: str, name: str, map_id: int | None = None,
                     difficulty: int | None = None) -> dict:
        target, own = await self._target(realm, actor, name)
        cmd = f"instance unbind {map_id if map_id else 'all'}" + (f" {difficulty}" if difficulty is not None else "")
        return {"character": name, **await self.gm(realm, actor, cmd, target, own)}

    async def respawn(self, realm: str, actor: str, map_id: int, x: float, y: float, z: float) -> dict:
        """Respawn dead creatures around a point: the GM character goes there (.go xyz), then .respawn."""
        sid, s = await self._gm_session(realm, actor)
        w = s["world"]
        go = await self.gm(realm, actor, f"go xyz {x:.2f} {y:.2f} {z:.2f} {map_id}", 0, None, wait=3.0)
        p = w.position
        if p.get("map") != map_id or abs(p["x"] - x) > 5 or abs(p["y"] - y) > 5:
            raise ClientError(f"the GM character did not reach the point ({go['output'] or 'no answer'})")
        res = await self.gm(realm, actor, "respawn", 0, None)
        return {"at": {"map": map_id, "x": x, "y": y, "z": z}, "as": w.character.name,
                "note": "creatures within the GM character's grid activation range respawned", **res}

    async def create_and_equip(self, realm: str, actor: str, name: str, race: int | None, class_id: int | None,
                               gender: int, level: int | None, items: list[int], gold: int) -> dict:
        """testchar: create a character on Farsight's own account through the game protocol, then log it in
        and add, equip and save its gear with GM commands. No database writes."""
        created = None
        if race and class_id:
            sid, s = await self._gm_session(realm, actor, new=True)
            created = await self.create(sid, actor, name, race, class_id, gender)
            if created.get("result") != "success":
                raise ClientError(f"character create failed: {created['result']}")
        sid, s = await self._gm_session(realm, actor, name)
        w = s["world"]                      # the character just entered (not the one the session had before)
        steps = []
        if level and level > w.character.level:
            steps.append(await self.gm(realm, actor, f"levelup {level - w.character.level}", 0, None, wait=1.0))
        if gold:
            steps.append(await self.gm(realm, actor, f"modify money {int(gold) * 10000}", 0, None, wait=0.6))
        equipped, used = None, set()
        for i in range(0, len(items), 6):   # in batches: a new character's backpack has 16 slots
            for it in items[i:i + 6]:
                steps.append(await self.gm(realm, actor, f"additem {it}", 0, None, wait=0.6))
            await self.gm(realm, actor, "save", 0, None, wait=1.5)
            equipped = await self.equip_bags(realm, actor, items[i:i + 6], used)
        if equipped is None:
            equipped = await self.equip_bags(realm, actor, [])
        equipped["gear_items"] = len(items)
        equipped["missing"] = [it for it in items if it not in equipped["equipped_slots"].values()]
        return {"created": bool(created), "character": w.character.name, "session": sid, "equipped": equipped,
                "gm_output": [o for st in steps for o in st["output"]][-20:]}

    async def equip_bags(self, realm: str, actor: str, items: list[int], used: set[int] | None = None) -> dict:
        """Put the given items from the GM session character's backpack (as last saved) into their equipment
        slots, one explicit swap each (autoequip picks the first ring/trinket slot every time and will not
        replace a two-handed weapon with a one-hander), then save."""
        sid, s = await self._gm_session(realm, actor)
        w = s["world"]
        guid = w.character.guid & 0xFFFFFFFF
        db = self.cfg.realms[realm].characters_db
        inv_sql = ("SELECT ci.slot, ii.itemEntry AS item FROM character_inventory ci JOIN item_instance ii ON ii.guid = ci.item "
                   "WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot {} ORDER BY ci.slot")
        n0 = w.event_count
        if items:
            bag = await asyncio.to_thread(self.names.query, db, inv_sql.format("BETWEEN 23 AND 38"), (guid,))
            itypes = {r["entry"]: r["InventoryType"] for r in await asyncio.to_thread(
                self.names.query, self.cfg.realms[realm].world_db,
                "SELECT entry, InventoryType FROM item_template WHERE entry IN (" + ",".join(["%s"] * len(items)) + ")",
                tuple(items))}
            fixed = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 20: 4, 6: 5, 7: 6, 8: 7, 9: 8, 10: 9, 16: 14, 19: 18,
                     17: 15, 21: 15, 15: 15, 26: 15, 22: 16, 14: 16, 23: 16}
            pairs = {11: [10, 11], 12: [12, 13], 13: [15, 16]}
            used = set() if used is None else used
            pos = {}
            for r in bag:
                pos.setdefault(r["item"], r["slot"])
            for it in items:
                if it not in pos:
                    continue
                t = itypes.get(it)
                to = fixed.get(t) if t in fixed else next((x for x in pairs.get(t, []) if x not in used), None)
                if to is None or to in used:
                    continue
                used.add(to)
                actions.swap_inv(w, pos[it], to)
                await asyncio.sleep(0.3)
        await self.gm(realm, actor, "save", 0, None, wait=1.5)
        eq = await asyncio.to_thread(self.names.query, db, inv_sql.format("< 19"), (guid,))
        errs = sorted({str(e.data["result"]) for e in w.events_since(n0) if e.kind == "equip_error"})
        return {"character": w.character.name, "errors": errs, "equipped_slots": {r["slot"]: r["item"] for r in eq}}

    # ------------------------------------------------------------------ guild chat, calendar (7c)
    async def guild_chat(self, sid: int, actor: str, text: str, officer: bool = False) -> dict:
        s = self._remote(sid)
        text = text.strip()
        if not 0 < len(text.encode()) <= 255:
            raise ClientError("message must be 1-255 bytes")
        now = time.time()
        s["chats"] = [t for t in s["chats"] if t > now - 60]
        if len(s["chats"]) >= self.CHATS_PER_MIN:
            raise ClientError(f"rate limit: at most {self.CHATS_PER_MIN} messages a minute")
        s["chats"].append(now)
        try:
            await s["world"].chat("officer" if officer else "guild", text)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "remote_guild_chat", {"session": sid, "account": s["world"].account,
                                                     "character": s["world"].character.name, "officer": officer,
                                                     "text": text})
        return {"sent": True, "channel": "officer" if officer else "guild"}

    def _invites(self, realm: str, char_guid: int) -> list[dict]:
        db = self.cfg.realms[realm].characters_db
        return self.names.query(db,
                                "SELECT i.id AS invite, i.event, i.status, e.title, e.description, e.type, e.eventtime, "
                                "e.flags, c.name AS creator FROM calendar_invites i JOIN calendar_events e ON "
                                "e.id = i.event LEFT JOIN characters c ON c.guid = e.creator WHERE i.invitee = %s "
                                "AND e.eventtime > UNIX_TIMESTAMP() - 86400 ORDER BY e.eventtime", (char_guid,))

    async def calendar_list(self, sid: int) -> dict:
        s = self._remote(sid)
        w = s["world"]
        rows = await asyncio.to_thread(self._invites, s["realm"], w.character.guid & 0xFFFFFFFF)
        for r in rows:
            r["status"] = calendar.STATUS_NAMES.get(r["status"], r["status"])
            r["locked"] = bool(r.pop("flags") & 0x10)
        return {"character": w.character.name, "invites": rows}

    async def calendar_rsvp(self, sid: int, actor: str, invite_id: int, status: str) -> dict:
        s = self._remote(sid)
        w = s["world"]
        # the server does not check that the invite is this character's: check it here
        rows = await asyncio.to_thread(self._invites, s["realm"], w.character.guid & 0xFFFFFFFF)
        inv = next((r for r in rows if r["invite"] == invite_id), None)
        if not inv:
            raise LookupError(f"invite {invite_id} is not {w.character.name}'s (or the event is over)")
        try:
            res = await calendar.rsvp(w, inv["event"], invite_id, status)
        except WorldError as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "remote_calendar_rsvp", {"session": sid, "account": w.account,
                                                        "character": w.character.name, "event": inv["event"],
                                                        "invite": invite_id, "status": status, "ok": res["ok"]})
        return {"title": inv["title"], **res}


AH_MAIL_ACTIONS = {0: "outbid", 1: "won", 2: "sold", 3: "expired", 4: "cancelled_to_bidder", 5: "cancelled",
                   6: "sale_pending"}


def ah_notifications(names, cfg, realm: str, account_id: int, days: int = 14) -> list[dict]:
    """Auction house mail of the account's characters (read-only): outbid, won, sold, expired, cancelled.
    Works without any game login. Subject format: item:randomProp:action:auctionId:count."""
    db = cfg.realms[realm].characters_db
    rows = names.query(db, "SELECT m.id, m.subject, m.money, m.has_items, m.deliver_time, m.expire_time, "
                           "m.checked, c.name AS `character` FROM mail m JOIN characters c ON c.guid = m.receiver "
                           "WHERE c.account = %s AND m.messageType = 2 AND m.deliver_time > UNIX_TIMESTAMP() - %s "
                           "ORDER BY m.deliver_time DESC LIMIT 100", (account_id, days * 86400))
    out = []
    now = time.time()
    for r in rows:
        parts = (r["subject"] or "").split(":")
        try:
            item, _rp, action, aid = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
            count = int(parts[4]) if len(parts) > 4 else 1
        except (ValueError, IndexError):
            continue
        out.append({"mail": r["id"], "character": r["character"], "kind": AH_MAIL_ACTIONS.get(action, action),
                    "item": item, "count": count, "auction": aid, "money": r["money"],
                    "has_item": bool(r["has_items"]), "t": int(r["deliver_time"]) * 1000,
                    "arrived": r["deliver_time"] <= now, "read": bool(r["checked"] & 1)})
    return out
