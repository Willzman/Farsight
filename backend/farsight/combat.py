"""Phase 8: combat log capture for test characters (mod-farsight GET /v1/combat/*, DEV realm only).

The module aggregates the combat log of up to 20 characters per spell; this turns a capture into a
per-test summary: DPS/HPS, damage taken, crits and misses, top spells, deaths, and time to kill per
creature (first hit by a tracked character -> its `kill` event in the feed).
"""
from __future__ import annotations

import asyncio

import httpx

MISS = {1: "miss", 2: "resist", 3: "dodge", 4: "parry", 5: "block", 6: "evade", 7: "immune", 8: "immune",
        9: "deflect", 10: "absorb", 11: "reflect"}
ATTACK = {0: "Auto Attack (main hand)", 1: "Auto Attack (off hand)", 2: "Auto Shot"}


class CombatError(Exception):
    pass


class Combat:
    def __init__(self, cfg, store, names, lookups, feeds):
        self.cfg, self.store, self.names, self.lookups, self.feeds = cfg, store, names, lookups, feeds
        self.current: dict = {}   # realm -> {"names": {guid: name}, "ev0": id, "run": rid}

    def _dev(self, realm: str) -> None:
        if realm != self.cfg.devtools_realm:
            raise PermissionError(f"combat log capture runs on the DEV realm only ({self.cfg.devtools_realm})")

    async def _get(self, realm: str, path: str, params: dict | None = None) -> dict:
        rc = self.cfg.realms[realm]
        if not rc.feed_url or not rc.feed_token:
            raise CombatError("no mod-farsight feed configured")
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(rc.feed_url + path, params=params or {},
                                headers={"Authorization": f"Bearer {rc.feed_token}"})
        except httpx.HTTPError as e:
            raise CombatError(f"mod-farsight: {e}") from e
        if r.status_code == 404:
            raise CombatError("this worldserver's mod-farsight has no combat log capture (/v1/combat)")
        if r.status_code != 200:
            raise CombatError(f"mod-farsight {path}: {r.status_code} {r.text[:200]}")
        return r.json()

    async def start(self, realm: str, characters: list[str], run: int | None = None,
                    max_seconds: int | None = None) -> dict:
        self._dev(realm)
        if not characters or len(characters) > 20:
            raise CombatError("1 to 20 characters")
        db = self.cfg.realms[realm].characters_db
        ph = ",".join(["%s"] * len(characters))
        rows = await asyncio.to_thread(self.names.query, db,
                                       f"SELECT guid, name FROM characters WHERE name IN ({ph}) AND deleteDate IS NULL",
                                       tuple(c.capitalize() for c in characters))
        if len(rows) != len({c.lower() for c in characters}):
            found = {r["name"].lower() for r in rows}
            raise CombatError(f"no such character: {', '.join(c for c in characters if c.lower() not in found)}")
        names = {int(r["guid"]): r["name"] for r in rows}
        res = await self._get(realm, "/v1/combat/start", {
            "guids": ",".join(str(g) for g in names),
            "max_seconds": int(max_seconds or self.cfg.combat_max_seconds)})
        self.current[realm] = {"names": names, "ev0": self.store.last_event_id(), "run": run}
        return {"capturing": list(names.values()), "max_seconds": res.get("max_seconds"), "started": res.get("started")}

    async def peek(self, realm: str) -> dict:
        self._dev(realm)
        return self.summarize(realm, await self._get(realm, "/v1/combat"))

    async def stop(self, realm: str) -> dict:
        self._dev(realm)
        raw = await self._get(realm, "/v1/combat/stop")
        out = self.summarize(realm, raw)
        self.current.pop(realm, None)
        return out

    # ------------------------------------------------------------------ summary
    def _spell_name(self, row: dict) -> str:
        if not row["spell"]:
            return ATTACK.get(row.get("attack", 0), "Auto Attack")
        try:
            return self.lookups.spell(row["spell"]).get("name") or f"spell {row['spell']}"
        except Exception:  # noqa: BLE001
            return f"spell {row['spell']}"

    def summarize(self, realm: str, raw: dict) -> dict:
        cur = self.current.get(realm, {})
        names = dict(cur.get("names", {}))
        started, stopped = raw.get("started") or 0, raw.get("stopped") or 0
        end = stopped or (max([a["last"] for a in raw.get("actors", [])] or [started]))
        span_s = max(0.001, (end - started) / 1000) if started else None
        actors: dict[int, dict] = {}
        for g in raw.get("tracked", []):
            actors[g] = {"guid": g, "name": names.get(g, str(g)), "damage_done": 0, "healing_done": 0, "overheal": 0,
                         "damage_taken": 0, "healing_taken": 0, "hits": 0, "crits": 0, "misses": 0,
                         "misses_taken": {}, "spells": {}, "pet_damage": 0}
        for a in raw.get("actors", []):
            if a["guid"] in actors:
                actors[a["guid"]]["active_s"] = round(max(0.0, (a["last"] - a["first"]) / 1000), 1)
        for r in raw.get("rows", []):
            A = actors.get(r["guid"])
            if not A:
                continue
            if r["dir"] == "done":
                key = (r["spell"], r.get("attack", 0), r["pet"])
                sp = A["spells"].setdefault(key, {"spell": r["spell"], "name": self._spell_name(r), "pet": r["pet"],
                                                  "kind": r["kind"], "count": 0, "hits": 0, "crits": 0, "misses": {},
                                                  "amount": 0, "over": 0, "absorb": 0, "max": 0, "periodic": 0})
                if r["kind"] == "miss":
                    m = MISS.get(r.get("miss", 1), str(r.get("miss")))
                    sp["misses"][m] = sp["misses"].get(m, 0) + r["count"]
                    sp["count"] += r["count"]
                    A["misses"] += r["count"]
                    continue
                if sp["kind"] == "miss":
                    sp["kind"] = r["kind"]
                for k in ("count", "hits", "crits", "amount", "over", "absorb", "periodic"):
                    sp[k] += r[k]
                sp["max"] = max(sp["max"], r["max"])
                A["hits"] += r["hits"]
                A["crits"] += r["crits"]
                if r["kind"] == "damage":
                    A["damage_done"] += r["amount"]
                    if r["pet"]:
                        A["pet_damage"] += r["amount"]
                elif r["kind"] == "heal":
                    A["healing_done"] += r["amount"] - r["over"]
                    A["overheal"] += r["over"]
            else:
                if r["kind"] == "damage":
                    A["damage_taken"] += r["amount"]
                elif r["kind"] == "heal":
                    A["healing_taken"] += r["amount"] - r["over"]
                else:
                    m = MISS.get(r.get("miss", 1), str(r.get("miss")))
                    A["misses_taken"][m] = A["misses_taken"].get(m, 0) + r["count"]
        # deaths and kills from the feed, during the capture
        evs = self.store.events(realm, since=cur.get("ev0", 0),
                                types=["kill", "death", "killed_by_creature", "pvp_kill"], limit=5000)
        evs = [e for e in evs if (not started or e.get("t", 0) >= started) and (not stopped or e.get("t", 0) <= stopped + 2000)]
        targets = {t["guid"]: t for t in raw.get("targets", [])}
        kills = []
        for t in targets.values():   # killing blows seen in the combat log (pets and totems too)
            if t.get("killed"):
                kills.append({"by": actors[t["killed_by"]]["name"] if t.get("killed_by") in actors else t.get("killed_by"),
                              "by_pet": t.get("by_pet", False), "entry": t["entry"], "creature": t["guid"],
                              "player": t.get("player", False),
                              "time_to_kill_s": round((t["killed"] - t["first"]) / 1000, 1), "damage": t["damage"]})
        seen = {k["creature"] for k in kills}
        for e in evs:
            g = e.get("guid")
            if g not in actors:
                continue
            if e["type"] == "death":
                actors[g].setdefault("deaths", 0)
                actors[g]["deaths"] += 1
            elif e["type"] == "kill" and e.get("creature") not in seen:
                t = targets.get(e.get("creature"))
                kills.append({"by": actors[g]["name"], "entry": e.get("entry"), "creature": e.get("creature"),
                              "time_to_kill_s": round((e["t"] - t["first"]) / 1000, 1) if t else None,
                              "damage": t["damage"] if t else None})
        out_actors = []
        for A in actors.values():
            act = A.get("active_s") or 0
            spells = sorted(A.pop("spells").values(), key=lambda s: -(s["amount"] - s["over"]))
            for s in spells:
                s["crit_pct"] = round(100.0 * s["crits"] / s["hits"], 1) if s["hits"] else None
                s["share_pct"] = (round(100.0 * s["amount"] / A["damage_done"], 1) if s["kind"] == "damage" and A["damage_done"]
                                  else round(100.0 * (s["amount"] - s["over"]) / A["healing_done"], 1)
                                  if s["kind"] == "heal" and A["healing_done"] else None)
            A["deaths"] = A.get("deaths", 0)
            A["dps"] = round(A["damage_done"] / act, 1) if act >= 1 else None
            A["hps"] = round(A["healing_done"] / act, 1) if act >= 1 else None
            A["dtps"] = round(A["damage_taken"] / span_s, 1) if span_s and span_s >= 1 else None
            A["crit_pct"] = round(100.0 * A["crits"] / A["hits"], 1) if A["hits"] else None
            A["spells"] = spells[:25]
            out_actors.append(A)
        return {"running": raw.get("running"), "started": started, "stopped": stopped or None,
                "seconds": round(span_s, 1) if span_s else None, "characters": out_actors, "kills": kills,
                "targets_hit": len(targets), "dropped_rows": raw.get("dropped", 0),
                "note": "dps/hps use each character's active time (first to last combat log line it caused)"}
