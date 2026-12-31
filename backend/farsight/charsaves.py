"""Saved states of single test characters (DEV and the sweep realm, Farsight's own GM-account characters only).

A save is the server's own character dump (`.pdump write`), kept under `<data_dir>/charsaves/<name>/`.
A restore erases the character (`.character erase`) and loads the dump back with the same guid and
account (`.pdump load`), so the character is exactly as saved: level, gear, bags, spells, talents,
quests (with objective progress), reputation, currencies, position. Farsight itself writes nothing to
the game databases (but characters.realm on the sweep realm's throwaway copy, see devtools): the
worldserver does both through its GM commands, on a test realm, for characters of Farsight's own GM
test accounts only. Needs fork PR "Character dumps" (pdump fixes).
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import uuid
from pathlib import Path

from .store import now_ms

LABEL_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


class SaveError(Exception):
    pass


class CharSaves:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self.dir = Path(self.cfg.data_dir) / "charsaves"
        self.lock = asyncio.Lock()

    # ------------------------------------------------------------------ guards
    def _realm(self, realm: str):
        if not self.cfg.test_realm(realm):
            raise SaveError(f"character saves are for the test realms only ({self.cfg.devtools_realm}, sweep realm); "
                            f"{realm!r} refused")
        return self.cfg.realms[realm]

    def _row(self, realm: str, name: str) -> dict | None:
        rows = self.fs.names.query(
            self.cfg.realms[realm].characters_db,
            "SELECT c.guid, c.name, c.account, a.username, c.online, c.level, c.race, c.class, c.map, "
            "c.position_x, c.position_y, c.position_z FROM characters c LEFT JOIN " + self.cfg.auth_db +
            ".account a ON a.id = c.account WHERE c.name = %s AND c.deleteDate IS NULL", (name,))
        return rows[0] if rows else None

    def _guid_owner(self, realm: str, guid: int) -> str | None:
        rows = self.fs.names.query(self.cfg.realms[realm].characters_db,
                                   "SELECT name FROM characters WHERE guid = %s", (guid,))
        return rows[0]["name"] if rows else None

    def _own(self, username: str | None) -> bool:
        return (username or "").upper() in self.fs.headless._gm_files()

    @staticmethod
    def _label(label: str) -> str:
        label = str(label or "").strip().lower()
        if not LABEL_RX.match(label):
            raise SaveError("label: lowercase letters, digits, - and _ (up to 48)")
        return label

    def _path(self, name: str, label: str) -> Path:
        return self.dir / name.lower() / f"{label}.dump"

    def _bin(self, realm: str) -> Path:
        r = self.cfg.realms[realm]
        p = Path(r.work_dir or self.cfg.world_bin_dir)
        if not p.is_dir():
            raise SaveError(f"{p} is not a folder (the {realm} worldserver's working folder: [realms.{realm}] "
                            "work_dir, or [devtools] world_bin_dir)")
        return p

    def _ra(self, actor: str, realm: str, command: str) -> str:
        res = self.fs.commands.run(actor, realm, command, True, "charsave")
        if not res.get("ok"):
            raise SaveError(f"{command.split()[0]} {command.split()[1]}: {res.get('error') or 'failed'}")
        return res.get("output") or ""

    async def _offline(self, realm: str, actor: str, name: str) -> None:
        """Log the character out of Farsight's own session if it's in, then wait until it is offline."""
        hc = self.fs.headless
        for sid, s in list(hc.sessions.items()):
            w = s["world"]
            if s["realm"] == realm and w.state == "in_world" and w.character and w.character.name.lower() == name.lower():
                await hc.logout(sid, actor)
        for _ in range(30):
            r = await asyncio.to_thread(self._row, realm, name)
            if not r or not r["online"]:
                return
            await asyncio.sleep(0.5)
        raise SaveError(f"{name} is still online (someone else is playing it?)")

    def _evict_sync(self, actor: str, realm: str, accounts: list[str]) -> str | None:
        """Free a character slot on one of `accounts`: erase the quest-test character (Fq...) there that
        was played least recently, is offline and has a save with its current guid (so a restore brings
        it back). Returns its name, or None when there is no such character."""
        rows = self.fs.names.query(
            self.cfg.realms[realm].characters_db,
            "SELECT c.guid, c.name, a.username FROM characters c JOIN " + self.cfg.auth_db + ".account a "
            "ON a.id = c.account WHERE c.name LIKE 'Fq%%' AND c.online = 0 AND c.deleteDate IS NULL "
            "AND a.username IN (" + ",".join(["%s"] * len(accounts)) + ") ORDER BY c.logout_time, c.guid",
            tuple(u.upper() for u in accounts))
        for r in rows:
            metas = [m for m in self.list(r["name"]) if m.get("guid") == r["guid"]
                     and self._path(r["name"], m["label"]).is_file()]
            if not metas:
                continue
            out = self._ra(actor, realm, f"character erase {r['name']}")
            if "deleted" not in out.lower():
                raise SaveError(f"character erase {r['name']}: {out.strip()[:200]}")
            self.fs.store.audit(actor, "charsave_evict", {"realm": realm, "name": r["name"],
                                                          "account": r["username"], "saves": [m["label"] for m in metas]})
            return r["name"]
        return None

    async def evict(self, actor: str, realm: str, accounts: list[str]) -> str | None:
        self._realm(realm)
        async with self.lock:
            return await asyncio.to_thread(self._evict_sync, actor, realm, accounts)

    # ------------------------------------------------------------------ API
    def list(self, name: str | None = None) -> list[dict]:
        out = []
        for meta in sorted(self.dir.glob("*/*.json")):
            if name and meta.parent.name != name.lower():
                continue
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            m["size"] = meta.with_suffix(".dump").stat().st_size if meta.with_suffix(".dump").is_file() else None
            out.append(m)
        return sorted(out, key=lambda m: (m["name"], m["label"]))

    async def save(self, actor: str, realm: str, name: str, label: str, note: str = "") -> dict:
        self._realm(realm)
        label = self._label(label)
        async with self.lock:
            r = await asyncio.to_thread(self._row, realm, name)
            if not r:
                raise SaveError(f"no character {name!r} on {realm}")
            if not self._own(r["username"]):
                raise SaveError(f"{r['name']} is not on one of Farsight's GM test accounts; only those are saved")
            await self._offline(realm, actor, r["name"])
            t0 = time.monotonic()
            tmp = f"farsight-save-{uuid.uuid4().hex[:12]}.dump"
            out = await asyncio.to_thread(self._ra, actor, realm, f"pdump write {tmp} {r['name']}")
            src = self._bin(realm) / tmp
            if "success" not in out.lower() or not src.is_file():
                raise SaveError(f"pdump write failed: {out.strip()[:200]}")
            dst = self._path(r["name"], label)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), dst)
            meta = {"name": r["name"], "label": label, "guid": r["guid"], "account": r["account"],
                    "username": r["username"], "level": r["level"], "race": r["race"], "class": r["class"],
                    "map": r["map"], "pos": [round(r["position_x"], 1), round(r["position_y"], 1), round(r["position_z"], 1)],
                    "t": now_ms(), "actor": actor, "note": note[:200]}
            dst.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
            self.fs.store.audit(actor, "charsave_save", {"realm": realm, "name": r["name"], "label": label})
            return {**meta, "size": dst.stat().st_size, "seconds": round(time.monotonic() - t0, 1)}

    async def restore(self, actor: str, realm: str, name: str, label: str) -> dict:
        self._realm(realm)
        label = self._label(label)
        dump = self._path(name, label)
        if not dump.is_file():
            raise SaveError(f"no save {label!r} for {name}")
        meta = json.loads(dump.with_suffix(".json").read_text(encoding="utf-8"))
        async with self.lock:
            r = await asyncio.to_thread(self._row, realm, meta["name"])
            if r and not self._own(r["username"]):
                raise SaveError(f"{meta['name']} is no longer on Farsight's GM test accounts")
            # another guid (e.g. the nightly sweep restored an older DEV snapshot): it is still Farsight's own
            # test character, and the save is what the test wants, so it is replaced like any restore
            guid = int(meta["guid"])
            taken = await asyncio.to_thread(self._guid_owner, realm, guid)
            if taken and taken.lower() != meta["name"].lower():
                guid = 0          # the save's guid belongs to another character there: load under a new one
            if not self._own(meta["username"]):
                raise SaveError(f"the save belongs to account {meta['username']}, not one of Farsight's")
            t0 = time.monotonic()
            hc = self.fs.headless
            if r:
                await self._offline(realm, actor, meta["name"])
            # an open GM session at character select keeps the old character list; close Farsight's GM
            # sessions so the next one sees the restored character
            for sid, s in list(hc.sessions.items()):
                if s["realm"] == realm and not s["owner"] and not s["remote"]:
                    await hc._close(sid, "character restore")
            tmp = f"farsight-restore-{uuid.uuid4().hex[:12]}.dump"
            shutil.copy(dump, self._bin(realm) / tmp)
            try:
                if r:
                    out = await asyncio.to_thread(self._ra, actor, realm, f"character erase {meta['name']}")
                    if "deleted" not in out.lower():
                        raise SaveError(f"character erase: {out.strip()[:200]}")
                    # the erase is committed in the background: until its row is gone, pdump load
                    # refuses the guid ("Character guid N in use!")
                    # the erase is committed in the background, and the kicked character can stay in the
                    # world a while: until both are gone, pdump load refuses the guid ("Character guid N in
                    # use!") and a load under a new guid would make a second character of the same name
                    for _ in range(120):
                        if not await asyncio.to_thread(self._row, realm, meta["name"]):
                            break
                        await asyncio.sleep(0.25)
                    else:
                        raise SaveError(f"{meta['name']} was still there 30 s after character erase")
                account = meta["account"]
                moved_to = None
                load = f"pdump load {tmp} {account} {meta['name']}" + (f" {guid}" if guid else "")
                out = await asyncio.to_thread(self._ra, actor, realm, load)
                for attempt in range(15):
                    if not guid or "in use" not in out.lower():
                        break
                    await asyncio.sleep(2)
                    if attempt == 14:
                        owner = await asyncio.to_thread(self._guid_owner, realm, guid)
                        if owner and owner.lower() != meta["name"].lower():
                            guid = 0      # another character has it: load under a new guid
                            load = f"pdump load {tmp} {account} {meta['name']}"
                        else:
                            raise SaveError(f"pdump load: guid {guid} still in use 30 s after the erase")
                    out = await asyncio.to_thread(self._ra, actor, realm, load)
                if "max amount" in out.lower():
                    # the account is full: make room by erasing another saved quest-test character there
                    gone = await asyncio.to_thread(self._evict_sync, actor, realm, [meta["username"]])
                    if gone:
                        out = await asyncio.to_thread(self._ra, actor, realm, load)
                if "max amount" in out.lower():
                    # still full (e.g. a freshly restored sweep realm, where the main account holds the class
                    # test characters): load it on another of Farsight's GM accounts with room
                    for user in self.fs.headless._gm_files():
                        if user == (meta["username"] or "").upper():
                            continue
                        rows = await asyncio.to_thread(
                            self.fs.names.query, self.cfg.realms[realm].characters_db,
                            "SELECT a.id, (SELECT COUNT(*) FROM characters c WHERE c.account = a.id AND c.deleteDate "
                            "IS NULL) AS n FROM " + self.cfg.auth_db + ".account a WHERE a.username = %s", (user,))
                        if not rows:
                            continue
                        if int(rows[0]["n"]) >= 11 \
                                and not await asyncio.to_thread(self._evict_sync, actor, realm, [user]):
                            continue      # full, and no saved quest-test character there to make room with
                        account = int(rows[0]["id"])
                        load = f"pdump load {tmp} {account} {meta['name']}" + (f" {guid}" if guid else "")
                        out = await asyncio.to_thread(self._ra, actor, realm, load)
                        if "success" in out.lower():
                            moved_to = (account, user)
                            break
                if "max amount" in out.lower():
                    raise SaveError(f"account {meta['username']} is full: {out.strip()[:200]}")
                if "success" not in out.lower():
                    raise SaveError(f"pdump load: {out.strip()[:200]}")
                # the load is committed in the background and can still fail: check it really came back
                for _ in range(30):
                    r2 = await asyncio.to_thread(self._row, realm, meta["name"])
                    # pdump load can ignore the guid it is given (one past the realm's highest guid, e.g.
                    # after the DEV snapshot restore) and use a new one: any fresh row of the name counts
                    if r2 and (r2["guid"] == guid or r2["guid"] != (r or {}).get("guid")):
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise SaveError(f"{meta['name']} did not come back after pdump load (the worldserver's "
                                    "DBErrors.log has the reason); the dump is kept, restore again once fixed")
                if realm == self.cfg.sweep_realm and realm != self.cfg.devtools_realm:
                    # pdump load keeps the dump's characters.realm (DEV's for DEV saves): the sweep realm's
                    # character list would not show it
                    await asyncio.to_thread(self.fs.devtools.sweep_realm_ids, realm)
            finally:
                (self._bin(realm) / tmp).unlink(missing_ok=True)
            if moved_to:
                # loaded on another of Farsight's accounts: the save follows, so the next restore goes there
                for mp in (self.dir / meta["name"].lower()).glob("*.json"):
                    try:
                        m = json.loads(mp.read_text(encoding="utf-8"))
                        m["account"], m["username"] = moved_to
                        mp.write_text(json.dumps(m, indent=1), encoding="utf-8")
                    except (OSError, ValueError):
                        pass
            if r2["guid"] != meta["guid"]:
                # loaded under a new guid: the save's metadata follows, so the next restore matches it
                for mp in (self.dir / meta["name"].lower()).glob("*.json"):
                    try:
                        m = json.loads(mp.read_text(encoding="utf-8"))
                        if m.get("guid") == meta["guid"]:
                            m["guid"] = r2["guid"]
                            mp.write_text(json.dumps(m, indent=1), encoding="utf-8")
                    except (OSError, ValueError):
                        pass
            self.fs.store.audit(actor, "charsave_restore", {"realm": realm, "name": meta["name"], "label": label,
                                                            "guid": r2["guid"], "save_guid": meta["guid"]})
            return {"restored": True, "name": meta["name"], "label": label, "guid": r2["guid"],
                    "level": r2["level"], "map": r2["map"],
                    "pos": [round(r2["position_x"], 1), round(r2["position_y"], 1), round(r2["position_z"], 1)],
                    "seconds": round(time.monotonic() - t0, 1)}

    def delete(self, actor: str, name: str, label: str) -> dict:
        label = self._label(label)
        p = self._path(name, label)
        if not p.is_file():
            raise SaveError(f"no save {label!r} for {name}")
        p.unlink()
        p.with_suffix(".json").unlink(missing_ok=True)
        self.fs.store.audit(actor, "charsave_delete", {"name": name, "label": label})
        return {"deleted": True, "name": name, "label": label}
