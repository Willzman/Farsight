"""Quest test generator (DEV): builds a runner scenario for a quest from the world DB.

The scenario takes a test character through the quest as a player would, with GM help only where a
player's time would go (travel, waiting for spawns):
  - setup: the character (Fsquest for quests a human warrior can do, otherwise its own test character
    by race and class), levelled to the quest's level; earlier quests of the chain are given with
    .quest add/complete/reward and marked "assisted";
  - accept at a spawn of the quest giver (teleport next to it, talk, accept; auto-accept quests too);
  - objectives: kill objectives by teleporting to real spawns of the creature and killing them with .die
    (the character gets the kill credit, as with a normal kill), up to 12 kills; items with .additem;
    anything else (kill credit without spawns, game objects, spells, ...) with .quest complete. Every
    GM-made objective is listed under "assisted": the test then proves accept, turn-in and rewards, not
    that objective;
  - turn in at a spawn of the quest ender and check the quest is rewarded.
Phases: when the giver or ender is only in phases that the chain's own quests don't turn on (spell_area),
an earlier quest whose spell_area row turns one on is given too (assisted), as a player at this point of
the story would have done it; when no row can, that is listed under "assisted" (a lead for a data bug).
Quest givers that are game objects or items are accepted with .quest add (assisted).
Reads the world DB with the read-only MySQL user. Writes scenarios only to Farsight's data folder.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from pathlib import Path

from .dbc import Dbc
from .store import now_ms

log = logging.getLogger(__name__)

RACES = {1: "Human", 2: "Orc", 3: "Dwarf", 4: "Nightelf", 5: "Undead", 6: "Tauren", 7: "Gnome", 8: "Troll",
         9: "Goblin", 10: "Bloodelf", 11: "Draenei", 22: "Worgen", 24: "Pandaren", 25: "Pandaren", 26: "Pandaren"}
CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest", 6: "Deathknight", 7: "Shaman",
           8: "Mage", 9: "Warlock", 10: "Monk", 11: "Druid"}
ALLIANCE = [1, 3, 4, 7, 11, 22, 25]
HORDE = [2, 5, 6, 8, 9, 10, 26]
# starting zones only one race plays: Wandering Isle (pandaren), Kezan and the Lost Isles (goblin),
# Gilneas and Gilneas City (worgen)
ZONE_RACES = {5736: (24, 25, 26), 4737: (9,), 4720: (9,), 4714: (22,), 4755: (22,),
              # the other starting zones: a quest there that names no race is still only for the zone's races
              # (a human sent to Eversong finds Horde NPCs that won't talk to it)
              12: (1,), 9: (1,), 1: (3, 7), 14: (2, 8), 215: (6,), 85: (5,), 141: (4,), 3430: (10,),
              3524: (11,)}
# test and removed quests: never in the 5.4.8 game (Kobold Camp Cleanup [Programming Test] 14032)
TEST_QUEST = re.compile(r"\[(DEPRECATED|UNUSED|PH|NYI|[^]]*TEST)[^]]*\]|<(UNUSED|TEST)", re.I)
# a class every race can be (warrior; monk for pandaren is fine too)
MAX_KILLS = 12
OBJ = {0: "kill", 1: "item", 2: "gameobject", 3: "talk", 4: "currency", 5: "spell", 6: "reputation",
       7: "reputation", 8: "money", 9: "player_kills", 10: "dummy"}


# quest status bits as spell_area's quest_start_status / quest_end_status use them (1 << QuestStatus)
QS_BIT = {"none": 1, "complete": 2, "incomplete": 8, "rewarded": 64}
AURA_PHASE, AURA_PHASE_GROUP = 261, 262
DEFAULT_PHASE = 169


# quests whose objective is a ride the generic steps can't work out: the objective steps, as a player does them
HAND_OBJECTIVES: dict[int, list[dict]] = {
    # Save Krennan Aranas: Greymane's horse takes the character along on accept and its script gives the credit
    # (a GM kill of Krennan often gave none: SkyFire_548#690)
    14293: [{"do": "wait", "quest": {"id": 14293, "status": "complete"}, "timeout": 150}],
    # Into the Realm of Shadows: slay a Dark Rider, take its Deathcharger, ride it to Death's Breach, use
    # Horseman's Call and ride up to the Salanar it summons (SkyFire_548#818)
    12687: [{"do": "gm", "command": "go xyz 2140 -5801 102.5 609", "wait": 3},
            {"do": "gm", "command": "respawn", "wait": 2},
            {"do": "gm", "command": "die", "target_entry": 28768, "radius": 60, "wait": 3},
            {"do": "spellclick", "entry": 28782, "wait": 3},
            {"do": "vehicle", "action": "wait", "timeout": 15},
            {"do": "vehicle", "action": "drive", "x": 2280, "y": -5770, "z": 140},
            {"do": "vehicle", "action": "drive", "x": 2345, "y": -5705, "z": 154.1},
            {"do": "vehicle", "action": "cast", "slot": 1, "allow_fail": True},
            {"do": "vehicle", "action": "drive", "x": 2351.5, "y": -5698.5, "z": 154.0},
            {"do": "wait", "quest": {"id": 12687, "status": "complete"}, "timeout": 30}],
}


class GenError(Exception):
    pass


# apprentice rank of each profession by skill line (for quests with a RequiredSkillId)
PROFESSION_SPELLS = {171: 2259, 164: 2018, 185: 2550, 333: 7411, 202: 4036, 129: 3273, 356: 7620, 182: 2366,
                     773: 45357, 755: 25229, 165: 2108, 186: 2575, 393: 8613, 197: 3908, 794: 78670}


class QuestGen:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg

    @property
    def folder(self) -> Path:
        return Path(self.cfg.data_dir) / "scenarios"

    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        realm = self.cfg.devtools_realm
        return self.fs.names.query(self.cfg.realms[realm].world_db, sql, args)

    def _spawns(self, entry: int, near: tuple | None = None, limit: int = 20) -> list[dict]:
        rows = self._q("SELECT guid, map, position_x x, position_y y, position_z z FROM creature WHERE id = %s "
                       "AND spawnMask <> 0 LIMIT 500", (entry,))
        if near:
            rows.sort(key=lambda r: (r["map"] != near[0], (r["x"] - near[1]) ** 2 + (r["y"] - near[2]) ** 2))
        return rows[:limit]

    def _zone_maps(self, zone) -> set:
        """Map of a zone (AreaTable.dbc: id, map), empty for a quest sort (negative) or unknown zone."""
        if getattr(self, "_area_map", None) is None:
            self._area_map = {}
            try:
                for r in Dbc(Path(self.cfg.dbc_dir).expanduser() / "AreaTable.dbc").rows():
                    self._area_map[r[0]] = r[1]
            except (OSError, ValueError):
                pass
        z = int(zone or 0)
        return {self._area_map[z]} if z > 0 and z in self._area_map else set()

    def _credit_only(self, entry: int) -> bool:
        """A kill objective on a credit marker: a not selectable creature (UNIT_FLAG_NOT_SELECTABLE) or one
        named "... Credit"/"... Target"/"... Bunny", which a scripted event (vehicle, spell, gossip) credits."""
        r = self._q("SELECT name, unit_flags, faction_A FROM creature_template WHERE entry = %s", (entry,))
        if not r:
            return False
        name = str(r[0]["name"] or "")
        # friendly to every player (Shu 55212, faction 35): no player can kill it, a script gives the credit
        if self._friendly_to_all(int(r[0]["faction_A"] or 0)):
            return True
        if int(r[0]["unit_flags"] or 0) & 0x02000000 or re.search(r"\b(credit|target|bunny|trigger)\b", name, re.I):
            return True
        # its own SmartAI gives the credit (action 33 for its entry: a sparring partner that yields at 1 hp, a
        # guest pleased by a spell, a sailor carried to safety): a GM kill can't count
        return bool(self._q("SELECT 1 FROM smart_scripts WHERE entryorguid = %s AND source_type = 0 "
                            "AND action_type = 33 AND action_param1 = %s LIMIT 1", (entry, entry)))

    def _hp_credit(self, entry: int) -> int:
        """Its own SmartAI gives the kill credit at a health threshold (event 2, health 0-N %, action 33 for its
        entry): the % to bring it under, or 0."""
        r = self._q("SELECT event_param2 FROM smart_scripts WHERE entryorguid = %s AND source_type = 0 AND "
                    "event_type = 2 AND action_type = 33 AND action_param1 = %s LIMIT 1", (entry, entry))
        return int(r[0]["event_param2"] or 0) if r else 0

    def _friendly_to_all(self, ft: int) -> bool:
        if getattr(self, "_host", None) is None:
            from .hostility import Hostility
            self._host = Hostility(self.cfg.dbc_dir)
        try:
            return self._host.friendly_to_all(ft)
        except (OSError, ValueError):
            return False

    def _hated_factions(self, quest_id: int, ch: dict) -> list[int]:
        """Reputation factions of the quest's NPCs that start out hating the character."""
        self._friendly_to_all(35)          # loads self._host
        rows = self._q("SELECT DISTINCT faction_A ft FROM creature_template WHERE entry IN (SELECT id FROM "
                       "creature_queststarter WHERE quest = %s UNION SELECT id FROM creature_questender WHERE quest = %s)",
                       (quest_id, quest_id))
        try:
            return sorted({self._host.hated_reputation(int(r["ft"] or 0), int(ch["race"]), int(ch["class"]))
                           for r in rows} - {0})
        except (OSError, ValueError):
            return []

    def _spellclick_npc(self, entry: int) -> bool:
        """UNIT_NPC_FLAG_SPELLCLICK with an npc_spellclick_spells row: the player clicks it (to rescue, to ride)."""
        return bool(self._q("SELECT 1 FROM creature_template t JOIN npc_spellclick_spells s ON s.npc_entry = t.entry "
                            "WHERE t.entry = %s AND t.npcflag & 0x01000000 LIMIT 1", (entry,)))

    def _ride_only(self, entry: int) -> bool:
        """Every click spell is the plain vehicle ride (46598), and the click itself gives no credit."""
        rows = self._q("SELECT spell_id FROM npc_spellclick_spells WHERE npc_entry = %s", (entry,))
        return bool(rows) and all(int(r["spell_id"]) == 46598 for r in rows) and not self._q(
            "SELECT 1 FROM smart_scripts WHERE source_type = 0 AND entryorguid = %s AND event_type IN (27, 73) "
            "AND action_type IN (33, 36) LIMIT 1", (entry,)) and not self._q(
            "SELECT 1 FROM creature_template WHERE entry = %s AND ScriptName <> ''", (entry,))

    def _spellclick_credit(self, quest_id: int) -> dict | None:
        """The spawn whose SmartAI gives the quest credit (action 15/26) when a player spell clicks it (event 73,
        directly or through linked rows): Ultrasafe Personnel Launcher 25839, Sanitron 500 27635."""
        rows = self._q("SELECT entryorguid, source_type, id, event_type FROM smart_scripts WHERE action_type IN "
                       "(15, 26) AND action_param1 = %s AND source_type = 0", (quest_id,))
        for r in rows:
            eid, ev, rid = int(r["entryorguid"]), int(r["event_type"]), int(r["id"])
            for _ in range(10):          # SMART_EVENT_LINK (61): back to the row that links to this one
                if ev != 61:
                    break
                up = self._q("SELECT id, event_type FROM smart_scripts WHERE entryorguid = %s AND source_type = 0 "
                             "AND link = %s LIMIT 1", (eid, rid))
                if not up:
                    break
                ev, rid = int(up[0]["event_type"]), int(up[0]["id"])
            if ev != 73:
                continue
            sp = self._q("SELECT guid, id, map, position_x x, position_y y, position_z z FROM creature WHERE "
                         + ("guid = %s" if eid < 0 else "id = %s") + " LIMIT 1", (abs(eid),))
            if sp:
                return {**sp[0], "guid": sp[0]["guid"] if eid < 0 else None}
        return None

    def _use_item(self, q: dict) -> dict | None:
        """The quest's own item when using it is the objective (a totem to cleanse a well, a primer to read)."""
        item = int(q.get("SourceItemId") or 0)
        if not item:
            return None
        r = self._q("SELECT name, spellid_1 FROM item_template WHERE entry = %s AND spellid_1 > 0", (item,))
        return {"item": item, "name": r[0]["name"], "spell": int(r[0]["spellid_1"])} if r else None

    def _script_kind(self, script_name: str) -> str | None:
        """What a C++ creature script is built on: "escort" (npc_escortAI: walks a path once a quest is taken) or
        "follower" (FollowerAI: follows the player), from the fork's source in [runner] src_dir; None if neither."""
        if not script_name:
            return None
        cache = getattr(self, "_script_kinds", None)
        if cache is None:
            cache = self._script_kinds = {}
        if script_name in cache:
            return cache[script_name]
        kind = None
        root = Path(self.cfg.runner_src_dir or "") / "src" / "server" / "scripts"
        pat = re.compile(r"class\s+" + re.escape(script_name) + r"\s*:\s*public\s+CreatureScript(.*?)(?=\nclass\s+\w+\s*:\s*public\s+\w+Script|\Z)", re.S)
        try:
            for f in root.rglob("*.cpp"):
                t = f.read_text(errors="ignore")
                if f'"{script_name}"' not in t:
                    continue
                m = pat.search(t)
                body = m.group(1) if m else ""
                kind = ("escort" if re.search(r"npc_escortAI|EscortAI", body) else
                        "follower" if "FollowerAI" in body else None)
                break
        except OSError:
            pass
        cache[script_name] = kind
        return kind

    def _starter_kind(self, starter: int) -> str | None:
        r = self._q("SELECT ScriptName FROM creature_template WHERE entry = %s", (starter,))
        return self._script_kind(str(r[0]["ScriptName"] or "")) if r else None

    def _scripted_event(self, quest_id: int, starter: int) -> bool:
        """The starter runs the event: a C++ script that names the quest, or SmartAI on accepting it."""
        if self._q("SELECT 1 FROM smart_scripts WHERE source_type = 0 AND entryorguid = %s AND event_type = 19 AND "
                   "event_param1 IN (0, %s) LIMIT 1", (starter, quest_id)):
            return True
        r = self._q("SELECT ScriptName FROM creature_template WHERE entry = %s", (starter,))
        return bool(r) and bool(r[0]["ScriptName"])

    def _ender_spawn(self, quest_id: int, near: tuple | None) -> dict | None:
        best = None
        for e in self._q("SELECT id FROM creature_questender WHERE quest = %s", (quest_id,)):
            sp = self._spawns(int(e["id"]), near, limit=1)
            if sp and (best is None or (near and (sp[0]["map"] != near[0],
                                                  (sp[0]["x"] - near[1]) ** 2 + (sp[0]["y"] - near[2]) ** 2)
                                        < (best["map"] != near[0], (best["x"] - near[1]) ** 2 + (best["y"] - near[2]) ** 2))):
                best = sp[0]
        return best

    def _escort(self, quest_id: int, starter: int | None) -> bool:
        """An escort quest: the starter walks a path once it is taken (SmartAI: on accept, start waypoints; or a
        C++ script on npc_escortAI)."""
        if not starter:
            return False
        if self._q("SELECT 1 FROM smart_scripts WHERE source_type = 0 AND entryorguid = %s AND event_type = 19 AND "
                   "event_param1 IN (0, %s) AND action_type = 53 LIMIT 1", (starter, quest_id)):
            return True
        r = self._q("SELECT ScriptName FROM creature_template WHERE entry = %s", (starter,))
        return bool(r) and self._script_kind(str(r[0]["ScriptName"] or "")) == "escort"

    def _spell_focus(self, spell: int) -> int:
        """The spell focus object type a spell needs (Spell.dbc r[12] -> SpellCastingRequirements r[6]), or 0."""
        if getattr(self, "_focus", None) is None:
            self._focus = {}
            try:
                d = Path(self.cfg.dbc_dir).expanduser()
                req = {r[0]: r[6] for r in Dbc(d / "SpellCastingRequirements.dbc").rows() if r[6]}
                self._focus = {r[0]: req[r[12]] for r in Dbc(d / "Spell.dbc").rows() if r[12] in req}
            except (OSError, ValueError, IndexError):
                pass
        return self._focus.get(spell, 0)

    def _item_target(self, quest_id: int, spell: int, near: tuple | None) -> dict | None:
        """Where (and on what) to use a quest item: a creature the spell's conditions name (source 13/17, an
        object entry condition), the nearest object of the spell focus it needs (a well, a brazier), or the
        quest's objective point of interest (no z: .go xyz finds the ground). None: where the quest was taken."""
        for c in self._q("SELECT ConditionValue1 t, ConditionValue2 e FROM conditions WHERE SourceTypeOrReferenceId "
                         "IN (13, 17) AND SourceEntry = %s AND ConditionTypeOrReference = 31 AND NegativeCondition = 0",
                         (spell,)):
            if int(c["t"]) == 3 and int(c["e"]):
                sp = self._spawns(int(c["e"]), near, limit=1)
                if sp:
                    # "not alive" (condition 36, negated): the item is used on the corpse (Voodoo Charm 2561)
                    dead = bool(self._q("SELECT 1 FROM conditions WHERE SourceTypeOrReferenceId IN (13, 17) AND "
                                        "SourceEntry = %s AND ConditionTypeOrReference = 36 AND NegativeCondition = 1 "
                                        "LIMIT 1", (spell,)))
                    return {"creature": int(c["e"]), "spawn": sp[0], "dead": dead}
        focus = self._spell_focus(spell)
        if focus:
            rows = self._q("SELECT g.guid, g.id, g.map, g.position_x x, g.position_y y, g.position_z z FROM gameobject g "
                           "JOIN gameobject_template t ON t.entry = g.id WHERE t.type = 8 AND t.data0 = %s LIMIT 500",
                           (focus,))
            if near:
                rows.sort(key=lambda r: (r["map"] != near[0], (r["x"] - near[1]) ** 2 + (r["y"] - near[2]) ** 2))
            if rows:
                return {"focus": focus, "spawn": rows[0]}
        pts = self._q("SELECT p.mapid map, AVG(pp.x) x, AVG(pp.y) y FROM quest_poi p JOIN quest_poi_points pp "
                      "ON pp.questId = p.questId AND pp.id = p.id WHERE p.questId = %s AND p.objIndex <> -1 "
                      "GROUP BY p.id, p.mapid ORDER BY p.id LIMIT 1", (quest_id,))
        if pts:
            return {"poi": {"map": int(pts[0]["map"]), "x": float(pts[0]["x"]), "y": float(pts[0]["y"])}}
        return None

    @staticmethod
    def _go(sp: dict) -> str:
        return f"go xyz {sp['x']:.1f} {sp['y']:.1f} {sp['z'] + 0.5:.1f} {sp['map']}"

    def _fits(self, r: dict, ch: dict) -> bool:
        return ((not int(r["RequiredClasses"] or 0) or int(r["RequiredClasses"]) & (1 << (ch["class"] - 1)))
                and (not int(r["RequiredRaces"] or 0) or int(r["RequiredRaces"]) & (1 << (ch["race"] - 1))))

    # ------------------------------------------------------------------ phases
    def _phase_data(self) -> tuple[dict, dict]:
        """{spell: phases its aura gives} and {phase group: phases}, from the server's DBC files (cached)."""
        if getattr(self, "_phases", None) is None:
            d = Path(self.cfg.dbc_dir).expanduser()
            groups: dict[int, set] = defaultdict(set)
            spells: dict[int, set] = defaultdict(set)
            try:
                for r in Dbc(d / "PhaseXPhaseGroup.dbc").rows():
                    groups[r[2]].add(r[1])
                for r in Dbc(d / "SpellEffect.dbc").rows():   # r[4] aura, r[14] misc B, r[27] spell
                    if r[4] == AURA_PHASE and r[14]:
                        spells[r[27]].add(r[14])
                    elif r[4] == AURA_PHASE_GROUP and r[14]:
                        spells[r[27]] |= groups.get(r[14], set())
            except (OSError, ValueError):
                pass
            self._phases = (dict(spells), dict(groups))
        return self._phases

    def _spawn_phases(self, guid: int) -> set[int]:
        """The phases a creature spawn is in; empty = the default phase (seen without phase auras)."""
        r = self._q("SELECT phaseId, phaseGroup FROM creature WHERE guid = %s", (guid,))
        if not r:
            return set()
        if int(r[0]["phaseId"] or 0):
            return {int(r[0]["phaseId"])}
        return set(self._phase_data()[1].get(int(r[0]["phaseGroup"] or 0), set()))

    def _phase_rows(self, map_id: int) -> list[dict]:
        """spell_area rows on map_id's areas whose aura gives a phase, with those phases."""
        spells, _ = self._phase_data()
        areas = {a for a, x in getattr(self.fs, "game").areas.items() if x.get("map") == map_id} \
            if getattr(self.fs, "game", None) else set()
        if not areas or not spells:
            return []
        rows = self._q("SELECT spell, area, quest_start, quest_end, racemask, gender, quest_start_status, "
                       "quest_end_status FROM spell_area WHERE area IN (" + ",".join(str(a) for a in areas) + ")")
        out = []
        for r in rows:
            ph = spells.get(int(r["spell"]))
            if ph:
                out.append({**{k: int(v or 0) for k, v in r.items()}, "phases": ph})
        # phase_area rows too: their conditions (source 26) on quests, one row per else group
        conds: dict[tuple, list] = defaultdict(list)
        for c in self._q("SELECT SourceGroup p, SourceEntry a, ElseGroup g, ConditionTypeOrReference t, ConditionValue1 v, "
                         "ConditionValue2 v2, NegativeCondition n FROM conditions WHERE SourceTypeOrReferenceId = 26"):
            conds[(int(c["a"]), int(c["p"]), int(c["g"]))].append(c)
        for (area, phase, _), cs in conds.items():
            if area not in areas:
                continue
            row = {"spell": 0, "area": area, "quest_start": 0, "quest_end": 0, "racemask": 0, "gender": 2,
                   "quest_start_status": 0, "quest_end_status": 0, "phases": {phase}}
            for c in cs:
                # 8 = rewarded, 43 = daily done today, 47 = status mask
                mask = {8: QS_BIT["rewarded"], 43: QS_BIT["rewarded"], 47: int(c["v2"] or 0)}.get(int(c["t"]))
                if mask is None:
                    break
                if int(c["n"]):
                    row.update(quest_end=int(c["v"]), quest_end_status=~mask & 0x7F)
                else:
                    row.update(quest_start=int(c["v"]), quest_start_status=mask)
            else:
                out.append(row)
        return out

    @staticmethod
    def _row_on(r: dict, states: dict, ch: dict) -> bool:
        if r["racemask"] and not r["racemask"] & (1 << (ch["race"] - 1)):
            return False
        if r["quest_start"] and not QS_BIT[states.get(r["quest_start"], "none")] & r["quest_start_status"]:
            return False
        if r["quest_end"] and not QS_BIT[states.get(r["quest_end"], "none")] & r["quest_end_status"]:
            return False
        return True

    def _phase_prereqs(self, quest_id: int, ch: dict, order: list, seen: set, assisted: list) -> None:
        """A quest's giver or ender may be in a phase that only an earlier quest of another chain turns on
        (spell_area): add that quest, so the character sees the NPC as a player at this point of the story would."""
        targets = []
        for table, status in (("creature_queststarter", "none"), ("creature_questender", "complete")):
            for e in [int(r["id"]) for r in self._q(f"SELECT id FROM {table} WHERE quest = %s", (quest_id,))]:
                sp = self._spawns(e, limit=1)
                if sp:
                    targets.append((e, sp[0], status))
                    break
        # creatures to kill too (Lost Isles: Gaahl of 24945 is only in phase 182, which 24929 turns on)
        for r in self._q("SELECT objectId FROM quest_objective WHERE questId = %s AND type = 0", (quest_id,)):
            sp = self._spawns(int(r["objectId"]), limit=1)
            if sp:
                targets.append((int(r["objectId"]), sp[0], "incomplete"))
        for entry, sp, status in targets:
            # the NPC counts as seen if any of its spawns on that map is: a default-phase spawn (no phase,
            # or 169) is left alone, the others give the phases one of which the character needs
            need: set[int] = set()
            for x in self._spawns(entry, (sp["map"], sp["x"], sp["y"]), limit=50):
                if int(x["map"]) != int(sp["map"]):
                    continue
                ph = self._spawn_phases(int(x["guid"]))
                if not ph or DEFAULT_PHASE in ph:
                    need = set()
                    break
                need |= ph
            if not need:
                continue
            rows = self._phase_rows(int(sp["map"]))
            if not rows:
                continue

            def states() -> dict:
                st = {pid: ("rewarded" if rw else "incomplete") for pid, rw in order}
                st[quest_id] = status
                return st
            if any(r["phases"] & need and self._row_on(r, states(), ch) for r in rows):
                continue
            for r in sorted(rows, key=lambda r: -r["quest_start"]):
                if not (r["phases"] & need) or not r["quest_start"] or r["quest_start"] == quest_id:
                    continue
                if r["quest_start_status"] & QS_BIT["rewarded"]:
                    add = (r["quest_start"], True)
                elif r["quest_start_status"] & (QS_BIT["incomplete"] | QS_BIT["complete"]):
                    add = (r["quest_start"], False)
                else:
                    continue
                trial = {**states(), add[0]: "rewarded" if add[1] else "incomplete"}
                if not self._row_on(r, trial, ch):
                    continue
                if add[0] not in seen:
                    seen.add(add[0])
                    self._prereqs(add[0], ch, order, seen, 0)
                    order.append(add)
                assisted.append(f"earlier quest {add[0]} given by GM: it turns on phase "
                                f"{sorted(r['phases'] & need)} (spell {r['spell']}) that NPC {entry} is in")
                break
            else:
                assisted.append(f"NPC {entry} is in phase {sorted(need)}, and no spell_area row on its map "
                                "turns that on for this quest")

    def _prereqs(self, quest_id: int, ch: dict, order: list, seen: set, depth: int) -> None:
        """Append (quest, must_reward) for everything quest_id needs, deepest first."""
        if depth > 80 or len(order) > 120:    # long story chains (Gilneas: ~60 quests before Liberation Day)
            return
        r = self._q("SELECT PrevQuestId FROM quest_template WHERE Id = %s", (quest_id,))
        prev = int(r[0]["PrevQuestId"] or 0) if r else 0
        needs: list[tuple[int, bool]] = []

        def group(eg: int) -> list[int]:
            """A negative ExclusiveGroup: every quest in it (that this character can take) must be done."""
            return [int(x["Id"]) for x in self._q("SELECT Id, RequiredRaces, RequiredClasses FROM quest_template "
                                                  "WHERE ExclusiveGroup = %s", (eg,)) if self._fits(x, ch)]
        if prev:
            needs.append((abs(prev), prev > 0))
            if prev > 0:
                g = self._q("SELECT ExclusiveGroup FROM quest_template WHERE Id = %s", (prev,))
                if g and int(g[0]["ExclusiveGroup"] or 0) < 0:
                    needs += [(x, True) for x in group(int(g[0]["ExclusiveGroup"]))]
        pre = [x for x in self._q("SELECT Id, RequiredRaces, RequiredClasses, ExclusiveGroup FROM quest_template "
                                  "WHERE NextQuestId = %s AND Id <> %s", (quest_id, quest_id)) if self._fits(x, ch)]
        if pre:
            needs.append((int(pre[0]["Id"]), True))
            for x in pre:
                if int(x["ExclusiveGroup"] or 0) < 0:
                    needs += [(y, True) for y in group(int(x["ExclusiveGroup"]))]
        # the quest's availability conditions (conditions source 19/20): quest rewarded (8, or 43 today) or taken (9),
        # first else-group only
        for c in self._q("SELECT ConditionTypeOrReference t, ConditionValue1 v FROM conditions "
                         "WHERE SourceTypeOrReferenceId IN (19, 20) AND SourceEntry = %s AND ElseGroup = 0 "
                         "AND NegativeCondition = 0 AND ConditionTypeOrReference IN (8, 9, 43)", (quest_id,)):
            needs.append((int(c["v"]), int(c["t"]) != 9))
        for pid, reward in needs:
            if pid in seen:
                continue
            seen.add(pid)
            self._prereqs(pid, ch, order, seen, depth + 1)   # .quest add needs its prerequisites too
            order.append((pid, reward))

    def _add_quest(self, quest_id: int) -> list[dict]:
        """.quest add, or for a quest started from an item: the item, then accept from it."""
        it = self._q("SELECT entry FROM item_template WHERE startquest = %s LIMIT 1", (quest_id,))
        if it:    # .quest add refuses these: give the item and accept the quest from it, as a player does
            return [{"do": "gm", "command": f"additem {int(it[0]['entry'])}", "wait": 1},
                    {"do": "quest", "action": "accept", "quest": quest_id, "item": int(it[0]["entry"])}]
        return [{"do": "gm", "command": f"quest add {quest_id}"}]

    def _talk(self, sp: dict, entry: int) -> list[dict]:
        """Teleport next to an NPC (waiting until the map has loaded), stop combat, talk to it."""
        return [{"do": "gm", "command": self._go(sp), "wait": 3},
                {"do": "wait", "state": {"map": int(sp["map"])}, "timeout": 20},
                {"do": "gm", "command": "combatstop", "wait": 1},
                {"do": "gm", "command": "respawn", "wait": 1.5},     # the NPC may have been killed meanwhile
                {"do": "interact", "entry": entry, "approach": True}]

    def _character(self, q: dict) -> dict | str:
        races, classes = int(q["RequiredRaces"] or 0), int(q["RequiredClasses"] or 0)
        level = max(int(q["MinLevel"] or 1), 1)
        ok_race = [r for r in RACES if not races or races & (1 << (r - 1))]
        # one-race starting zones: their quests often list no race, but only that race is ever there
        # (a human sent in finds the NPCs in phases it never gets)
        only = ZONE_RACES.get(int(q.get("ZoneOrSort") or 0))
        if only and any(r in only for r in ok_race):
            ok_race = [r for r in ok_race if r in only]
        ok_class = [c for c in CLASSES if not classes or classes & (1 << (c - 1))]
        if not ok_race or not ok_class:
            raise GenError(f"no race/class can take quest {q['Id']} (races {races}, classes {classes})")
        # gender-only quests (a CONDITION_GENDER on taking it: 0 male, 1 female)
        g = self._q("SELECT ConditionValue1 AS v, NegativeCondition AS n FROM conditions "
                    "WHERE SourceTypeOrReferenceId = 19 AND SourceEntry = %s AND ConditionTypeOrReference = 20",
                    (q["Id"],))
        gender = (int(g[0]["v"]) ^ int(g[0]["n"] or 0)) & 1 if g else 0
        if 1 in ok_race and 1 in ok_class:
            return {"name": "Fsquest" + ("f" if gender else ""), "race": 1, "class": 1, "level": level,
                    **({"gender": 1} if gender else {})}
        # an existing quest test character that fits (accounts hold 11 characters each), lowest level first
        try:
            have = self.fs.names.query(self.cfg.realms[self.cfg.devtools_realm].characters_db,
                                       "SELECT name, race, class, level FROM characters WHERE name LIKE 'Fq%%' "
                                       "AND deleteDate IS NULL AND gender = %s ORDER BY level", (gender,))
        except Exception:  # noqa: BLE001
            have = []
        # a death knight only for death knight quests: its baseline is a level 55 in Acherus
        dk_quest = ok_class == [6] or int(q.get("ZoneOrSort") or 0) == -372
        have = [h for h in have if (int(h["class"]) == 6) == dk_quest]
        for h in have:
            # (its level doesn't matter: every run restores its low-level baseline save first)
            if int(h["race"]) in ok_race and int(h["class"]) in ok_class:
                lv = max(level, 55) if int(h["class"]) == 6 else level
                return {"name": h["name"], "race": int(h["race"]), "class": int(h["class"]), "level": lv,
                        **({"gender": 1} if gender else {})}
        race = next((r for r in ok_race if r in ALLIANCE), ok_race[0])
        cls = next((c for c in ok_class if c in (1, 2, 3, 8, 5)), ok_class[0])
        if race in (24, 25, 26) and cls not in (1, 3, 4, 5, 7, 8, 10):
            cls = 1
        name = ("Fq" + RACES[race][:5] + CLASSES[cls][:4]).capitalize()[:11 if gender else 12] + ("f" if gender else "")
        if cls == 6:
            level = max(level, 55)        # death knights start at 55
        return {"name": name, "race": race, "class": cls, "level": level, **({"gender": 1} if gender else {})}

    def generate(self, quest_id: int) -> dict:
        qs = self._q("SELECT Id, Title, Level, MinLevel, RequiredRaces, RequiredClasses, PrevQuestId, ZoneOrSort, "
                     "Flags, SpecialFlags, RewardChoiceItemId1, NextQuestId, NextQuestIdChain, SourceItemId, RequiredSkillId, RequiredSkillPoints, "
                     "RequiredMinRepFaction, RequiredMinRepValue, RequiredMaxRepFaction, RequiredMaxRepValue "
                     "FROM quest_template WHERE Id = %s", (quest_id,))
        if not qs:
            raise LookupError(f"no quest {quest_id}")
        q = qs[0]
        if TEST_QUEST.search(str(q["Title"] or "")):
            raise GenError(f"quest {quest_id} ({q['Title']}) is a test or removed quest, not in the 5.4.8 game")
        if self._q("SELECT 1 FROM creature_queststarter s JOIN creature_template t ON t.entry = s.id WHERE s.quest = %s "
                   "AND t.ScriptName = 'npc_assigment_map'", (quest_id,)):
            raise GenError(f"quest {quest_id}: picked on a choice board, which has its own window: not generated")
        assisted: list[str] = []
        # start clean: this quest and the quests that follow it (a later chain quest in the log or
        # rewarded blocks taking this one again); .save so the DB (read by the checks) agrees
        follow = self._q("SELECT Id FROM quest_template WHERE PrevQuestId = %s OR Id IN (%s, %s) LIMIT 20",
                         (quest_id, int(q.get("NextQuestId") or 0), int(q.get("NextQuestIdChain") or 0)))
        steps: list[dict] = [{"do": "gm", "command": f"quest remove {x}"}
                             for x in [quest_id] + [int(r["Id"]) for r in follow if int(r["Id"]) not in (0, quest_id)]]
        ch = self._character(q)
        # a test character left dead (or a ghost) by an earlier run can't talk to NPCs
        # god mode: creatures brought back by .respawn attack a low-level character between kills
        steps[:0] = [{"do": "gm", "command": "revive", "target": ch["name"]},
                     {"do": "gm", "command": "cheat god on"},
                     {"do": "gm", "command": "combatstop"}]
        if ch["class"] == 6:
            steps.insert(0, {"do": "gm", "command": "learn 50977"})   # Death Gate: lets a new DK leave Acherus
        skill = int(q.get("RequiredSkillId") or 0)
        if skill:
            # a profession quest (Beer Basted Boar Ribs 384 wants Cooking): learn its apprentice rank, then the
            # points it asks for (.setskill only works on a known skill)
            pts = max(int(q.get("RequiredSkillPoints") or 1), 1)
            if skill in PROFESSION_SPELLS:
                steps += [{"do": "gm", "command": f"learn {PROFESSION_SPELLS[skill]}"},
                          {"do": "gm", "command": f"setskill {skill} {pts} {max(75, pts)}"}]
                assisted.append(f"needs skill {skill} at {pts}: learned by GM")
        for fac in self._hated_factions(quest_id, ch):
            steps.append({"do": "gm", "command": f"modify reputation {fac} 3000"})
            assisted.append(f"reputation {fac} set to friendly by GM: its NPCs attack this character otherwise")
        # the quest's own reputation rules: at least the minimum, below the maximum (Avast Ye, Scallywag 1036 wants
        # Booty Bay hostile: also as objective rows, type 6 = at least, type 7 = below, which decide over the template)
        low, high = {}, {}
        if q.get("RequiredMinRepFaction"):
            low[int(q["RequiredMinRepFaction"])] = int(q["RequiredMinRepValue"] or 0)
        if q.get("RequiredMaxRepFaction"):
            high[int(q["RequiredMaxRepFaction"])] = int(q["RequiredMaxRepValue"] or 0) - 1
        for r in self._q("SELECT type, objectId, amount FROM quest_objective WHERE questId = %s AND type IN (6, 7)",
                         (quest_id,)):
            fac, value = int(r["objectId"]), int(r["amount"])
            if int(r["type"]) == 6:
                low[fac] = max(low.get(fac, value), value)
            else:
                high[fac] = min(high.get(fac, value - 1), value - 1)
        for fac, value in [*low.items(), *high.items()]:
            steps.append({"do": "gm", "command": f"modify reputation {fac} {value}"})
            assisted.append(f"reputation {fac} set to {value} by GM: the quest asks for it")
        steps.append({"do": "gm", "command": "save"})
        # earlier quests, found recursively and given in order (GM-made, "assisted"): PrevQuestId > 0 must be
        # rewarded, < 0 must be active; and a quest whose NextQuestId is this one must be rewarded (often one per
        # class or race: the version this character can take). .quest add refuses a quest whose own
        # prerequisites are missing, so each one's prerequisites come first.
        order: list[tuple[int, bool]] = []
        seen = {quest_id}
        self._prereqs(quest_id, ch, order, seen, 0)
        self._phase_prereqs(quest_id, ch, order, seen, assisted)
        for pid, reward in order:
            steps += self._add_quest(pid)
            if reward:
                steps += [{"do": "gm", "command": f"quest complete {pid}"}, {"do": "gm", "command": f"quest reward {pid}"}]
            assisted.append(f"earlier quest {pid} given by GM")
        # an earlier quest that had to be active for others, but leads to this one, must be done by now: the server
        # refuses a quest while the one before it in the chain is in the log (31039 before 31049)
        for pid, reward in order:
            if not reward and self._q("SELECT 1 FROM quest_template WHERE Id = %s AND NextQuestIdChain = %s",
                                      (pid, quest_id)):
                steps += [{"do": "gm", "command": f"quest complete {pid}"}, {"do": "gm", "command": f"quest reward {pid}"}]
        # the rewards of the earlier quests may have lowered these again
        if order:
            steps += [{"do": "gm", "command": f"modify reputation {fac} 3000"} for fac in self._hated_factions(quest_id, ch)]
            # rewards of the earlier quests may have lifted it past the maximum
            steps += [{"do": "gm", "command": f"modify reputation {fac} {value}"} for fac, value in high.items()]
        # items the quest is only offered with (30139: the egg picked before)
        for c in self._q("SELECT ConditionValue1 v, ConditionValue2 n FROM conditions WHERE SourceTypeOrReferenceId "
                         "IN (19, 20) AND SourceEntry = %s AND ElseGroup = 0 AND NegativeCondition = 0 "
                         "AND ConditionTypeOrReference = 2", (quest_id,)):
            steps.append({"do": "gm", "command": f"additem {int(c['v'])} {max(int(c['n'] or 1), 1)}"})
            assisted.append(f"item {int(c['v'])} given by GM: the quest is only offered with it")
        # a rotating daily: offered only on its day, so make it today's (.quest activate)
        if self._q("SELECT 1 FROM pool_quest WHERE entry = %s", (quest_id,)):
            steps.append({"do": "gm", "command": f"quest activate {quest_id}"})
            assisted.append("rotating quest: made today's by GM")
        # accept
        # a quest can list several givers; some rows are stray (a mob with dozens of spawns, an NPC on another
        # continent). Prefer the giver with the fewest spawns (the named NPC), on the zone's map if one is.
        starters = [r["id"] for r in self._q("SELECT id FROM creature_queststarter WHERE quest = %s", (quest_id,))]
        cands = [(e, self._spawns(e, limit=500)) for e in starters]
        cands = [(e, sps) for e, sps in cands if sps]
        # spawns that only exist during a game event (game_event_creature, positive entry) don't count: Vanira of
        # the Zalazane's Fall quests (25444...) stands in Sen'jin only during that Cataclysm pre-launch event
        if cands:
            ev = {int(r["guid"]): (int(r["eventEntry"]), str(r["description"] or "")) for r in self._q(
                "SELECT g.guid, g.eventEntry, e.description FROM game_event_creature g JOIN game_event e "
                "ON e.eventEntry = g.eventEntry WHERE g.eventEntry > 0 AND g.guid IN ("
                + ",".join(str(int(sp["guid"])) for _, sps in cands for sp in sps) + ")")}
            plain = [(e, [sp for sp in sps if int(sp["guid"]) not in ev]) for e, sps in cands]
            plain = [(e, sps) for e, sps in plain if sps]
            if not plain:
                names = sorted({f"{x[0]} {x[1]}" for x in ev.values()})
                raise GenError(f"quest {quest_id}: its giver is only spawned during game event "
                               f"{', '.join(names)}: an event quest (start the event to test it)")
            cands = plain
        maps = self._zone_maps(q["ZoneOrSort"])
        cands.sort(key=lambda c: (not any(sp["map"] in maps for sp in c[1]), len(c[1])))
        start_entry = cands[0][0] if cands else None
        start_sp = (next((sp for sp in cands[0][1] if sp["map"] in maps), cands[0][1][0]) if cands else None)
        if start_sp:
            acc = {"do": "quest", "action": "accept", "quest": quest_id, "allow_fail": True}   # auto-accept quests
            if self._q("SELECT 1 FROM creature_template WHERE entry = %s AND ScriptName <> '' LIMIT 1", (start_entry,)):
                # a scripted giver may offer the quest itself after a scene (a private copy): keep trying
                acc.update(entry=start_entry, offer_wait=90)
            steps += self._talk(start_sp, start_entry) + [
                      acc,
                      {"do": "sleep", "seconds": 1.5}]
        else:
            steps += self._add_quest(quest_id)
            assisted.append("quest giver is not a spawned creature (game object, item or event): added by GM")
        steps.append({"do": "check", "quest": {"id": quest_id, "status": ["incomplete", "complete"]}})
        # objectives
        near = (start_sp["map"], start_sp["x"], start_sp["y"]) if start_sp else None
        need_complete = False
        credit_markers = False
        objectives = self._q("SELECT `index`, type, objectId, amount, description FROM quest_objective "
                             "WHERE questId = %s ORDER BY `index`", (quest_id,))
        if quest_id in HAND_OBJECTIVES:
            steps += [dict(x) for x in HAND_OBJECTIVES[quest_id]]
            objectives = []
        for o in objectives:
            kind, obj, n = OBJ.get(int(o["type"]), str(o["type"])), int(o["objectId"]), int(o["amount"] or 1)
            if kind == "kill":
                sps = self._spawns(obj, near, limit=n)
                if sps and n <= MAX_KILLS and self._spellclick_npc(obj):
                    # a creature the player clicks for the credit (Injured Razor Hill Grunt 39270: rescued, not
                    # killed): click each one as a player would
                    if self._ride_only(obj):
                        # clicking only mounts it; the credit comes at the end of the ride (Escaped Yak 59319)
                        assisted.append(f"objective {o['index']} ({n} x creature {obj}): ridden to its goal: "
                                        "completed by GM")
                        need_complete = True
                        continue
                    for i in range(n):
                        sp = sps[i % len(sps)]
                        steps += [{"do": "gm", "command": self._go(sp), "wait": 2},
                                  {"do": "gm", "command": "respawn", "wait": 1.5},
                                  {"do": "spellclick", "spawn": int(sp["guid"]), "wait": 3}]
                    continue
                hp = self._hp_credit(obj) if sps and n <= MAX_KILLS else 0
                if hp:
                    # the credit comes when it drops under hp % fighting the character (a duel): hurt it, no kill
                    for i in range(n):
                        sp = sps[i % len(sps)]
                        steps += [{"do": "gm", "command": self._go(sp), "wait": 2},
                                  {"do": "gm", "command": "respawn", "wait": 1.5},
                                  {"do": "hurt", "entry": obj, "pct": max(1, hp - 2), "wait": 3,
                                   # its only objective: hurt can tell when the credit came, and try again
                                   **({"quest": quest_id} if len(objectives) == 1 and n == 1 else {})}]
                    continue
                if sps and self._credit_only(obj):
                    assisted.append(f"objective {o['index']} (kill {n} x creature {obj}): a credit marker "
                                    "or scripted credit (not a kill): completed by GM")
                    need_complete = True
                    credit_markers = True
                    continue
                if sps and n <= MAX_KILLS:
                    for i in range(n):
                        sp = sps[i % len(sps)]
                        # respawn first: an earlier run (or another player) may have left it dead
                        steps += [{"do": "gm", "command": self._go(sp), "wait": 2},
                                  {"do": "gm", "command": "respawn", "wait": 1.5},
                                  {"do": "gm", "command": "die", "target_entry": obj, "radius": 40, "wait": 1}]
                    continue
                assisted.append(f"objective {o['index']} (kill {n} x creature {obj}): "
                                + ("no spawns" if not sps else f"{n} kills is over {MAX_KILLS}") + ", completed by GM")
                need_complete = True
            elif kind == "item":
                steps.append({"do": "gm", "command": f"additem {obj} {n}"})
                assisted.append(f"objective {o['index']} (item {obj} x{n}): added by GM, its drop/source not tested")
            else:
                assisted.append(f"objective {o['index']} ({kind} {obj} x{n}"
                                + (f", {o['description']}" if o["description"] else "") + "): completed by GM")
                need_complete = True
        if int(q.get("SpecialFlags") or 0) & 2 and not need_complete:
            # QUEST_SPECIAL_FLAGS_EXPLORATION_OR_EVENT: an area trigger (exploration), or a script completing it
            # (a timed event: survive the waves, ride the vehicle to the end, ...)
            if self._q("SELECT 1 FROM areatrigger_involvedrelation WHERE quest = %s LIMIT 1", (quest_id,)):
                assisted.append("exploration objective (area trigger): completed by GM")
                need_complete = True
            elif not objectives:
                click = self._spellclick_credit(quest_id)
                item = self._use_item(q)
                if click:
                    steps += [{"do": "gm", "command": self._go(click), "wait": 2},
                              {"do": "gm", "command": "respawn", "wait": 1.5},
                              {"do": "spellclick", **({"spawn": click["guid"]} if click.get("guid")
                                                       else {"entry": click["id"]}), "wait": 3},
                              {"do": "wait", "quest": {"id": quest_id, "status": "complete"}, "timeout": 60}]
                elif item:
                    tgt = self._item_target(quest_id, item["spell"], near)
                    use = {"do": "use_item", "item": item["item"], "wait": 3, "allow_fail": True}
                    if tgt and "spawn" in tgt:
                        steps.append({"do": "gm", "command": self._go(tgt["spawn"]), "wait": 2})
                        if "creature" in tgt:
                            steps.append({"do": "gm", "command": "respawn", "wait": 1.5})
                            if tgt.get("dead"):
                                steps.append({"do": "gm", "command": "die", "target_entry": tgt["creature"],
                                              "radius": 40, "wait": 1.5})
                            use["entry"] = tgt["creature"]
                    elif tgt and near and tgt["poi"]["map"] == near[0]:
                        # no z and no map (".go xyz X Y Z MAP" takes the third word as z): the ground at x, y on
                        # the map the character is on (the giver's)
                        p = tgt["poi"]
                        steps.append({"do": "gm", "command": f"go xyz {p['x']:.0f} {p['y']:.0f}", "wait": 3})
                    steps += [use, {"do": "wait", "quest": {"id": quest_id, "status": "complete"}, "timeout": 60}]
                elif self._escort(quest_id, start_entry):
                    # walk along with it and fight off the ambushes (the follow step), until the quest completes
                    steps.append({"do": "follow", "entry": int(start_entry), "quest": quest_id, "timeout": 900})
                elif start_entry and self._starter_kind(start_entry) == "follower":
                    # the NPC follows the character: walk to the quest's ender with it (lead), fighting off attackers
                    end = self._ender_spawn(quest_id, near)
                    if end:
                        steps.append({"do": "follow", "entry": int(start_entry), "quest": quest_id, "timeout": 900,
                                      "lead": {"x": round(end["x"], 1), "y": round(end["y"], 1),
                                               "z": round(end["z"], 1)}})
                    else:
                        steps.append({"do": "wait", "quest": {"id": quest_id, "status": "complete"}, "timeout": 240})
                elif start_entry and self._scripted_event(quest_id, start_entry):
                    # a scripted event at the starter (waves to fight off, a ritual to guard): stay by it and kill
                    # what attacks it until the script completes the quest
                    steps.append({"do": "follow", "entry": int(start_entry), "quest": quest_id, "timeout": 240})
                else:
                    # nothing found that drives the event (a chance-on-hit quest weapon, a script elsewhere): give
                    # it a short chance to complete by itself, then complete it by GM and say so
                    steps.append({"do": "wait", "quest": {"id": quest_id, "status": "complete"}, "timeout": 20,
                                  "allow_fail": True})
                    assisted.append("event objective: no NPC, item or click found that starts it, completed by GM")
                    need_complete = True
        if need_complete and credit_markers and start_entry and self._scripted_event(quest_id, start_entry) \
                and not any(st.get("do") == "follow" or (st.get("do") == "wait" and "quest" in st) for st in steps):
            # the giver's script runs the event that gives these credits (a ride, a scene, a talk: the hot air
            # balloon of 29791 carries the character to the ender): let it run first, GM-complete only after
            steps.append({"do": "wait", "quest": {"id": quest_id, "status": "complete"}, "timeout": 240,
                          "allow_fail": True})
            assisted.append("the giver's script was given 240 s to give the credits first")
        if need_complete:
            steps.append({"do": "gm", "command": f"quest complete {quest_id}"})
        steps += [{"do": "sleep", "seconds": 1.5}, {"do": "check", "quest": {"id": quest_id, "status": "complete"}}]
        # turn in
        enders = [r["id"] for r in self._q("SELECT id FROM creature_questender WHERE quest = %s", (quest_id,))]
        # the ender nearest the giver (a stray ender row can name an NPC on another continent)
        end_entry, end_sp, best = None, None, None
        for e in enders:
            sp = self._spawns(e, near, limit=1)
            if sp:
                d = ((sp[0]["map"] != near[0], (sp[0]["x"] - near[1]) ** 2 + (sp[0]["y"] - near[2]) ** 2)
                     if near else (False, 0))
                if best is None or d < best:
                    end_entry, end_sp, best = e, sp[0], d
        if not end_sp:
            raise GenError(f"quest {quest_id} has no spawned creature to hand it in to (enders: {enders or 'none'})")
        hand_in = {"do": "quest", "action": "complete", "quest": quest_id,
                   "reward": int(q["RewardChoiceItemId1"] or 0)}   # a quest with choices needs one picked
        if self._q("SELECT 1 FROM creature_template WHERE entry = %s AND ScriptName <> '' LIMIT 1", (end_entry,)):
            hand_in.update(entry=end_entry, offer_wait=90)   # a private copy may take the hand-in (14239)
        steps += self._talk(end_sp, end_entry) + [
                  hand_in,
                  {"do": "sleep", "seconds": 2},
                  {"do": "check", "quest": {"id": quest_id, "status": "rewarded"}},
                  {"do": "gm", "command": "cheat god off"}]
        steps += [{"do": "gm", "command": f"modify reputation {fac} 0"} for fac, value in high.items() if value < 0]
        title = re.sub(r"\s+", " ", str(q["Title"] or "")).strip()
        return {
            "name": f"qgen-{quest_id}",
            "description": f"Generated quest test: {title} ({quest_id}): accept at {start_entry or 'GM'}, objectives, "
                           f"hand in at {end_entry}." + (f" Assisted: {len(assisted)}." if assisted else ""),
            "tags": ["quest", "generated", f"zone-{q['ZoneOrSort']}"],
            "covers": [{"kind": "quest", "id": quest_id}]
                      + ([{"kind": "npc", "id": start_entry}] if start_entry else [])
                      + ([{"kind": "npc", "id": end_entry}] if end_entry != start_entry else []),
            "nightly": False,
            "generated": {"quest": quest_id, "title": title, "zone": q["ZoneOrSort"], "assisted": assisted},
            # every run starts from the character's baseline save (empty bags and quest log; made the first
            # time): bags filled by earlier runs' rewards made item-giving quests fail
            "character": {**ch, "restore": "qbase", "baseline": True},
            "steps": steps,
        }

    def zone_quests(self, zone: int, limit: int = 1000) -> list[dict]:
        return self._q("SELECT Id id, Title title, MinLevel min_level FROM quest_template WHERE ZoneOrSort = %s "
                       "ORDER BY MinLevel, Id LIMIT %s", (zone, limit))

    def save(self, sc: dict) -> str:
        self.folder.mkdir(parents=True, exist_ok=True)
        p = self.folder / f"{sc['name']}.json"
        try:   # keep what was added to the old one by hand: the fork PRs it tests (tick_testing.py)
            prs = json.loads(p.read_text(encoding="utf-8")).get("prs")
        except (OSError, ValueError):
            prs = None
        if prs and "prs" not in sc:
            sc = {**sc, "prs": prs}
        p.write_text(json.dumps(sc, indent=1), encoding="utf-8")
        return str(p)

    def generate_one(self, row: dict) -> tuple[str, dict | int]:
        """One quest of a zone: ("generated", {...}), ("skipped", {...}) or ("not_in_game", id)."""
        title = str(row["title"] or "")
        if TEST_QUEST.search(title) or not self._q(
                "SELECT 1 FROM creature_questender WHERE quest = %s UNION SELECT 1 FROM gameobject_questender "
                "WHERE quest = %s LIMIT 1", (row["id"], row["id"])):
            return "not_in_game", row["id"]     # not in the 5.4.8 game (no one ends it): not a gap
        try:
            sc = self.generate(int(row["id"]))
            self.save(sc)
            return "generated", {"quest": row["id"], "scenario": sc["name"],
                                 "assisted": len(sc["generated"]["assisted"])}
        except (GenError, LookupError) as e:
            return "skipped", {"quest": row["id"], "title": row["title"], "error": str(e)}

    def generate_zone(self, zone: int, limit: int = 1000) -> dict:
        out: dict = {"zone": zone, "generated": [], "skipped": [], "not_in_game": []}
        for row in self.zone_quests(zone, limit):
            kind, item = self.generate_one(row)
            out[kind].append(item)
        out["note"] = "not_in_game: deprecated, or no creature or object ends it (removed before 5.4.8)"
        return out

    # ------------------------------------------------------------------ background zone jobs
    # A job regenerates several zones in the background and keeps its progress in the store after every quest,
    # so a backend restart (a deploy) carries on where it stopped instead of losing the work.
    JOB_KEY = "questgen_job"

    def job(self) -> dict | None:
        j = self.fs.store.get_meta(self.JOB_KEY)
        if j:
            j = dict(j)
            j["counts"] = {str(z): {k: len(v) for k, v in r.items() if isinstance(v, list)}
                           for z, r in j.get("results", {}).items()}
            j.pop("results", None)
            j.pop("done_quests", None)
        return j

    def job_results(self) -> dict | None:
        return self.fs.store.get_meta(self.JOB_KEY)

    async def start_job(self, zones: list[int], limit: int = 1000, actor: str = "") -> dict:
        cur = self.fs.store.get_meta(self.JOB_KEY)
        if cur and cur.get("status") == "running" and self._task_alive():
            raise RuntimeError(f"a regeneration is already running (zones {cur['zones']})")
        j = {"zones": zones, "limit": limit, "actor": actor, "status": "running", "t_start": now_ms(), "t_end": None,
             "zone": None, "done_zones": [], "done_quests": [], "results": {}, "notes": []}
        self.fs.store.set_meta(self.JOB_KEY, j)
        asyncio.create_task(self._run_job(), name="questgen-job")
        return self.job()

    @staticmethod
    def _task_alive() -> bool:
        return any(t.get_name() == "questgen-job" and not t.done() for t in asyncio.all_tasks())

    async def resume_job(self) -> None:
        """At startup: carry on a regeneration a backend restart stopped."""
        await asyncio.sleep(10)
        j = self.fs.store.get_meta(self.JOB_KEY)
        if j and j.get("status") == "running" and not self._task_alive():
            j["notes"].append(f"resumed after a Farsight restart ({len(j['done_zones'])} zones and "
                              f"{len(j['done_quests'])} quests of zone {j.get('zone')} already done)")
            self.fs.store.set_meta(self.JOB_KEY, j)
            asyncio.create_task(self._run_job(), name="questgen-job")

    async def _run_job(self) -> None:
        store = self.fs.store
        j = store.get_meta(self.JOB_KEY)
        try:
            for zone in j["zones"]:
                if zone in j["done_zones"]:
                    continue
                if j.get("zone") != zone:
                    j["zone"], j["done_quests"] = zone, []
                    j["results"][str(zone)] = {"generated": [], "skipped": [], "not_in_game": []}
                    store.set_meta(self.JOB_KEY, j)
                res = j["results"].setdefault(str(zone), {"generated": [], "skipped": [], "not_in_game": []})
                for row in await asyncio.to_thread(self.zone_quests, zone, j["limit"]):
                    if row["id"] in j["done_quests"]:
                        continue
                    kind, item = await asyncio.to_thread(self.generate_one, row)
                    res[kind].append(item)
                    j["done_quests"].append(row["id"])
                    store.set_meta(self.JOB_KEY, j)
                j["done_zones"].append(zone)
                j["zone"], j["done_quests"] = None, []
                store.set_meta(self.JOB_KEY, j)
            j["status"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("questgen job")
            j["status"] = "error"
            j["notes"].append(f"stopped: {type(e).__name__}: {e}")
        j["t_end"] = now_ms()
        store.set_meta(self.JOB_KEY, j)
