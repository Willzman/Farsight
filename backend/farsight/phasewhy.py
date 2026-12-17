"""Why can't a character see an NPC? (`farsight why visible ENTRY --char NAME`; 2026-12-17)

Follows the core (SkyFire `WorldObject::IsPhased`, `UpdateAreaPhase`, `SpellArea::IsFitToRequirements`):

- An object's phases: a creature spawn's `phaseId`, or every phase of its `phaseGroup` (client
  PhaseXPhaseGroup.dbc), or none. A player's phases: `phase_area` rows of its area and the parents of that
  area whose conditions (source type 26) hold, plus the phases of its phase auras (aura 261: misc B is a
  phase; aura 326: misc B is a phase group). Scripts and GM commands can add more at run time.
- Two objects see each other when both have no phase, when one has none and the other has 169 (the default
  phase), or when their phase lists share an id. GMs see everything.
- `spell_area` casts phase auras in an area or zone while the quest_start status bit is in its mask and the
  quest_end status bit is in its mask (none 1, complete 2, incomplete 8, failed 32, rewarded 64), with the
  aura_spell, race and gender rules.

With `live`, the character's real phases and area come from `.gps` run as the character (Farsight's own
characters only); otherwise the saved character (zone, position, saved auras) is used and the area is unknown.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

from .dbc import Dbc

DEFAULT_PHASE = 169
AURA_PHASE, AURA_PHASE_GROUP = 261, 326
STATUS_BITS = {"none": 1, "complete": 2, "incomplete": 8, "failed": 32, "rewarded": 64}


class PhaseData:
    """Client data the explainer needs: phase groups and the phase auras of every spell."""

    def __init__(self, dbc_dir: str):
        self.dir = Path(dbc_dir)
        self._lock = threading.Lock()
        self.groups: dict[int, set[int]] | None = None
        self.auras: dict[int, list[tuple[str, int]]] = {}
        self.areas: dict[int, dict] = {}

    def ensure(self) -> "PhaseData":
        with self._lock:
            if self.groups is None:
                groups: dict[int, set[int]] = {}
                for r in Dbc(self.dir / "PhaseXPhaseGroup.dbc").rows():
                    groups.setdefault(r[2], set()).add(r[1])
                auras: dict[int, list[tuple[str, int]]] = {}
                for r in Dbc(self.dir / "SpellEffect.dbc").rows():
                    if r[4] == AURA_PHASE:
                        auras.setdefault(r[27], []).append(("phase", r[14]))
                    elif r[4] == AURA_PHASE_GROUP:
                        auras.setdefault(r[27], []).append(("group", r[14]))
                areas = {}
                at = Dbc(self.dir / "AreaTable.dbc")
                for r in at.rows():
                    areas[r[0]] = {"parent": r[2], "name": at.string(r[13])}
                self.auras, self.areas, self.groups = auras, areas, groups
        return self

    def group(self, gid: int) -> set[int]:
        return set(self.groups.get(gid, set()))

    def aura_phases(self, spell: int) -> set[int]:
        out: set[int] = set()
        for kind, v in self.auras.get(spell, []):
            out |= {v} if kind == "phase" else self.group(v)
        return out

    def chain(self, area: int) -> list[int]:
        """The area and its parents, zone last (as UpdateAreaPhase walks them)."""
        out = []
        while area and len(out) < 8:
            out.append(area)
            area = self.areas.get(area, {}).get("parent", 0)
        return out


def sees(a: set[int], b: set[int]) -> tuple[bool, str]:
    """WorldObject::IsPhased for two phase lists (not GMs, not bots)."""
    if not a and not b:
        return True, "neither has a phase"
    if not a and DEFAULT_PHASE in b:
        return True, f"the character has no phase and the NPC has {DEFAULT_PHASE}"
    if not b and DEFAULT_PHASE in a:
        return True, f"the NPC has no phase and the character has {DEFAULT_PHASE}"
    common = sorted(a & b)
    if common:
        return True, f"shared phase {', '.join(map(str, common))}"
    if not b:
        return False, f"the NPC has no phase, so only characters with phase {DEFAULT_PHASE} or none see it"
    if not a:
        return False, f"the character has no phase, so it only sees NPCs with phase {DEFAULT_PHASE} or none"
    return False, "no phase in common"


GPS_AREA = re.compile(r"Map:\s*(\d+).*?Zone:\s*(\d+).*?Area:\s*(\d+)", re.S)
GPS_POS = re.compile(r"X:\s*(-?[\d.]+)\s*Y:\s*(-?[\d.]+)\s*Z:\s*(-?[\d.]+)")
GPS_PHASES = re.compile(r"active phase swaps:\s*([\d ]*)")


def parse_gps(lines: list[str]) -> dict:
    text = "\n".join(lines)
    out: dict = {"phases": set()}
    m = GPS_AREA.search(text)
    if m:
        out["map"], out["zone"], out["area"] = (int(x) for x in m.groups())
    m = GPS_POS.search(text)
    if m:
        out["x"], out["y"], out["z"] = (float(x) for x in m.groups())
    m = GPS_PHASES.search(text)
    if m:
        out["phases"] = {int(x) for x in m.group(1).split()}
    return out


class PhaseWhy:
    def __init__(self, cfg, why, lookups):
        self.cfg, self.why, self.lk = cfg, why, lookups
        self.data = PhaseData(cfg.dbc_dir)

    def _spell_name(self, sid: int) -> str:
        try:
            return self.lk.ensure().spell(sid)["name"]
        except Exception:  # noqa: BLE001
            return "?"

    def _qbit(self, c: dict, quest: int) -> tuple[int, str]:
        st = self.why.qstatus(c, quest)
        return STATUS_BITS.get(st, 0), st

    def visible(self, realm: str, char: str, entry: int | None = None, guid: int | None = None,
                live: dict | None = None) -> dict:
        """Explain which spawns of a creature the character can see, and where each phase comes from."""
        pd = self.data.ensure()
        w = self.why
        r = w._realm(realm)
        c = w.char_state(realm, char)
        if not c:
            return {"error": f"no character {char!r} on {realm}"}
        pos = w.q(r.characters_db, "SELECT position_x x, position_y y, position_z z FROM characters WHERE guid = %s",
                  (c["guid"],))[0]
        auras = {x["spell"] for x in w.q(r.characters_db, "SELECT spell FROM character_aura WHERE guid = %s", (c["guid"],))}
        c["auras"] = auras
        where = {"map": c["map"], "zone": c["zone"], "area": None, **pos, "source": "saved character"}
        if live and live.get("zone"):
            where = {**{k: live[k] for k in ("map", "zone", "area") if k in live},
                     **{k: live[k] for k in ("x", "y", "z") if k in live}, "source": "live (.gps)"}
        area = where.get("area") or where["zone"]
        chain = pd.chain(area)
        if where["zone"] not in chain:
            chain.append(where["zone"])

        # --- the character's phases, by source
        sources: list[dict] = []
        granted: set[int] = set()
        for a in reversed(chain):   # zone first, then sub-areas (a failing sub-area row takes the phase away)
            for row in w.q(r.world_db, "SELECT PhaseId, Comment FROM phase_area WHERE AreaId = %s", (a,)):
                pid = row["PhaseId"]
                conds = [w._cond_view(cd) for cd in w.q(
                    r.world_db, "SELECT * FROM conditions WHERE SourceTypeOrReferenceId = 26 AND SourceGroup = %s "
                    "AND SourceEntry IN (0, %s)", (pid, a))]
                ev = w._eval_conditions(c, conds, realm) if conds else {"ok": True, "detail": "no conditions"}
                if ev["ok"] is not False:
                    granted.add(pid)
                else:
                    granted.discard(pid)
                sources.append({"phase": pid, "from": f"phase_area {a} ({pd.areas.get(a, {}).get('name', '?')})",
                                "comment": row["Comment"], "applies": ev["ok"], "conditions": ev["detail"]})
        aura_rows = []
        for sid in sorted(auras):
            ph = pd.aura_phases(sid)
            if ph:
                granted |= ph
                aura_rows.append({"spell": sid, "name": self._spell_name(sid), "phases": sorted(ph)})
                sources.append({"phase": sorted(ph), "from": f"aura {sid} {self._spell_name(sid)} (saved)", "applies": True})
        # spell_area rules for the area chain that cast phase auras: does each one fit now?
        rules = []
        for row in w.q(r.world_db, "SELECT * FROM spell_area WHERE area IN (%s)" % ",".join(["%s"] * len(chain)),
                       tuple(chain)):
            ph = pd.aura_phases(row["spell"])
            if not ph:
                continue
            why_not = []
            if row["gender"] != 2 and row["gender"] != c["gender"]:
                why_not.append(f"gender {row['gender']}")
            if row["racemask"] and not row["racemask"] & (1 << (c["race"] - 1)):
                why_not.append(f"race mask {row['racemask']}")
            if row["quest_start"]:
                bit, st = self._qbit(c, row["quest_start"])
                if not bit & row["quest_start_status"]:
                    why_not.append(f"quest_start {row['quest_start']} is {st}, mask {row['quest_start_status']}")
            if row["quest_end"]:
                bit, st = self._qbit(c, row["quest_end"])
                if not bit & row["quest_end_status"]:
                    why_not.append(f"quest_end {row['quest_end']} is {st}, mask {row['quest_end_status']}")
            if row["aura_spell"] > 0 and row["aura_spell"] not in auras:
                why_not.append(f"needs aura {row['aura_spell']}")
            if row["aura_spell"] < 0 and -row["aura_spell"] in auras:
                why_not.append(f"must not have aura {-row['aura_spell']}")
            fits = not why_not
            rules.append({"spell": row["spell"], "name": self._spell_name(row["spell"]), "area": row["area"],
                          "phases": sorted(ph), "quest_start": [row["quest_start"], row["quest_start_status"]],
                          "quest_end": [row["quest_end"], row["quest_end_status"]], "aura_spell": row["aura_spell"],
                          "autocast": row["autocast"], "fits": fits, "why_not": why_not})
            if fits and row["autocast"]:
                granted |= ph
                sources.append({"phase": sorted(ph), "from": f"spell_area {row['spell']} {self._spell_name(row['spell'])} "
                                f"(area {row['area']})", "applies": True})
        expected = granted
        actual = live.get("phases") if live and "phases" in live else None
        mine = actual if actual is not None else expected

        # --- the NPC's spawns
        if guid:
            spawns = w.q(r.world_db, "SELECT guid, id, map, phaseId, phaseGroup, position_x x, position_y y, position_z z "
                         "FROM creature WHERE guid = %s", (guid,))
            if not spawns:
                return {"error": f"no creature spawn {guid}"}
            entry = spawns[0]["id"]
        else:
            spawns = w.q(r.world_db, "SELECT guid, id, map, phaseId, phaseGroup, position_x x, position_y y, position_z z "
                         "FROM creature WHERE id = %s", (entry,))
        tpl = w.q(r.world_db, "SELECT name FROM creature_template WHERE entry = %s", (entry,))
        if not tpl:
            return {"error": f"no creature_template {entry}"}
        ev_spawns = {x["guid"]: x["eventEntry"] for x in w.q(
            r.world_db, "SELECT guid, eventEntry FROM game_event_creature WHERE guid IN (SELECT guid FROM creature WHERE id = %s)",
            (entry,))}

        def dist(s):
            if s["map"] != where["map"]:
                return None
            return round(((s["x"] - where["x"]) ** 2 + (s["y"] - where["y"]) ** 2 + (s["z"] - where["z"]) ** 2) ** 0.5, 1)

        out_spawns = []
        for s in spawns:
            ph = {s["phaseId"]} if s["phaseId"] else (pd.group(s["phaseGroup"]) if s["phaseGroup"] else set())
            ok, reason = sees(mine, ph)
            row = {"guid": s["guid"], "map": s["map"], "distance": dist(s), "phase_id": s["phaseId"] or None,
                   "phase_group": s["phaseGroup"] or None, "phases": sorted(ph), "visible": ok, "reason": reason}
            if s["guid"] in ev_spawns:
                e = ev_spawns[s["guid"]]
                row["game_event"] = e
                if e > 0:
                    row["note"] = f"only spawned while game event {e} runs"
                elif e < 0:
                    row["note"] = f"removed while game event {-e} runs"
            if not ok and ph:
                give = [x for x in rules if set(x["phases"]) & ph]
                if give:
                    row["phase_from"] = [f"spell_area {x['spell']} (area {x['area']}): "
                                         + ("fits now" if x["fits"] else "; ".join(x["why_not"])) for x in give]
            out_spawns.append(row)
        out_spawns.sort(key=lambda x: (x["distance"] is None, x["distance"] or 0))
        res = {
            "character": c["name"], "entry": entry, "name": tpl[0]["name"], "where": where,
            "character_phases": {"actual": sorted(actual) if actual is not None else None, "expected": sorted(expected),
                                 "used": sorted(mine)},
            "sources": sources, "phase_auras": aura_rows, "spell_area": rules, "spawns": out_spawns[:20],
            "spawn_count": len(out_spawns),
            "notes": ["scripts (SetPhased) and GM commands can change phases at run time; a creature's live phases "
                      "can differ from its spawn row"],
        }
        if actual is not None and actual != expected:
            res["notes"].append(f"live phases differ from what the data gives: extra {sorted(actual - expected)}, "
                                f"missing {sorted(expected - actual)} (script/GM phases, auras not saved yet, or a core bug)")
        if live is None:
            res["notes"].append("not live: area unknown (zone rows only), auras as last saved; pass live for .gps")
        vis = [s for s in out_spawns if s["visible"] and s["map"] == where["map"]]
        res["verdict"] = (f"{len(vis)} spawn(s) on this map share a phase with the character" if vis else
                          "no spawn on this map is visible to the character")
        return res
