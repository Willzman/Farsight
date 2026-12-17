"""The "why" explainer (Phase 5): read-only answers to "why can't <character> take quest X?" and
"what is NPC Y and what drives it?". Both realms; only SELECTs.

The quest checks follow the core's `Player::CanTakeQuest` (`PlayerQuestState.cpp`) in the same order,
with the same data: prevQuests built from PrevQuestId and other quests' NextQuestId (ObjectMgr::LoadQuests),
exclusive groups, NextQuestIdChain, conditions (source type 19, quest accept). Values that only exist
in a running game (auras, world states, nearby creatures) are reported as "unknown" rather than guessed.
"""
from __future__ import annotations

from .lookups import STATS, rep_rank  # noqa: F401  (rep_rank used below)

QUEST_STATUS = {0: "none", 1: "complete", 3: "incomplete", 5: "failed", 6: "rewarded"}
QUEST_FLAGS_DAILY, QUEST_FLAGS_WEEKLY = 0x1000, 0x8000
SPECIAL_REPEATABLE, SPECIAL_TIMED = 0x1, 0x20
NPCFLAGS = {0x1: "gossip", 0x2: "questgiver", 0x10: "trainer", 0x80: "vendor", 0x1000: "repair",
            0x2000: "flightmaster", 0x10000: "innkeeper", 0x20000: "banker", 0x200000: "auctioneer",
            0x400000: "stable master", 0x4000000: "spellclick"}
TEAM = {469: "Alliance", 67: "Horde"}
CONDITION_NAMES = {1: "aura", 2: "item", 3: "item equipped", 4: "zone", 5: "reputation rank", 6: "team",
                   7: "skill", 8: "quest rewarded", 9: "quest taken", 10: "drunk", 11: "world state",
                   12: "active event", 13: "instance info", 14: "quest none", 15: "class", 16: "race",
                   17: "achievement", 18: "title", 20: "gender", 22: "map", 23: "area", 25: "spell known",
                   26: "phase", 27: "level", 28: "quest complete", 43: "daily done", 47: "quest state"}
SMART_EVENTS = {0: "update in combat", 1: "update out of combat", 2: "health %", 4: "aggro", 5: "kill",
                6: "death", 7: "evade", 8: "spell hit", 10: "LOS out of combat", 11: "respawn", 19: "accepted quest",
                20: "reward quest", 25: "reset", 34: "movement inform", 37: "AI init", 38: "data set",
                40: "waypoint reached", 52: "text over", 54: "just summoned", 60: "update", 61: "link",
                62: "gossip select", 63: "just created", 64: "gossip hello", 73: "spellclick"}
SMART_ACTIONS = {1: "talk", 2: "set faction", 5: "emote", 11: "cast", 12: "summon creature", 17: "set emote state",
                 18: "set unit flag", 19: "remove unit flag", 22: "set event phase", 24: "evade", 26: "quest credit (group)",
                 29: "follow", 33: "kill credit", 37: "die", 41: "despawn", 45: "set data", 46: "move forward",
                 49: "attack start", 53: "waypoint start", 54: "waypoint pause", 62: "teleport", 64: "store targets",
                 69: "move to position", 80: "call timed action list", 85: "self cast", 86: "cross cast",
                 87: "random timed action list", 99: "go set loot state", 116: "set corpse delay"}


def _names(v) -> str:
    return ", ".join(v) if isinstance(v, list) else str(v)


def _mask_names(mask: int, names: dict) -> list[str]:
    return [names.get(i + 1, str(i + 1)) for i in range(32) if mask & (1 << i)]


class Why:
    def __init__(self, cfg, names, lookups):
        self.cfg, self.names, self.lk = cfg, names, lookups

    def q(self, db, sql, args=()):
        return self.names.query(db, sql, args)

    def _realm(self, realm):
        return self.cfg.realms[realm]

    # ------------------------------------------------------------------ character state
    def char_state(self, realm: str, name: str) -> dict | None:
        r = self._realm(realm)
        rows = self.q(r.characters_db, "SELECT guid, name, account, level, race, class, gender, map, zone, online, "
                      "knownTitles FROM characters WHERE name = %s", (name,))
        if not rows:
            return None
        c = rows[0]
        g = c["guid"]
        c["status"] = {x["quest"]: x["status"] for x in self.q(
            r.characters_db, "SELECT quest, status FROM character_queststatus WHERE guid = %s", (g,))}
        c["rewarded"] = {x["quest"] for x in self.q(
            r.characters_db, "SELECT quest FROM character_queststatus_rewarded WHERE guid = %s", (g,))}
        c["daily"] = {x["quest"] for x in self.q(
            r.characters_db, "SELECT quest FROM character_queststatus_daily WHERE guid = %s", (g,))}
        try:
            c["weekly"] = {x["quest"] for x in self.q(
                r.characters_db, "SELECT quest FROM character_queststatus_weekly WHERE guid = %s", (g,))}
        except Exception:  # noqa: BLE001
            c["weekly"] = set()
        c["skills"] = {x["skill"]: x["value"] for x in self.q(
            r.characters_db, "SELECT skill, value FROM character_skills WHERE guid = %s", (g,))}
        c["rep_standing"] = {x["faction"]: x["standing"] for x in self.q(
            r.characters_db, "SELECT faction, standing FROM character_reputation WHERE guid = %s", (g,))}
        return c

    def reputation(self, c: dict, faction_id: int) -> int:
        lk = self.lk.ensure()
        f = lk.factions.get(faction_id)
        base = lk.base_reputation(f, c["race"], c["class"]) if f else 0
        return base + c["rep_standing"].get(faction_id, 0)

    def qstatus(self, c: dict, quest: int, repeatable: bool = False) -> str:
        if quest in c["status"]:
            return QUEST_STATUS.get(c["status"][quest], str(c["status"][quest]))
        if quest in c["rewarded"] and not repeatable:
            return "rewarded"
        return "none"

    # ------------------------------------------------------------------ quests
    def quest(self, realm: str, quest_id: int, char_name: str | None) -> dict:
        r = self._realm(realm)
        rows = self.q(r.world_db, "SELECT * FROM quest_template WHERE Id = %s", (quest_id,))
        if not rows:
            return {"quest": {"id": quest_id}, "verdict": f"quest {quest_id} doesn't exist in {r.world_db}"}
        qt = rows[0]
        lk = self.lk.ensure()
        info = {"id": quest_id, "title": qt.get("Title"), "level": qt.get("Level"), "min_level": qt["MinLevel"],
                "max_level": qt["MaxLevel"] or None, "flags": qt["Flags"], "special_flags": qt["SpecialFlags"],
                "daily": bool(qt["Flags"] & QUEST_FLAGS_DAILY), "weekly": bool(qt["Flags"] & QUEST_FLAGS_WEEKLY),
                "repeatable": bool(qt["SpecialFlags"] & SPECIAL_REPEATABLE),
                "required_races": _mask_names(qt["RequiredRaces"], {k: v["name"] for k, v in lk.races.items()}) if qt["RequiredRaces"] else "any",
                "required_classes": _mask_names(qt["RequiredClasses"], lk.classes) if qt["RequiredClasses"] else "any",
                "prev_quest": qt["PrevQuestId"], "next_quest": qt["NextQuestId"], "exclusive_group": qt["ExclusiveGroup"],
                "next_in_chain": qt["NextQuestIdChain"]}
        # prevQuests, the way ObjectMgr::LoadQuests builds them
        prev = []
        if qt["PrevQuestId"]:
            prev.append(qt["PrevQuestId"])
        for x in self.q(r.world_db, "SELECT Id, NextQuestId FROM quest_template WHERE NextQuestId IN (%s, %s)",
                        (quest_id, -quest_id)):
            prev.append(-x["Id"] if x["NextQuestId"] < 0 else x["Id"])
        prev_chain = [x["Id"] for x in self.q(r.world_db, "SELECT Id FROM quest_template WHERE NextQuestIdChain = %s",
                                               (quest_id,))]
        groups = {}
        gids = {abs(p) for p in prev} | {quest_id}
        meta = {x["Id"]: x for x in self.q(r.world_db, "SELECT Id, Title, ExclusiveGroup, Flags, SpecialFlags FROM quest_template "
                                            f"WHERE Id IN ({','.join(['%s'] * len(gids))})", tuple(gids))}
        for eg in {m["ExclusiveGroup"] for m in meta.values() if m["ExclusiveGroup"]}:
            groups[eg] = [x["Id"] for x in self.q(r.world_db, "SELECT Id FROM quest_template WHERE ExclusiveGroup = %s", (eg,))]
        title = lambda i: (meta.get(i) or {}).get("Title") or self._title(r.world_db, i)  # noqa: E731
        info["prev_quests"] = [{"id": abs(p), "title": title(abs(p)), "needs": "rewarded" if p > 0 else "taken (in log)"} for p in prev]
        disabled = self.q(r.world_db, "SELECT flags, comment FROM disables WHERE sourceType = 1 AND entry = %s", (quest_id,))
        conds = self.q(r.world_db, "SELECT * FROM conditions WHERE SourceTypeOrReferenceId IN (19, 20) AND SourceEntry = %s",
                       (quest_id,))
        out = {"quest": info, "givers": self._quest_npcs(realm, quest_id, "starter"),
               "enders": self._quest_npcs(realm, quest_id, "ender"),
               "conditions": [self._cond_view(cd) for cd in conds],
               "disabled": [{"flags": d["flags"], "comment": d["comment"]} for d in disabled]}
        problems = []
        if disabled:
            problems.append("the quest is disabled in the `disables` table")
        if not out["givers"]:
            problems.append("no creature or game object starts this quest (creature_queststarter / gameobject_queststarter)")
        elif not any(g["spawns"] for g in out["givers"]) and not any(g.get("item") for g in out["givers"]):
            problems.append("its quest givers have no spawns")
        for g in out["givers"]:
            if g["kind"] == "creature" and g["spawns"] and not g.get("questgiver_flag"):
                problems.append(f"giver {g['name']} ({g['id']}) lacks the questgiver npcflag (0x2)")
        if not out["enders"]:
            problems.append("nothing ends this quest (creature_questender / gameobject_questender)")
        out["data_problems"] = problems
        if not char_name:
            out["verdict"] = "; ".join(problems) if problems else "quest data looks complete; pass --char to check a character"
            return out
        c = self.char_state(realm, char_name)
        if not c:
            out["verdict"] = f"no character named {char_name} on {realm}"
            return out
        repeatable = info["repeatable"] or info["daily"] or info["weekly"]
        checks = []

        def check(name, ok, detail=""):
            checks.append({"check": name, "ok": ok, "detail": detail})

        check("not disabled", not disabled, "disabled in `disables`" if disabled else "")
        st = self.qstatus(c, quest_id, repeatable)
        check("status", st == "none", f"already {st}" if st != "none" else "not in log, not rewarded")
        # exclusive group
        eg = qt["ExclusiveGroup"]
        if eg > 0:
            bad = [x for x in groups.get(eg, []) if x != quest_id and (self.qstatus(c, x) != "none" or (
                x in c["rewarded"] and not repeatable))]
            check("exclusive group", not bad, f"group {eg}: already did {', '.join(f'{x} {title(x)}' for x in bad)}" if bad
                  else f"group {eg}: none of {len(groups.get(eg, [])) - 1} other quests done")
        lvl_ok = c["level"] >= qt["MinLevel"] and (not qt["MaxLevel"] or c["level"] <= qt["MaxLevel"])
        check("level", lvl_ok, f"character {c['level']}, quest needs {qt['MinLevel']}" + (f"-{qt['MaxLevel']}" if qt["MaxLevel"] else "+"))
        check("class", not qt["RequiredClasses"] or bool(qt["RequiredClasses"] & (1 << (c["class"] - 1))),
              f"{lk.classes.get(c['class'])}; allowed: {_names(info['required_classes'])}")
        check("race", not qt["RequiredRaces"] or bool(qt["RequiredRaces"] & (1 << (c["race"] - 1))),
              f"{lk.races.get(c['race'], {}).get('name')}; allowed: {_names(info['required_races'])}")
        if qt["RequiredSkillId"]:
            have = c["skills"].get(qt["RequiredSkillId"], 0)
            check("skill", have >= qt["RequiredSkillPoints"],
                  f"{lk.skills.get(qt['RequiredSkillId'], {}).get('name', qt['RequiredSkillId'])} {have} / {qt['RequiredSkillPoints']}")
        if qt["RequiredMinRepFaction"]:
            v = self.reputation(c, qt["RequiredMinRepFaction"])
            check("reputation (min)", v >= qt["RequiredMinRepValue"],
                  f"{self._faction(qt['RequiredMinRepFaction'])}: {v} ({rep_rank(v)[0]}), needs {qt['RequiredMinRepValue']}")
        if qt["RequiredMaxRepFaction"]:
            v = self.reputation(c, qt["RequiredMaxRepFaction"])
            check("reputation (max)", v < qt["RequiredMaxRepValue"],
                  f"{self._faction(qt['RequiredMaxRepFaction'])}: {v}, must be below {qt['RequiredMaxRepValue']}")
        if prev:
            ok_prev, why_prev = False, []
            for p in prev:
                pid = abs(p)
                pst = self.qstatus(c, pid)
                hit = (p > 0 and pid in c["rewarded"]) or (p < 0 and pst != "none")
                why_prev.append(f"{pid} {title(pid)}: {pst} (needs {'rewarded' if p > 0 else 'taken'})")
                if hit:
                    peg = (meta.get(pid) or {}).get("ExclusiveGroup", 0)
                    if peg < 0:  # all quests of a negative group are needed
                        missing = [x for x in groups.get(peg, []) if x != pid and (
                            (p > 0 and x not in c["rewarded"]) or (p < 0 and self.qstatus(c, x) == "none"))]
                        if missing:
                            why_prev.append(f"group {peg} also needs {', '.join(map(str, missing))}")
                            continue
                    ok_prev = True
                    break
            check("previous quests (any one of)", ok_prev, "; ".join(why_prev))
        if qt["NextQuestIdChain"]:
            nst = self.qstatus(c, qt["NextQuestIdChain"])
            check("next in chain not started", nst == "none", f"{qt['NextQuestIdChain']} is {nst}")
        if prev_chain:
            started = [x for x in prev_chain if x in c["status"] and c["status"][x] != 0]
            check("previous chain quest not in progress", not started, ", ".join(map(str, started)))
        if info["daily"]:
            check("daily not done today", quest_id not in c["daily"], "done today" if quest_id in c["daily"] else "")
        if info["weekly"]:
            check("weekly not done this week", quest_id not in c["weekly"], "")
        accept = [cd for cd in out["conditions"] if cd["source_type"] == 19]
        if accept:
            res = self._eval_conditions(c, accept, realm)
            check("conditions (quest accept)", res["ok"], res["detail"])
        mark = [cd for cd in out["conditions"] if cd["source_type"] == 20]
        if mark:
            res = self._eval_conditions(c, mark, realm)
            checks.append({"check": "conditions (quest mark shown)", "ok": res["ok"], "detail": res["detail"],
                           "note": "only hides the ! above the giver; doesn't block accepting"})
        out["character"] = {"name": c["name"], "level": c["level"], "race": lk.races.get(c["race"], {}).get("name"),
                            "class": lk.classes.get(c["class"]), "map": c["map"], "zone": c["zone"],
                            "online": bool(c["online"]), "quest_status": st}
        out["checks"] = checks
        fails = [x for x in checks if x["ok"] is False and "note" not in x]
        unknown = [x for x in checks if x["ok"] is None]
        if fails:
            out["verdict"] = "can't take it: " + "; ".join(f"{x['check']} ({x['detail']})" for x in fails)
        elif problems:
            out["verdict"] = "the character qualifies, but: " + "; ".join(problems)
        elif unknown:
            out["verdict"] = "qualifies on everything Farsight can check; unknown: " + ", ".join(x["check"] for x in unknown)
        else:
            out["verdict"] = "can take it" + (f" from {out['givers'][0]['name']}" if out["givers"] else "")
        return out

    def _title(self, world_db, qid):
        rows = self.q(world_db, "SELECT Title FROM quest_template WHERE Id = %s", (qid,))
        return rows[0]["Title"] if rows else None

    def _faction(self, fid):
        f = self.lk.ensure().factions.get(fid)
        return f"{f['name']} ({fid})" if f else str(fid)

    def _quest_npcs(self, realm, quest_id, which):
        r = self._realm(realm)
        out = []
        ct = "creature_queststarter" if which == "starter" else "creature_questender"
        gt = "gameobject_queststarter" if which == "starter" else "gameobject_questender"
        for x in self.q(r.world_db, f"SELECT q.id, t.name, t.npcflag FROM {ct} q LEFT JOIN creature_template t ON t.entry = q.id "
                        "WHERE q.quest = %s", (quest_id,)):
            sp = self.q(r.world_db, "SELECT guid, map, phaseId, phaseGroup, position_x, position_y, position_z FROM creature "
                        "WHERE id = %s LIMIT 5", (x["id"],))
            out.append({"kind": "creature", "id": x["id"], "name": x["name"], "questgiver_flag": bool((x["npcflag"] or 0) & 2),
                        "spawns": [self._spawn(s) for s in sp]})
        for x in self.q(r.world_db, f"SELECT q.id, t.name FROM {gt} q LEFT JOIN gameobject_template t ON t.entry = q.id "
                        "WHERE q.quest = %s", (quest_id,)):
            sp = self.q(r.world_db, "SELECT guid, map, phaseId, phaseGroup, position_x, position_y, position_z FROM gameobject "
                        "WHERE id = %s LIMIT 5", (x["id"],))
            out.append({"kind": "gameobject", "id": x["id"], "name": x["name"], "spawns": [self._spawn(s) for s in sp]})
        if which == "starter":
            for x in self.q(r.world_db, "SELECT entry, name FROM item_template WHERE startquest = %s LIMIT 5", (quest_id,)):
                out.append({"kind": "item", "id": x["entry"], "name": x["name"], "item": True, "spawns": []})
        return out

    @staticmethod
    def _spawn(s):
        return {"guid": s["guid"], "map": s["map"], "phase": s.get("phaseId"), "phase_group": s.get("phaseGroup"),
                "x": round(s["position_x"], 1), "y": round(s["position_y"], 1), "z": round(s["position_z"], 1)}

    @staticmethod
    def _cond_view(cd):
        return {"source_type": cd["SourceTypeOrReferenceId"], "source_group": cd["SourceGroup"], "else_group": cd["ElseGroup"],
                "type": cd["ConditionTypeOrReference"], "type_name": CONDITION_NAMES.get(cd["ConditionTypeOrReference"], "other"),
                "target": cd["ConditionTarget"], "values": [cd["ConditionValue1"], cd["ConditionValue2"], cd["ConditionValue3"]],
                "negative": bool(cd["NegativeCondition"]), "comment": cd["Comment"]}

    def _eval_one(self, c, cd, realm) -> tuple[bool | None, str]:
        t, (v1, v2, v3) = cd["type"], cd["values"]
        lk = self.lk.ensure()
        r = self._realm(realm)
        if t in (8, 9, 14, 28, 47):
            st = self.qstatus(c, v1)
            if t == 8:
                return v1 in c["rewarded"], f"quest {v1} rewarded? ({st})"
            if t == 9:
                return st in ("incomplete", "complete", "failed"), f"quest {v1} in log? ({st})"
            if t == 14:
                return st == "none", f"quest {v1} not taken? ({st})"
            if t == 28:
                return st == "complete", f"quest {v1} complete, not turned in? ({st})"
            bits = {"none": 1, "complete": 2, "incomplete": 8, "failed": 32, "rewarded": 64}
            return bool(v2 & bits.get(st, 0)), f"quest {v1} state {st} in mask {v2}?"
        if t == 15:
            return bool(v1 & (1 << (c["class"] - 1))), f"class mask {v1}"
        if t == 16:
            return bool(v1 & (1 << (c["race"] - 1))), f"race mask {v1}"
        if t == 6:
            ally = c["race"] in (1, 3, 4, 7, 11, 22, 25)
            horde = c["race"] in (2, 5, 6, 8, 9, 10, 26)
            return (v1 == 469 and ally) or (v1 == 67 and horde), f"team {TEAM.get(v1, v1)}"
        if t == 27:
            cmp = {0: c["level"] == v1, 1: c["level"] > v1, 2: c["level"] < v1, 3: c["level"] >= v1, 4: c["level"] <= v1}
            return cmp.get(v2, c["level"] == v1), f"level {c['level']} vs {v1} (cmp {v2})"
        if t == 7:
            have = c["skills"].get(v1, 0)
            return have >= v2, f"{lk.skills.get(v1, {}).get('name', v1)} {have} / {v2}"
        if t == 5:
            v = self.reputation(c, v1)
            idx = [-42000, -6000, -3000, 0, 3000, 9000, 21000, 42000]
            rank = max(i for i, e in enumerate(idx) if v >= e) if v >= -42000 else 0
            return bool(v2 & (1 << rank)), f"{self._faction(v1)} rank {rep_rank(v)[0]} in mask {v2}"
        if t == 20:
            return c["gender"] == v1, f"gender {c['gender']} == {v1}"
        if t == 22:
            return c["map"] == v1, f"on map {c['map']} == {v1} (saved position)"
        if t == 4:
            return c["zone"] == v1, f"in zone {c['zone']} == {v1} (saved position)"
        if t == 17:
            got = self.q(r.characters_db, "SELECT 1 FROM character_achievement WHERE guid = %s AND achievement = %s", (c["guid"], v1))
            return bool(got), f"achievement {v1} ({lk.achievements.get(v1, {}).get('name', '?')})"
        if t == 25:
            got = self.q(r.characters_db, "SELECT 1 FROM character_spell WHERE guid = %s AND spell = %s", (c["guid"], v1))
            return bool(got), f"knows spell {v1} ({lk.spell(v1)['name']})"
        if t == 2:
            got = self.q(r.characters_db, "SELECT COALESCE(SUM(ii.count), 0) AS n FROM item_instance ii JOIN character_inventory ci "
                         "ON ci.item = ii.guid WHERE ci.guid = %s AND ii.itemEntry = %s", (c["guid"], v1))
            n = int(got[0]["n"]) if got else 0
            return n >= max(1, v2), f"has item {v1} x{n}, needs {max(1, v2)}"
        if t == 43:
            return v1 in c["daily"], f"daily {v1} done today"
        if t == 1 and "auras" in c:
            return v1 in c["auras"], f"has aura {v1} ({lk.spell(v1)['name']}; saved auras)"
        if t == 12:
            return None, f"game event {v1} active? (see `farsight events {realm}`)"
        return None, f"{CONDITION_NAMES.get(t, f'type {t}')}: needs the running game to check"

    def _eval_conditions(self, c, conds, realm) -> dict:
        """Rows in one ElseGroup must all hold; any one ElseGroup holding is enough (ConditionMgr)."""
        groups: dict[int, list] = {}
        for cd in conds:
            groups.setdefault(cd["else_group"], []).append(cd)
        detail, any_unknown = [], False
        for eg, rows in groups.items():
            ok_all, parts = True, []
            for cd in rows:
                ok, d = self._eval_one(c, cd, realm)
                if ok is not None and cd["negative"]:
                    ok = not ok
                    d = "NOT " + d
                if ok is None:
                    any_unknown = True
                    ok_all = None if ok_all is not False else False
                elif not ok:
                    ok_all = False
                parts.append(f"{'?' if ok is None else 'ok' if ok else 'FAIL'}: {d}")
            detail.append(f"group {eg}: " + "; ".join(parts))
            if ok_all is True:
                return {"ok": True, "detail": " | ".join(detail)}
        return {"ok": None if any_unknown else False, "detail": " | ".join(detail)}

    # ------------------------------------------------------------------ NPCs
    def npc(self, realm: str, entry: int | None = None, guid: int | None = None) -> dict:
        r = self._realm(realm)
        spawn = None
        if guid:
            rows = self.q(r.world_db, "SELECT * FROM creature WHERE guid = %s", (guid,))
            if not rows:
                return {"error": f"no creature spawn {guid}"}
            spawn = rows[0]
            entry = spawn["id"]
        rows = self.q(r.world_db, "SELECT * FROM creature_template WHERE entry = %s", (entry,))
        if not rows:
            return {"error": f"no creature_template {entry}"}
        t = rows[0]
        spawns = self.q(r.world_db, "SELECT guid, map, phaseId, phaseGroup, position_x, position_y, position_z, spawntimesecs, "
                        "spawndist, MovementType, npcflag FROM creature WHERE id = %s LIMIT 50", (entry,))
        nspawn = self.q(r.world_db, "SELECT COUNT(*) AS n FROM creature WHERE id = %s", (entry,))[0]["n"]
        smart = self.q(r.world_db, "SELECT * FROM smart_scripts WHERE (entryorguid = %s AND source_type = 0) OR "
                       "(entryorguid = %s AND source_type = 0) ORDER BY entryorguid, id",
                       (entry, -(guid or 0) if guid else -999999999))
        loot = []
        if t["lootid"]:
            for x in self.q(r.world_db, "SELECT l.item, l.ChanceOrQuestChance AS chance, l.groupid, l.mincountOrRef AS mn, "
                            "l.maxcount AS mx, i.name FROM creature_loot_template l LEFT JOIN item_template i ON i.entry = l.item "
                            "WHERE l.entry = %s ORDER BY ABS(l.ChanceOrQuestChance) DESC LIMIT 40", (t["lootid"],)):
                loot.append({"item": x["item"], "name": x["name"], "chance": x["chance"], "group": x["groupid"],
                             "reference": x["mn"] < 0, "count": [abs(x["mn"]), x["mx"]]})
        vendor = self.q(r.world_db, "SELECT v.item, v.maxcount, v.ExtendedCost, i.name FROM npc_vendor v LEFT JOIN item_template i "
                        "ON i.entry = v.item WHERE v.entry = %s ORDER BY v.slot LIMIT 60", (entry,))
        gossip = self.q(r.world_db, "SELECT OptionID, OptionText, OptionType, OptionNpcflag, ActionMenuID FROM gossip_menu_option "
                        "WHERE MenuID = %s", (t["gossip_menu_id"],)) if t["gossip_menu_id"] else []
        starts = self.q(r.world_db, "SELECT q.quest, t.Title FROM creature_queststarter q LEFT JOIN quest_template t ON t.Id = q.quest "
                        "WHERE q.id = %s", (entry,))
        ends = self.q(r.world_db, "SELECT q.quest, t.Title FROM creature_questender q LEFT JOIN quest_template t ON t.Id = q.quest "
                      "WHERE q.id = %s", (entry,))
        conds = self.q(r.world_db, "SELECT * FROM conditions WHERE (SourceTypeOrReferenceId = 22 AND SourceEntry = %s) OR "
                       "(SourceTypeOrReferenceId IN (14, 15) AND SourceGroup = %s AND %s > 0) OR "
                       "(SourceTypeOrReferenceId = 23 AND SourceGroup = %s)", (entry, t["gossip_menu_id"], t["gossip_menu_id"], entry))
        path = None
        if spawn:
            add = self.q(r.world_db, "SELECT * FROM creature_addon WHERE guid = %s", (spawn["guid"],))
            if add and add[0]["path_id"]:
                n = self.q(r.world_db, "SELECT COUNT(*) AS n FROM waypoint_data WHERE id = %s", (add[0]["path_id"],))[0]["n"]
                path = {"path_id": add[0]["path_id"], "points": n}
        ai = t["ScriptName"] and "C++ script" or (t["AIName"] or "default (by type/flags)")
        problems = []
        if t["AIName"] == "SmartAI" and not smart:
            problems.append("AIName is SmartAI but there are no smart_scripts rows")
        if smart and t["AIName"] != "SmartAI":
            problems.append(f"has smart_scripts rows but AIName is {t['AIName']!r}, so they never run")
        if t["ScriptName"] and t["AIName"]:
            problems.append("has both ScriptName and AIName; the C++ script wins")
        if (t["npcflag"] & 0x80) and not vendor:
            problems.append("vendor flag but no npc_vendor rows")
        if (t["npcflag"] & 2) and not (starts or ends):
            problems.append("questgiver flag but starts and ends no quests")
        if (starts or ends) and not (t["npcflag"] & 2):
            problems.append("starts/ends quests but lacks the questgiver flag (0x2)")
        if not nspawn:
            problems.append("no spawns in `creature` (summoned by a script, or missing)")
        return {
            "entry": entry, "name": t["name"], "subname": t["subname"], "level": [t["minlevel"], t["maxlevel"]],
            "faction": [t["faction_A"], t["faction_H"]], "npcflag": t["npcflag"],
            "npcflags": [n for b, n in NPCFLAGS.items() if t["npcflag"] & b], "rank": t["npc_rank"], "type": t["type"],
            "unit_flags": t["unit_flags"], "flags_extra": t["flags_extra"], "health_mod": t["Health_mod"],
            "ai": {"kind": ai, "AIName": t["AIName"] or None, "ScriptName": t["ScriptName"] or None},
            "spell_slots": [t[f"spell{i}"] for i in range(1, 9) if t[f"spell{i}"]],
            "spawn": {**self._spawn(spawn), "spawntimesecs": spawn["spawntimesecs"], "movement": spawn["MovementType"],
                      "wander": spawn["spawndist"], "path": path} if spawn else None,
            "spawns": {"count": nspawn, "first": [{**self._spawn(s), "respawn_s": s["spawntimesecs"],
                                                   "movement": s["MovementType"]} for s in spawns[:20]]},
            "smart_scripts": [{"id": s["id"], "link": s["link"], "event": SMART_EVENTS.get(s["event_type"], s["event_type"]),
                               "event_params": [s[f"event_param{i}"] for i in range(1, 5)], "phase_mask": s["event_phase_mask"],
                               "chance": s["event_chance"], "action": SMART_ACTIONS.get(s["action_type"], s["action_type"]),
                               "action_params": [s[f"action_param{i}"] for i in range(1, 7)], "target": s["target_type"],
                               "comment": s["comment"], "for": "spawn" if s["entryorguid"] < 0 else "entry"} for s in smart[:60]],
            "loot": {"lootid": t["lootid"], "gold": [t["mingold"], t["maxgold"]], "items": loot},
            "vendor": [{"item": v["item"], "name": v["name"], "limited": v["maxcount"] or None, "extended_cost": v["ExtendedCost"]}
                       for v in vendor],
            "gossip": {"menu": t["gossip_menu_id"], "options": [dict(o) for o in gossip]},
            "quests": {"starts": [{"id": x["quest"], "title": x["Title"]} for x in starts],
                       "ends": [{"id": x["quest"], "title": x["Title"]} for x in ends]},
            "conditions": [self._cond_view(cd) for cd in conds],
            "problems": problems,
        }
