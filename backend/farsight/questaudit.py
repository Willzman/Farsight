"""Static quest audit (DEV world DB, client spell data, the fork's script source): quest objectives nothing in the
data can complete, found in seconds without running a test.

For each objective of a quest that is in the game (someone ends it, not a test quest), the possible sources:

- kill / talk (creature): a spawn (spawnMask not 0), another creature's KillCredit1/2 that has spawns, SmartAI
  kill credit (action 33) or summon (12), a spell that gives kill credit (effects 90, 134) or summons it (28),
  creature_summon_groups, vehicle accessories, or the number in the fork's C++ scripts;
- item: any loot table, a vendor, a quest that hands it out (source, reward, required source items), a spell that
  creates it (effects 24, 157), SmartAI add item (56), or the number in the scripts;
- gameobject: a spawn, a spell that summons it (50, 76, 104-107), SmartAI summon (50), or the number in the
  scripts.

Verdicts: `no_source` (nothing at all), `unkillable` (a kill objective whose only source is spawns that can't die:
training dummies, like the Training Bags of Attention 29624). Everything else is not reported: a source existing
doesn't prove it works, so this finds the clear gaps only.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from pathlib import Path

from .dbc import Dbc
from .questgen import TEST_QUEST

UNKILLABLE_SCRIPTS = {"npc_training_dummy"}
CREDIT_EFFECTS, SUMMON_EFFECTS = {90, 134}, {28}
CREATE_ITEM_EFFECTS = {24, 157}
SUMMON_GO_EFFECTS = {50, 76, 104, 105, 106, 107}
LOOT_TABLES = ("creature_loot_template", "gameobject_loot_template", "item_loot_template", "reference_loot_template",
               "pickpocketing_loot_template", "skinning_loot_template", "spell_loot_template", "fishing_loot_template",
               "mail_loot_template", "disenchant_loot_template", "milling_loot_template", "prospecting_loot_template")
OBJ_KIND = {0: "kill", 1: "item", 2: "gameobject", 3: "talk"}


class QuestAudit:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self._cache: dict | None = None
        self._cache_t = 0.0

    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        return self.fs.names.query(self.cfg.realms[self.cfg.devtools_realm].world_db, sql, args)

    def _col(self, sql: str) -> set[int]:
        return {int(v) for r in self._q(sql) for v in r.values() if v}

    def _sources(self) -> dict:
        """Every id something can provide, by kind (built once, kept 10 minutes)."""
        if self._cache and time.monotonic() - self._cache_t < 600:
            return self._cache
        c: dict = {}
        spawned = self._col("SELECT DISTINCT id FROM creature WHERE spawnMask <> 0")
        c["creature_spawn"] = spawned
        c["creature_killcredit"] = self._col(
            "SELECT DISTINCT t.KillCredit1 FROM creature_template t JOIN creature s ON s.id = t.entry "
            "WHERE s.spawnMask <> 0 AND t.KillCredit1 <> 0") | self._col(
            "SELECT DISTINCT t.KillCredit2 FROM creature_template t JOIN creature s ON s.id = t.entry "
            "WHERE s.spawnMask <> 0 AND t.KillCredit2 <> 0")
        c["creature_smart"] = self._col("SELECT DISTINCT action_param1 FROM smart_scripts WHERE action_type IN (12, 33)")
        c["creature_summon_group"] = self._col("SELECT DISTINCT entry FROM creature_summon_groups")
        c["creature_vehicle"] = self._col("SELECT DISTINCT accessory_entry FROM vehicle_template_accessory") | \
            self._col("SELECT DISTINCT accessory_entry FROM vehicle_accessory")
        c["item_loot"] = set()
        for t in LOOT_TABLES:
            try:
                c["item_loot"] |= self._col(f"SELECT DISTINCT item FROM {t} WHERE item > 0")
            except Exception:  # noqa: BLE001  (a table this world DB doesn't have)
                pass
        c["item_vendor"] = self._col("SELECT DISTINCT item FROM npc_vendor WHERE item > 0")
        try:
            c["item_vendor"] |= self._col("SELECT DISTINCT item FROM game_event_npc_vendor WHERE item > 0")
        except Exception:  # noqa: BLE001
            pass
        c["item_quest"] = self._col(
            "SELECT SourceItemId, RewardItemId1, RewardItemId2, RewardItemId3, RewardItemId4, RewardChoiceItemId1, "
            "RewardChoiceItemId2, RewardChoiceItemId3, RewardChoiceItemId4, RewardChoiceItemId5, "
            "RewardChoiceItemId6, RequiredSourceItemId1, RequiredSourceItemId2, RequiredSourceItemId3, "
            "RequiredSourceItemId4 FROM quest_template")
        c["item_smart"] = self._col("SELECT DISTINCT action_param1 FROM smart_scripts WHERE action_type = 56")
        c["go_spawn"] = self._col("SELECT DISTINCT id FROM gameobject WHERE spawnMask <> 0")
        c["go_smart"] = self._col("SELECT DISTINCT action_param1 FROM smart_scripts WHERE action_type = 50")
        credit, summon, create, gosum = set(), set(), set(), set()
        try:
            for r in Dbc(Path(self.cfg.dbc_dir).expanduser() / "SpellEffect.dbc").rows():
                # r[2] effect, r[11] item type (created item), r[13] misc value A
                if r[2] in CREDIT_EFFECTS and r[13]:
                    credit.add(r[13])
                elif r[2] in SUMMON_EFFECTS and r[13]:
                    summon.add(r[13])
                elif r[2] in CREATE_ITEM_EFFECTS and r[11]:
                    create.add(r[11])
                elif r[2] in SUMMON_GO_EFFECTS and r[13]:
                    gosum.add(r[13])
        except (OSError, ValueError):
            pass
        c["creature_spell_credit"], c["creature_spell_summon"] = credit, summon
        c["item_spell"], c["go_spell"] = create, gosum
        c["script_numbers"] = self._script_numbers()
        tpl = self._q("SELECT entry, ScriptName FROM creature_template WHERE ScriptName <> ''")
        unkillable = {int(r["entry"]) for r in tpl if r["ScriptName"] in UNKILLABLE_SCRIPTS}
        # kill credit from creatures that can die: their own spawns, or another spawned template's KillCredit
        killable = set()
        for r in self._q("SELECT DISTINCT t.entry, t.KillCredit1, t.KillCredit2 FROM creature_template t "
                         "JOIN creature s ON s.id = t.entry WHERE s.spawnMask <> 0"):
            if int(r["entry"]) in unkillable:
                continue
            killable |= {int(r["entry"]), int(r["KillCredit1"] or 0), int(r["KillCredit2"] or 0)}
        c["creature_killable"] = killable - {0}
        self._cache, self._cache_t = c, time.monotonic()
        return c

    def _script_numbers(self) -> set[int]:
        """Every 3-7 digit number in the fork's C++ scripts and modules (entries named in enums or code)."""
        out: set[int] = set()
        root = Path(self.cfg.runner_src_dir or "")
        for sub in ("src/server/scripts", "modules"):
            for p in (root / sub).rglob("*.[ch]*") if (root / sub).is_dir() else []:
                try:
                    out |= {int(n) for n in re.findall(r"(?<![\w.])(\d{3,7})(?![\w.])", p.read_text(errors="ignore"))}
                except OSError:
                    pass
        return out

    def _quests(self, zone: int | None, quest: int | None, limit: int) -> list[dict]:
        where, args = ["1=1"], []
        if quest:
            where.append("q.Id = %s")
            args.append(quest)
        if zone:
            where.append("q.ZoneOrSort = %s")
            args.append(zone)
        enders = self._col("SELECT DISTINCT quest FROM creature_questender") | \
            self._col("SELECT DISTINCT quest FROM gameobject_questender")
        rows = self._q("SELECT q.Id id, q.Title title, q.ZoneOrSort zone FROM quest_template q WHERE "
                       + " AND ".join(where) + " ORDER BY q.Id LIMIT %s", tuple(args) + (limit,))
        rows = [r for r in rows if int(r["id"]) in enders]     # nobody ends it: not in the 5.4.8 game
        return [r for r in rows if not TEST_QUEST.search(str(r["title"] or ""))]

    def audit(self, zone: int | None = None, quest: int | None = None, limit: int = 50000) -> dict:
        c = self._sources()
        quests = self._quests(zone, quest, limit)
        objs: dict = defaultdict(list)
        if quests:
            ids = [q["id"] for q in quests]
            for i in range(0, len(ids), 2000):
                chunk = ids[i:i + 2000]
                for o in self._q("SELECT questId, `index`, type, objectId, amount, description FROM quest_objective "
                                 f"WHERE questId IN ({','.join(['%s'] * len(chunk))}) ORDER BY questId, `index`",
                                 tuple(chunk)):
                    objs[int(o["questId"])].append(o)
        findings = []
        checked = 0
        for q in quests:
            for o in objs.get(int(q["id"]), []):
                kind = OBJ_KIND.get(int(o["type"]))
                oid = int(o["objectId"] or 0)
                if not kind or oid <= 0:
                    continue
                checked += 1
                src = self._which(c, kind, oid)
                verdict = None
                if not src:
                    verdict = "no_source"
                elif kind == "kill" and set(src) <= {"spawn", "kill_credit"} and oid not in c["creature_killable"]:
                    verdict = "unkillable"     # only spawns that can't die give it (training dummies)
                if verdict:
                    findings.append({"quest": int(q["id"]), "title": q["title"], "zone": q["zone"],
                                     "objective": int(o["index"]), "kind": kind, "object": oid,
                                     "amount": int(o["amount"] or 1), "description": o["description"],
                                     "verdict": verdict, "sources": src})
        counts: dict = defaultdict(int)
        for f in findings:
            counts[f["verdict"]] += 1
        return {"quests": len(quests), "objectives": checked, "counts": dict(counts), "findings": findings,
                "note": "no_source: nothing in the world DB, the client spell data or the fork's scripts can give it; "
                        "unkillable: only spawns that can't die (training dummies). A listed source isn't proof "
                        "that it works: run the quest test for that."}

    @staticmethod
    def _which(c: dict, kind: str, oid: int) -> list[str]:
        if kind in ("kill", "talk"):
            keys = (("spawn", "creature_spawn"), ("kill_credit", "creature_killcredit"), ("smartai", "creature_smart"),
                    ("summon_group", "creature_summon_group"), ("vehicle", "creature_vehicle"),
                    ("spell_credit", "creature_spell_credit"), ("spell_summon", "creature_spell_summon"),
                    ("script", "script_numbers"))
        elif kind == "item":
            keys = (("loot", "item_loot"), ("vendor", "item_vendor"), ("quest", "item_quest"),
                    ("spell", "item_spell"), ("smartai", "item_smart"), ("script", "script_numbers"))
        else:
            keys = (("spawn", "go_spawn"), ("spell", "go_spell"), ("smartai", "go_smart"),
                    ("script", "script_numbers"))
        return [name for name, k in keys if oid in c[k]]


# ---------------------------------------------------------------------------------------------- phase audit
AURA_PHASE, AURA_PHASE_GROUP = 261, 262
QS_INCOMPLETE, QS_COMPLETE = 8, 2      # quest_start_status bits (1 << QuestStatus)


class PhaseAudit:
    """Quest NPCs a player can't see because of phases:

    - `phase_unreachable`: every spawn of a quest's giver, ender or kill/talk target is in phases nothing can put
      a player in (no phase_area row, no spell_area or used spell whose aura gives it, no SmartAI phase action,
      not named in the fork's scripts);
    - `hidden_by_quest_phase`: while the quest is in the log a spell_area row of its zone gives the player a phase
      without 169 (Where Kings Walk 13188: phase 176 on all of Stormwind), and every spawn of its ender or a
      kill/talk target in that zone has no phase: a player with a phase doesn't see phaseless creatures.
    Phases a C++ script sets (Battle for the Skies 29786) are only seen as numbers in the scripts."""

    def __init__(self, qa: QuestAudit):
        self.qa = qa
        self.cfg = qa.cfg
        self._d: dict | None = None
        self._t = 0.0

    def _data(self) -> dict:
        if self._d and time.monotonic() - self._t < 600:
            return self._d
        qa, d = self.qa, Path(self.cfg.dbc_dir).expanduser()
        groups: dict = defaultdict(set)
        spells: dict = defaultdict(set)
        for r in Dbc(d / "PhaseXPhaseGroup.dbc").rows():
            groups[r[2]].add(r[1])
        for r in Dbc(d / "SpellEffect.dbc").rows():          # r[4] aura, r[14] misc B, r[27] spell
            if r[4] == AURA_PHASE and r[14]:
                spells[r[27]].add(r[14])
            elif r[4] == AURA_PHASE_GROUP and r[14]:
                spells[r[27]] |= groups.get(r[14], set())
        parent = {r[0]: (r[2] or r[0]) for r in Dbc(d / "AreaTable.dbc").rows()}
        rects: dict = defaultdict(list)                     # zone -> [(map, left, right, top, bottom)]
        for r in Dbc(d / "WorldMapArea.dbc").rows():
            if r[2]:
                rects[r[2]].append((r[1], Dbc.f(r[4]), Dbc.f(r[5]), Dbc.f(r[6]), Dbc.f(r[7])))
        c = qa._sources()
        used = qa._col("SELECT DISTINCT spell FROM spell_area")
        used |= qa._col("SELECT DISTINCT action_param1 FROM smart_scripts WHERE action_type IN (11, 75, 85, 86)")
        used |= qa._col("SELECT DISTINCT spell_id FROM npc_spellclick_spells")
        used |= qa._col("SELECT SourceSpellId, RewardSpell, RewardSpellCast FROM quest_template")
        used |= qa._col("SELECT DISTINCT spell_effect FROM spell_linked_spell WHERE spell_effect > 0")
        try:
            used |= qa._col("SELECT spellid_1, spellid_2, spellid_3, spellid_4, spellid_5 FROM item_template "
                            "WHERE spellid_1 OR spellid_2 OR spellid_3 OR spellid_4 OR spellid_5")
        except Exception:  # noqa: BLE001
            pass
        used |= c["script_numbers"]
        reach = {169} | qa._col("SELECT DISTINCT PhaseId FROM phase_area")
        for sp in used:
            reach |= spells.get(sp, set())
        reach |= qa._col("SELECT DISTINCT action_param1 FROM smart_scripts WHERE action_type = 44")
        # phases a C++ script sets (SetPhased(524, ...)): any Phase.dbc id named in the scripts
        allph = {r[0] for r in Dbc(d / "Phase.dbc").rows()}
        reach |= allph & c["script_numbers"]
        spawns: dict = defaultdict(list)
        for r in qa._q("SELECT id, map, position_x x, position_y y, phaseId, phaseGroup FROM creature "
                       "WHERE spawnMask <> 0"):
            ph = {int(r["phaseId"])} if int(r["phaseId"] or 0) else set(groups.get(int(r["phaseGroup"] or 0), set()))
            spawns[int(r["id"])].append((int(r["map"]), float(r["x"]), float(r["y"]), ph))
        rows = []
        for r in qa._q("SELECT spell, area, quest_start, quest_start_status FROM spell_area WHERE quest_start <> 0"):
            ph = spells.get(int(r["spell"]))
            # whole zones only: a subarea's row covers part of the zone, and spawn positions can't be told
            # apart by subarea here (WorldMapArea has zone rectangles), so those would be false alarms
            if ph and 169 not in ph and int(r["quest_start_status"] or 0) & (QS_INCOMPLETE | QS_COMPLETE) \
                    and parent.get(int(r["area"])) == int(r["area"]):
                rows.append({"spell": int(r["spell"]), "area": int(r["area"]), "quest": int(r["quest_start"]),
                             "zone": parent.get(int(r["area"]), int(r["area"])), "phases": ph})
        self._d = {"reach": reach, "spawns": spawns, "rects": rects, "rows": rows, "sources": c}
        self._t = time.monotonic()
        return self._d

    @staticmethod
    def _in_zone(sp: tuple, rects: list) -> bool:
        m, x, y, _ = sp
        # WorldMapArea: left/right are y (left > right), top/bottom are x (top > bottom)
        return any(m == rm and min(l, r) <= y <= max(l, r) and min(t, b) <= x <= max(t, b)
                   for rm, l, r, t, b in rects)

    def audit(self, zone: int | None = None, quest: int | None = None) -> dict:
        d = self._data()
        qa = self.qa
        quests = qa._quests(zone, quest, 50000)
        ids = {int(q["id"]) for q in quests}
        starters, enders, targets = defaultdict(set), defaultdict(set), defaultdict(set)
        for r in qa._q("SELECT id, quest FROM creature_queststarter"):
            if int(r["quest"]) in ids:
                starters[int(r["quest"])].add(int(r["id"]))
        for r in qa._q("SELECT id, quest FROM creature_questender"):
            if int(r["quest"]) in ids:
                enders[int(r["quest"])].add(int(r["id"]))
        for r in qa._q("SELECT questId, objectId FROM quest_objective WHERE type IN (0, 3) AND objectId > 0"):
            if int(r["questId"]) in ids:
                targets[int(r["questId"])].add(int(r["objectId"]))
        c = d["sources"]
        rows_by_quest = defaultdict(list)
        for r in d["rows"]:
            rows_by_quest[r["quest"]].append(r)
        findings, seen = [], set()
        for q in quests:
            qid = int(q["id"])
            base = {"quest": qid, "title": q["title"], "zone": q["zone"]}
            for role, ents in (("giver", starters[qid]), ("ender", enders[qid]), ("target", targets[qid])):
                for e in ents:
                    sps = d["spawns"].get(e, [])
                    if not sps or any(not sp[3] or sp[3] & d["reach"] for sp in sps):
                        continue
                    if role == "target" and any(e in c[k] for k in ("creature_smart", "creature_spell_summon",
                                                                     "creature_summon_group", "creature_vehicle")):
                        continue     # a summoned copy may be in a reachable phase
                    findings.append({**base, "verdict": "phase_unreachable", "role": role, "npc": e,
                                     "phases": sorted(set().union(*(sp[3] for sp in sps)))})
            for r in rows_by_quest.get(qid, []):
                rects = d["rects"].get(r["zone"], [])
                if not rects:
                    continue
                for role, ents in (("ender", enders[qid]), ("target", targets[qid])):
                    for e in ents:
                        inz = [sp for sp in d["spawns"].get(e, []) if self._in_zone(sp, rects)]
                        if inz and all(not sp[3] for sp in inz) and (qid, role, e) not in seen:
                            seen.add((qid, role, e))
                            findings.append({**base, "verdict": "hidden_by_quest_phase", "role": role, "npc": e,
                                             "spell": r["spell"], "area": r["area"],
                                             "phases": sorted(r["phases"])})
        counts: dict = defaultdict(int)
        for f in findings:
            counts[f["verdict"]] += 1
        return {"quests": len(quests), "counts": dict(counts), "findings": findings,
                "note": "phase_unreachable: every spawn is in phases nothing gives a player; hidden_by_quest_phase: "
                        "the quest's own spell_area phase (without 169) hides its phaseless ender or target in "
                        "that zone. Phases set by C++ scripts are only seen as numbers in the scripts."}
