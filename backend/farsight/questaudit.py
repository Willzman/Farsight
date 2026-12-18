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
