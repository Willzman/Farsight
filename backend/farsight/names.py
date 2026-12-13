"""Read-only lookups in the game databases with the SELECT-only user (farsight_ro).

Every query runs in a worker thread (asyncio.to_thread) on a short-lived connection, so a slow or
missing MySQL never blocks the feed. Results are cached.
"""
from __future__ import annotations

import asyncio
import logging
import threading

import pymysql

from .config import Config

log = logging.getLogger("farsight.names")

RACES = {1: "Human", 2: "Orc", 3: "Dwarf", 4: "Night Elf", 5: "Undead", 6: "Tauren", 7: "Gnome", 8: "Troll",
         9: "Goblin", 10: "Blood Elf", 11: "Draenei", 22: "Worgen", 24: "Pandaren", 25: "Pandaren", 26: "Pandaren"}
CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest", 6: "Death Knight", 7: "Shaman",
           8: "Mage", 9: "Warlock", 10: "Monk", 11: "Druid"}
QUEST_STATUS = {0: "none", 1: "complete", 3: "incomplete", 5: "failed", 6: "rewarded"}
ENCOUNTER_STATE = {0: "not_started", 1: "in_progress", 2: "fail", 3: "done", 4: "special", 5: "to_be_decided"}
POWER_TYPES = {0: "mana", 1: "rage", 2: "focus", 3: "energy", 6: "runic_power", 7: "soul_shards",
               8: "eclipse", 9: "holy_power", 12: "chi", 13: "shadow_orbs", 14: "burning_embers", 15: "demonic_fury"}

_TABLES = {
    "creature": ("creature_template", "entry", "name"),
    "quest": ("quest_template", "Id", "Title"),
    "item": ("item_template", "entry", "name"),
}


class Names:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._cache: dict[tuple, str | None] = {}
        self._lock = threading.Lock()
        self.ok = bool(cfg.mysql_password)
        self.last_error: str | None = None if self.ok else "no MySQL password file"

    def _connect(self, db: str):
        return pymysql.connect(user=self.cfg.mysql_user, password=self.cfg.mysql_password,
                               unix_socket=self.cfg.mysql_socket, database=db, charset="utf8mb4",
                               connect_timeout=3, read_timeout=10, autocommit=True)

    def query(self, db: str, sql: str, args=()) -> list[dict]:
        """Blocking; call from a thread. Only SELECTs: the user has no other rights anyway."""
        if not sql.lstrip().upper().startswith("SELECT"):
            raise ValueError("read-only")
        conn = self._connect(db)
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(sql, args)
                return list(cur.fetchall())
        finally:
            conn.close()

    def _lookup_many(self, world_db: str, kind: str, ids: set[int]) -> None:
        table, key, col = _TABLES[kind]
        try:
            rows = self.query(world_db, f"SELECT {key} AS k, {col} AS v FROM {table} WHERE {key} IN %s",
                              (tuple(ids),))
            self.ok, self.last_error = True, None
        except Exception as e:  # noqa: BLE001
            self.ok, self.last_error = False, str(e)[:200]
            log.warning("name lookup failed: %s", e)
            return
        found = {int(r["k"]): r["v"] for r in rows}
        with self._lock:
            for i in ids:
                self._cache[(world_db, kind, i)] = found.get(i)

    async def resolve(self, world_db: str, wanted: dict[str, set[int]]) -> dict[str, dict[int, str | None]]:
        """wanted = {"creature": {ids}, "quest": {...}, "item": {...}} -> same shape with names."""
        missing = {}
        for kind, ids in wanted.items():
            m = {i for i in ids if i and (world_db, kind, i) not in self._cache}
            if m:
                missing[kind] = m
        if missing and self.cfg.mysql_password:
            def work():
                for kind, ids in missing.items():
                    self._lookup_many(world_db, kind, ids)
            await asyncio.to_thread(work)
        return {kind: {i: self._cache.get((world_db, kind, i)) for i in ids} for kind, ids in wanted.items()}

    async def enrich_event(self, world_db: str, ev: dict) -> dict:
        wanted: dict[str, set[int]] = {}
        if ev.get("entry") and ev.get("type") in ("kill", "killed_by_creature"):
            wanted.setdefault("creature", set()).add(int(ev["entry"]))
        if ev.get("quest"):
            wanted.setdefault("quest", set()).add(int(ev["quest"]))
        if ev.get("item"):
            wanted.setdefault("item", set()).add(int(ev["item"]))
        if not wanted:
            return ev
        got = await self.resolve(world_db, wanted)
        if "creature" in got:
            ev["creature_name"] = got["creature"].get(int(ev["entry"]))
        if "quest" in got:
            ev["quest_title"] = got["quest"].get(int(ev["quest"]))
        if "item" in got:
            ev["item_name"] = got["item"].get(int(ev["item"]))
        if ev.get("type") == "quest_status" and "status" in ev:
            ev["status_name"] = QUEST_STATUS.get(ev["status"], str(ev["status"]))
        if ev.get("type") == "encounter":
            ev["state_name"] = ENCOUNTER_STATE.get(ev.get("state"), str(ev.get("state")))
        return ev

    async def offline_character(self, characters_db: str, name: str) -> dict | None:
        sql = ("SELECT guid, account, name, race, class, gender, level, map, zone, "
               "position_x AS x, position_y AS y, position_z AS z, online, logout_time "
               "FROM characters WHERE name=%s")
        try:
            rows = await asyncio.to_thread(self.query, characters_db, sql, (name,))
        except Exception as e:  # noqa: BLE001
            self.ok, self.last_error = False, str(e)[:200]
            return None
        return rows[0] if rows else None
