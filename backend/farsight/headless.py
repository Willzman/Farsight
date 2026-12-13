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
import os
import re
import secrets
import time
from pathlib import Path

try:
    from farsight_client import AuthError, WorldError, WorldSession, login
    from farsight_client import auction, mail
except ImportError:  # the client package is installed by deploy/update.sh
    WorldSession = None  # type: ignore


class ClientError(Exception):
    pass


NAME_RX = re.compile(r"[A-Za-z]{2,12}")


class HeadlessClients:
    MAX_SESSIONS = 3
    IDLE_S = 30 * 60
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

    # ------------------------------------------------------------------ guards
    def _realm(self, realm: str):
        dev = self.cfg.devtools_realm
        if realm != dev or realm not in self.cfg.realms:
            raise ClientError(f"headless client sessions run on the {dev} realm only; {realm!r} refused")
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
        return {"id": sid, "realm": s["realm"], "actor": s["actor"], "remote": s["remote"], **s["world"].status(),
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

    async def open(self, realm: str, actor: str, account: str | None = None, kick: bool = False) -> dict:
        """account=None: Farsight's service account (7a). account=NAME: a remote session (7c) for a DEV
        test player account, flagged for mod-farsight-remote."""
        r = self._realm(realm)
        if WorldSession is None:
            raise ClientError("farsight_client is not installed (deploy/update.sh installs client/)")
        secret = None
        if account:
            user, pw, secret = self._remote_account(realm, account)
            online = await asyncio.to_thread(self._online_characters, realm, user.upper())
            if online and not kick:
                raise ClientError(f"{user.upper()} is in game ({', '.join(online)}); logging in remotely kicks it. "
                                  "Repeat with kick=true to go ahead.")
        async with self._lock:
            if len(self.sessions) >= self.MAX_SESSIONS:
                raise ClientError(f"at most {self.MAX_SESSIONS} client sessions; close one first")
            if not account:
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
            w = WorldSession(self.cfg.client_world_host, port, user, K, r.id, remote_secret=secret)
            try:
                await w.connect()
            except Exception as e:
                await w.close()
                raise ClientError(f"world connect failed: {e}") from e
            sid = next(self._ids)
            now = time.time()
            self.sessions[sid] = {"world": w, "realm": realm, "actor": actor, "started": now, "used": now,
                                  "remote": bool(secret), "auctions": {}, "confirm": {}, "bids": [],
                                  "last_search": 0.0}
        self.store.audit(actor, "client_open", {"session": sid, "realm": realm, "account": w.account,
                                                "remote": bool(secret)})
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
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_enter", {"session": sid, "character": c.name})
        return res

    async def chat(self, sid: int, actor: str, channel: str, text: str, to: str | None = None) -> dict:
        w = self._get(sid)["world"]
        try:
            await w.chat(channel, text, to)
        except (WorldError, ValueError) as e:
            raise ClientError(str(e)) from e
        self.store.audit(actor, "client_chat", {"session": sid, "channel": channel, "to": to, "text": text[:255]})
        return {"sent": True, "channel": channel}

    async def logout(self, sid: int, actor: str) -> dict:
        w = self._get(sid)["world"]
        try:
            res = await w.logout()
        except (WorldError, ValueError) as e:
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
