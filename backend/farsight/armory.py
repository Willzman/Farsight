"""Armory, guilds, Auction House, calendar and realm status: read-only queries on the characters,
world and auth databases (SELECT-only user), with names from lookups.py.

Every method is blocking: call it with asyncio.to_thread. Results are cached briefly; the game
databases are only ever read.
"""
from __future__ import annotations

import logging
import statistics
import threading
import time

from . import pawn
from .lookups import (BONDING, CALENDAR_TYPES, DIFFICULTY, EQUIP_SLOTS, GUILD_NEWS, INVENTORY_TYPES,
                      INVITE_STATUS, PRIMARY_STATS, QUALITY, SOCKET_COLORS, STATS, Lookups, rep_rank)

log = logging.getLogger("farsight.armory")

PROFESSION_CATEGORIES = {11: "primary", 9: "secondary"}
GUILD_REP_FACTION = 1168


class NotFound(Exception):
    pass


def _in(ids) -> str:
    return ",".join(["%s"] * len(ids))


def _chunks(seq, n=1000):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _upgrade_rank(p: dict | None) -> float:
    """Biggest % upgrade first; an empty slot filled counts as the biggest."""
    if not p:
        return float("-inf")
    return p["upgrade_pct"] if p["upgrade_pct"] is not None else (1e9 if p["diff"] > 0 else -1e9)


class Armory:
    def __init__(self, cfg, names, lookups: Lookups, game=None):
        self.cfg = cfg
        self.game = game
        self.names = names
        self.lk = lookups
        self.bot_prefixes = [p.upper() for p in cfg.bot_prefixes]
        self._items: dict[str, dict[int, dict]] = {}
        self._accounts: dict[int, str] = {}
        self._cache: dict[tuple, tuple[float, object]] = {}
        self._lock = threading.Lock()

    # ---------------- plumbing ----------------
    def q(self, db: str, sql: str, args=()) -> list[dict]:
        return self.names.query(db, sql, args)

    def cached(self, key: tuple, ttl: float, fn):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        val = fn()
        with self._lock:
            self._cache[key] = (time.time(), val)
            if len(self._cache) > 2000:
                for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:500]:
                    self._cache.pop(k, None)
        return val

    def realm(self, key: str):
        return self.cfg.realms[key]

    def account_names(self, ids) -> dict[int, str]:
        need = [i for i in set(ids) if i not in self._accounts]
        for ch in _chunks(need):
            for r in self.q(self.cfg.auth_db, f"SELECT id, username FROM account WHERE id IN ({_in(ch)})", ch):
                self._accounts[r["id"]] = r["username"]
        return {i: self._accounts.get(i, "") for i in ids}

    def is_bot_account(self, username: str) -> bool:
        return any(username.upper().startswith(p) for p in self.bot_prefixes)

    # ---------------- items ----------------
    def items(self, realm: str, ids) -> dict[int, dict]:
        lk = self.lk.ensure()
        cache = self._items.setdefault(realm, {})
        need = [i for i in set(ids) if i and i not in cache]
        for ch in _chunks(need):
            for r in self.q(self.realm(realm).world_db, f"SELECT * FROM item_template WHERE entry IN ({_in(ch)})", ch):
                cache[r["entry"]] = self._item_view(r, lk)
            for i in ch:
                cache.setdefault(i, {"id": i, "name": None, "quality": "poor", "missing": True})
        return {i: cache.get(i) for i in ids if i}

    def _item_view(self, r: dict, lk: Lookups) -> dict:
        stats = []
        for n in range(1, 11):
            t, v = r.get(f"stat_type{n}"), r.get(f"stat_value{n}")
            if v:
                stats.append({"type": t, "name": STATS.get(t, f"stat {t}"), "value": v, "primary": t in PRIMARY_STATS})
        spells = []
        for n in range(1, 6):
            sid = r.get(f"spellid_{n}")
            if sid and sid > 0:
                s = lk.spells.get(sid)
                spells.append({"id": sid, "trigger": {0: "use", 1: "equip", 2: "chance_on_hit", 6: "learn"}.get(
                    r.get(f"spelltrigger_{n}"), r.get(f"spelltrigger_{n}")), "name": s[0] if s else None,
                    "text": s[1] if s else None})
        sockets = [SOCKET_COLORS.get(r.get(f"socketColor_{n}"), r.get(f"socketColor_{n}"))
                   for n in range(1, 4) if r.get(f"socketColor_{n}")]
        return {
            "id": r["entry"], "name": r["name"], "quality": QUALITY.get(r["Quality"], r["Quality"]),
            "quality_id": r["Quality"], "item_level": r["ItemLevel"], "required_level": r["RequiredLevel"],
            "class": r["class"], "subclass": r["subclass"], "class_name": lk.item_classes.get(r["class"]),
            "subclass_name": lk.item_subclasses.get((r["class"], r["subclass"])),
            "slot": INVENTORY_TYPES.get(r["InventoryType"], r["InventoryType"]), "inventory_type": r["InventoryType"],
            "bonding": BONDING.get(r["bonding"]), "stats": stats, "spells": spells, "sockets": sockets,
            "socket_bonus": lk.enchants.get(r["socketBonus"]) if r["socketBonus"] else None,
            "set": {"id": r["itemset"], "name": lk.item_sets.get(r["itemset"])} if r["itemset"] else None,
            "durability": r["MaxDurability"] or None, "speed": round(r["delay"] / 1000, 2) if r["delay"] else None,
            "unique": r["maxcount"] == 1, "stack": r["stackable"], "sell_price": r["SellPrice"],
            "description": r["description"] or None, "allowable_class": r["AllowableClass"],
            "icon": lk.display_icons.get(r["displayid"], ""),
        }

    # ---------------- characters ----------------
    def search(self, realm: str, text: str, limit: int = 50) -> list[dict]:
        rows = self.q(self.realm(realm).characters_db,
                      "SELECT c.guid, c.name, c.account, c.race, c.class, c.gender, c.level, c.online, "
                      "g.name AS guild FROM characters c LEFT JOIN guild_member m ON m.guid = c.guid "
                      "LEFT JOIN guild g ON g.guildid = m.guildid WHERE c.name LIKE %s AND c.deleteDate IS NULL "
                      "ORDER BY c.level DESC, c.name LIMIT %s", (text.replace("%", "") + "%", max(1, min(limit, 200))))
        return self._char_rows(rows)

    def _char_rows(self, rows: list[dict]) -> list[dict]:
        lk = self.lk.ensure()
        accts = self.account_names([r["account"] for r in rows])
        out = []
        for r in rows:
            out.append({"guid": r["guid"], "name": r["name"], "level": r["level"],
                        "race": lk.races.get(r["race"], {}).get("name"), "class": lk.classes.get(r["class"]),
                        "class_id": r["class"], "race_id": r["race"],
                        "faction": lk.races.get(r["race"], {}).get("team"), "online": bool(r.get("online")),
                        "guild": r.get("guild"), "bot": self.is_bot_account(accts.get(r["account"], "")),
                        "account": r["account"]})
        return out

    def own_characters(self, realm: str, account: int) -> list[dict]:
        rows = self.q(self.realm(realm).characters_db,
                      "SELECT c.guid, c.name, c.account, c.race, c.class, c.gender, c.level, c.online, g.name AS guild "
                      "FROM characters c LEFT JOIN guild_member m ON m.guid = c.guid LEFT JOIN guild g ON "
                      "g.guildid = m.guildid WHERE c.account = %s AND c.deleteDate IS NULL ORDER BY c.level DESC",
                      (account,))
        return self._char_rows(rows)

    def _char(self, realm: str, name: str) -> dict:
        rows = self.q(self.realm(realm).characters_db,
                      "SELECT * FROM characters WHERE name = %s AND deleteDate IS NULL", (name,))
        if not rows:
            raise NotFound(f"no character {name!r} on {realm}")
        return rows[0]

    def character(self, realm: str, name: str, viewer_account: int | None, admin: bool) -> dict:
        lk = self.lk.ensure()
        c = self._char(realm, name)
        db = self.realm(realm).characters_db
        g = c["guid"]
        base = self._char_rows([c])[0]
        own = admin or (viewer_account and viewer_account == c["account"])
        guild = self.q(db, "SELECT g.guildid, g.name, g.level, m.member_rank, r.rname FROM guild_member m JOIN guild g "
                           "ON g.guildid = m.guildid LEFT JOIN guild_rank r ON r.guildid = m.guildid AND r.rid = "
                           "m.member_rank WHERE m.guid = %s", (g,))
        # gear
        inv = self.q(db, "SELECT ci.slot, ii.itemEntry, ii.enchantments, ii.reforgeID, ii.randomPropertyId, "
                         "ii.durability, t.transmogrifyId AS transmog FROM character_inventory ci JOIN item_instance ii ON "
                         "ii.guid = ci.item LEFT JOIN item_instance_transmog t ON t.itemGuid = ii.guid "
                         "WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot < 19", (g,))
        items = self.items(realm, [r["itemEntry"] for r in inv] + [r["transmog"] or 0 for r in inv])
        gear = []
        for r in sorted(inv, key=lambda r: r["slot"]):
            it = items.get(r["itemEntry"]) or {"id": r["itemEntry"]}
            ench = [int(x) for x in (r["enchantments"] or "").split()]
            perm = ench[0] if ench else 0
            gems = [ench[i] for i in (6, 9, 12) if len(ench) > i and ench[i]]
            ref = lk.reforges.get(r["reforgeID"]) if r["reforgeID"] else None
            gear.append({"slot": EQUIP_SLOTS[r["slot"]], "slot_id": r["slot"], "item": it,
                         "enchant": lk.enchants.get(perm) if perm else None,
                         "gems": [lk.enchants.get(x, f"enchant {x}") for x in gems],
                         "reforge": {"from": STATS.get(ref[0]), "to": STATS.get(ref[1])} if ref else None,
                         "transmog": (items.get(r["transmog"]) or {}).get("name") if r["transmog"] else None})
        ilvls = []
        for x in gear:
            if x["slot"] in ("shirt", "tabard") or not x["item"].get("item_level"):
                continue
            ilvls.append(x["item"]["item_level"])
            if x["slot"] == "main_hand" and x["item"].get("inventory_type") == 17 and \
                    not any(y["slot"] == "off_hand" for y in gear):
                ilvls.append(x["item"]["item_level"])
        # spec, talents, glyphs
        talents = self.q(db, "SELECT spell, spec FROM character_talent WHERE guid = %s", (g,))
        glyphs = self.q(db, "SELECT * FROM character_glyphs WHERE guid = %s", (g,))
        specs_known = lk.class_specs(c["class"])
        groups = []
        for spec_idx in range(max(1, c["speccount"] or 1)):
            tl = [lk.talent_by_spell.get(t["spell"]) for t in talents if t["spec"] == spec_idx]
            tl = sorted([t for t in tl if t], key=lambda t: t["tier"])
            gl = next((r for r in glyphs if r["spec"] == spec_idx), None)
            groups.append({"index": spec_idx, "active": spec_idx == c["activespec"],
                           "talents": [{"tier": t["tier"], "column": t["column"], **lk.spell(t["spell"])} for t in tl],
                           "glyphs": [lk.glyph(gl[f"glyph{i}"]) for i in range(1, 7) if gl and gl[f"glyph{i}"]]})
        spec_id = c["talentTree"] if "talentTree" in c else None
        if isinstance(spec_id, str):
            parts = [int(x) for x in spec_id.split() if x.isdigit()]
            spec_id = parts[c["activespec"]] if len(parts) > c["activespec"] else (parts[0] if parts else None)
        spec = lk.specs.get(spec_id) if spec_id else None
        # professions, reputations, stats, titles
        skills = self.q(db, "SELECT skill, value, max FROM character_skills WHERE guid = %s", (g,))
        profs = [{"id": s["skill"], "name": lk.skills[s["skill"]]["name"], "value": s["value"], "max": s["max"],
                  "kind": PROFESSION_CATEGORIES[lk.skills[s["skill"]]["category"]]}
                 for s in skills if s["skill"] in lk.skills and lk.skills[s["skill"]]["category"] in PROFESSION_CATEGORIES]
        reps = []
        for r in self.q(db, "SELECT faction, standing, flags FROM character_reputation WHERE guid = %s", (g,)):
            f = lk.factions.get(r["faction"])
            if not f or not r["flags"] & 1 or r["flags"] & (4 | 8):  # visible, not hidden/inactive-hidden
                continue
            total = lk.base_reputation(f, c["race"], c["class"]) + r["standing"]
            rank, val, size = rep_rank(total)
            reps.append({"id": f["id"], "name": f["name"], "parent": lk.factions.get(f["parent"], {}).get("name"),
                         "standing": total, "rank": rank, "value": val, "max": size,
                         "at_war": bool(r["flags"] & 2)})
        reps.sort(key=lambda x: (x["parent"] or "", x["name"]))
        st = self.q(db, "SELECT * FROM character_stats WHERE guid = %s", (g,))
        known = [int(x) for x in (c.get("knownTitles") or "").split()]
        title = lk.titles.get(c["chosenTitle"]) if c.get("chosenTitle") else None
        pts = self.q(db, "SELECT achievement FROM character_achievement WHERE guid = %s", (g,))
        points = sum(lk.achievements.get(a["achievement"], {}).get("points", 0) for a in pts)
        out = {
            **base, "gender": c["gender"], "title": title.replace("%s", c["name"]).strip() if title else None,
            "guild": {"id": guild[0]["guildid"], "name": guild[0]["name"], "rank": guild[0]["rname"]} if guild else None,
            "zone": self._area(c["zone"]),
            "map": {"id": c["map"], "name": self.game.map_name(c["map"]) if self.game else None},
            "played_s": c["totaltime"], "played_level_s": c["leveltime"],
            "last_seen": c["logout_time"] or None, "achievement_points": points, "achievements_earned": len(pts),
            "spec": {"id": spec["id"], "name": spec["name"], "icon": spec["icon"]} if spec else None,
            "talent_groups": groups, "specs": [{"id": s["id"], "name": s["name"]} for s in specs_known],
            "item_level": round(sum(ilvls) / max(1, len(ilvls) if len(ilvls) >= 16 else 16), 1) if ilvls else 0,
            "gear": gear, "professions": profs, "reputations": reps,
            "stats": {k: v for k, v in st[0].items() if k != "guid"} if st else None,
            "titles_known": sum(bin(x).count("1") for x in known),
            "honorable_kills": c["totalKills"],
        }
        if own:
            out["money"] = c["money"]
        return out

    def _area(self, aid):
        return {"id": aid, "name": self.game.area_name(aid) if self.game else None}

    def achievements(self, realm: str, name: str, incomplete: bool = False) -> dict:
        lk = self.lk.ensure()
        c = self._char(realm, name)
        db = self.realm(realm).characters_db
        earned = self.q(db, "SELECT achievement, date FROM character_achievement WHERE guid = %s ORDER BY date DESC",
                        (c["guid"],))
        out_e = []
        for r in earned:
            a = lk.achievements.get(r["achievement"], {})
            out_e.append({"id": r["achievement"], "name": a.get("name"), "points": a.get("points", 0),
                          "category": lk.ach_categories.get(a.get("category"), {}).get("name"),
                          "icon": a.get("icon"), "date": r["date"]})
        res = {"name": c["name"], "points": sum(x["points"] for x in out_e), "earned_count": len(out_e),
               "earned": out_e}
        if incomplete:
            done = {r["achievement"] for r in earned}
            prog = self.q(db, "SELECT criteria, counter, date FROM character_achievement_progress WHERE guid = %s",
                          (c["guid"],))
            per: dict[int, list] = {}
            for p in prog:
                for ach, node, amount in lk.achievement_root(p["criteria"]):
                    # skip earned ones and statistics (flag 1 = counter: they never complete)
                    if ach in done or lk.achievements.get(ach, {}).get("flags", 0) & 1:
                        continue
                    per.setdefault(ach, []).append({"criteria": p["criteria"], "counter": p["counter"],
                                                    "needed": amount or None,
                                                    "description": lk.tree_info.get(node, (0, 0, ""))[2] or None,
                                                    "date": p["date"]})
            res["in_progress"] = sorted(
                ({"id": a, "name": lk.achievements.get(a, {}).get("name"),
                  "points": lk.achievements.get(a, {}).get("points", 0), "criteria": v} for a, v in per.items()),
                key=lambda x: -max(c2["date"] or 0 for c2 in x["criteria"]))
        return res

    def statistics(self, realm: str, name: str) -> dict:
        """Statistics (achievements with the counter flag): their value is the criteria counter the server keeps
        in character_achievement_progress. Flags: 0x20 = how many criteria reached their amount (e.g. factions at
        Exalted), 8 = sum of the criteria, 16 = the highest one; otherwise the highest (most have one criteria).
        0x40 (per-day average) is shown as the total: the server keeps no character creation date."""
        lk = self.lk.ensure()
        c = self._char(realm, name)
        prog = self.q(self.realm(realm).characters_db,
                      "SELECT criteria, counter, date FROM character_achievement_progress WHERE guid = %s", (c["guid"],))
        vals: dict[int, list] = {}
        dates: dict[int, int] = {}
        for p in prog:
            for ach, _node, amount in lk.achievement_root(p["criteria"]):
                if lk.achievements.get(ach, {}).get("flags", 0) & 1:
                    vals.setdefault(ach, []).append((p["counter"], amount or 0))
                    dates[ach] = max(dates.get(ach, 0), p["date"] or 0)

        def path(cat):
            names = []
            while cat is not None and cat in lk.ach_categories and cat != 1:
                names.append(lk.ach_categories[cat]["name"])
                cat = lk.ach_categories[cat]["parent"]
            return list(reversed(names))

        groups: dict[str, list] = {}
        for ach, v in vals.items():
            a = lk.achievements.get(ach, {})
            fl = a.get("flags", 0)
            if fl & 0x20:
                value = sum(1 for cnt, amt in v if amt and cnt >= amt)
            elif fl & 8:
                value = sum(cnt for cnt, _ in v)
            else:
                value = max(cnt for cnt, _ in v)
            if not value:
                continue
            pth = path(a.get("category"))
            groups.setdefault(" / ".join(pth) or "Other", []).append(
                {"id": ach, "name": a.get("name"), "value": value, "date": dates.get(ach) or None,
                 **({"shown_as": "total"} if fl & 0x40 else {})})
        out = [{"category": k, "statistics": sorted(v, key=lambda x: x["name"] or "")} for k, v in sorted(groups.items())]
        return {"name": c["name"], "count": sum(len(g["statistics"]) for g in out), "categories": out}

    def collections(self, realm: str, name: str) -> dict:
        lk = self.lk.ensure()
        c = self._char(realm, name)
        db = self.realm(realm).characters_db
        spells = {r["spell"] for r in self.q(db, "SELECT spell FROM character_spell WHERE guid = %s AND disabled = 0",
                                             (c["guid"],))}
        mounts = sorted((lk.spell(s) for s in spells if s in lk.mount_spells), key=lambda m: m["name"] or "")
        pets = []
        rows = self.q(db, "SELECT species, nickname, level, quality, breed, flags FROM account_battle_pet "
                          "WHERE accountId = %s", (c["account"],))
        npcs = {lk.pet_species.get(r["species"], {}).get("npc") for r in rows}
        npc_names = {}
        npcs.discard(None)
        for ch in _chunks(npcs):
            for r in self.q(self.realm(realm).world_db,
                            f"SELECT entry, name FROM creature_template WHERE entry IN ({_in(ch)})", ch):
                npc_names[r["entry"]] = r["name"]
        for r in rows:
            sp = lk.pet_species.get(r["species"], {})
            pets.append({"species": r["species"], "name": npc_names.get(sp.get("npc")), "nickname": r["nickname"] or None,
                         "level": r["level"], "quality": QUALITY.get(r["quality"], r["quality"]),
                         "icon": lk.spell(sp.get("spell", 0))["icon"] if sp else ""})
        pets.sort(key=lambda p: (-p["level"], p["name"] or ""))
        known = [int(x) for x in (c.get("knownTitles") or "").split()]
        titles = []
        for i, word in enumerate(known):
            for b in range(32):
                if word & (1 << b) and (i * 32 + b) in lk.titles:
                    titles.append(lk.titles[i * 32 + b].replace("%s", c["name"]).strip(", "))
        return {"name": c["name"], "mounts": mounts, "battle_pets": pets, "titles": sorted(titles),
                "counts": {"mounts": len(mounts), "battle_pets": len(pets), "titles": len(titles)}}

    def progression(self, realm: str, name: str) -> dict:
        lk = self.lk.ensure()
        c = self._char(realm, name)
        db = self.realm(realm).characters_db
        rows = self.q(db, "SELECT i.id, i.map, i.difficulty, i.resettime, i.completedEncounters, ci.permanent "
                          "FROM character_instance ci JOIN instance i ON i.id = ci.instance WHERE ci.guid = %s",
                          (c["guid"],))
        locks = []
        for r in rows:
            encs = lk.encounters_by_map.get((r["map"], r["difficulty"])) or lk.encounters_by_map.get((r["map"], -1)) or []
            done = [e["name"] for e in encs if r["completedEncounters"] & (1 << e["index"])]
            locks.append({"instance": r["id"], "map": r["map"],
                          "name": self.game.map_name(r["map"]) if self.game else None, "difficulty": DIFFICULTY.get(r["difficulty"], r["difficulty"]),
                          "saved": bool(r["permanent"]), "resets": r["resettime"] or None,
                          "bosses_killed": done, "bosses_total": len(encs),
                          "bosses_left": [e["name"] for e in encs if e["name"] not in done]})
        return {"name": c["name"], "lockouts": locks}

    def activity(self, realm: str, name: str, store_events: list[dict], limit: int = 50) -> dict:
        lk = self.lk.ensure()
        c = self._char(realm, name)
        db = self.realm(realm).characters_db
        out = []
        for r in self.q(db, "SELECT achievement, date FROM character_achievement WHERE guid = %s ORDER BY date DESC "
                            "LIMIT %s", (c["guid"], limit)):
            a = lk.achievements.get(r["achievement"], {})
            out.append({"t": r["date"], "kind": "achievement", "id": r["achievement"], "text": a.get("name"),
                        "points": a.get("points"), "icon": a.get("icon")})
        news = self.q(db, "SELECT EventType, Value, TimeStamp FROM guild_newslog WHERE PlayerGuid = %s "
                          "ORDER BY TimeStamp DESC LIMIT %s", (c["guid"], limit))
        out += self._news_rows(realm, news)
        loot = [e for e in store_events if e.get("type") == "loot" and e.get("item")]
        qual = self.items(realm, [e["item"] for e in loot])
        for e in store_events:
            t = e.get("t", 0) // 1000
            if e.get("type") == "loot" and (qual.get(e.get("item")) or {}).get("quality_id", 0) >= 4:
                it = qual[e["item"]]
                out.append({"t": t, "kind": "loot", "id": e["item"], "text": it["name"], "quality": it["quality"],
                            "icon": it["icon"]})
            elif e.get("type") in ("level", "levelup"):
                out.append({"t": t, "kind": "level", "text": f"Reached level {e.get('level')}", "level": e.get("level")})
            elif e.get("type") == "boss_kill":
                out.append({"t": t, "kind": "boss_kill", "text": e.get("boss_name") or e.get("creature_name"),
                            "map": e.get("map")})
        out.sort(key=lambda x: -(x["t"] or 0))
        return {"name": c["name"], "count": min(limit, len(out)), "activity": out[:limit]}

    def _news_rows(self, realm: str, news: list[dict]) -> list[dict]:
        lk = self.lk
        items = self.items(realm, [n["Value"] for n in news if n["EventType"] in (3, 4, 5)])
        out = []
        for n in news:
            kind = GUILD_NEWS.get(n["EventType"], n["EventType"])
            v = n["Value"]
            text = None
            if n["EventType"] in (0, 1):
                text = lk.achievements.get(v, {}).get("name")
            elif n["EventType"] == 2:
                text = lk.encounters.get(v, {}).get("name")
            elif n["EventType"] in (3, 4, 5):
                text = (items.get(v) or {}).get("name")
            elif n["EventType"] == 6:
                text = f"Guild level {v}"
            out.append({"t": n["TimeStamp"], "kind": kind, "id": v, "text": text,
                        **({"quality": (items.get(v) or {}).get("quality")} if n["EventType"] in (3, 4, 5) else {})})
        return out

    # ---------------- guilds ----------------
    def guild_search(self, realm: str, text: str) -> list[dict]:
        return self.q(self.realm(realm).characters_db,
                      "SELECT g.guildid AS id, g.name, g.level, COUNT(m.guid) AS members FROM guild g LEFT JOIN "
                      "guild_member m ON m.guildid = g.guildid WHERE g.name LIKE %s GROUP BY g.guildid ORDER BY "
                      "members DESC LIMIT 50", (text.replace("%", "") + "%",))

    def guild(self, realm: str, name: str) -> dict:
        lk = self.lk.ensure()
        db = self.realm(realm).characters_db
        rows = self.q(db, "SELECT * FROM guild WHERE name = %s", (name,))
        if not rows:
            raise NotFound(f"no guild {name!r} on {realm}")
        gd = rows[0]
        gid = gd["guildid"]
        ranks = self.q(db, "SELECT rid, rname FROM guild_rank WHERE guildid = %s ORDER BY rid", (gid,))
        rname = {r["rid"]: r["rname"] for r in ranks}
        mem = self.q(db, "SELECT c.guid, c.name, c.account, c.race, c.class, c.level, c.online, c.logout_time, "
                         "m.member_rank, r.standing FROM guild_member m JOIN characters c ON c.guid = m.guid LEFT JOIN "
                         "character_reputation r ON r.guid = c.guid AND r.faction = %s WHERE m.guildid = %s "
                         "ORDER BY m.member_rank, c.level DESC, c.name", (GUILD_REP_FACTION, gid))
        roster = self._char_rows(mem)
        for x, r in zip(roster, mem):
            x["rank"] = rname.get(r["member_rank"], r["member_rank"])
            x["rank_id"] = r["member_rank"]
            x["last_seen"] = r["logout_time"] or None
            rank, val, size = rep_rank(r["standing"] or 0)
            x["guild_reputation"] = {"rank": rank, "value": val, "max": size}
        ach = self.q(db, "SELECT achievement, date FROM guild_achievement WHERE guildId = %s ORDER BY date DESC", (gid,))
        news = self.q(db, "SELECT EventType, PlayerGuid, Value, TimeStamp FROM guild_newslog WHERE guildid = %s "
                          "ORDER BY TimeStamp DESC LIMIT 100", (gid,))
        names = {r["guid"]: r["name"] for r in mem}
        nv = self._news_rows(realm, news)
        for x, n in zip(nv, news):
            x["character"] = names.get(n["PlayerGuid"])
        leader = names.get(gd["leaderguid"])
        return {"id": gid, "name": gd["name"], "level": gd["level"], "experience": gd["experience"],
                "leader": leader, "created": gd["createdate"], "motd": gd["motd"], "info": gd["info"],
                "members": len(roster), "ranks": [{"id": r["rid"], "name": r["rname"]} for r in ranks],
                "roster": roster,
                "perks": [{"level": lvl, **lk.spell(sid), "unlocked": lvl <= gd["level"]} for lvl, sid in lk.guild_perks],
                "achievements": [{"id": a["achievement"], "name": lk.achievements.get(a["achievement"], {}).get("name"),
                                  "points": lk.achievements.get(a["achievement"], {}).get("points", 0),
                                  "icon": lk.achievements.get(a["achievement"], {}).get("icon"), "date": a["date"]}
                                 for a in ach],
                "news": nv}

    # ---------------- Auction House ----------------
    def auctions(self, realm: str) -> list[dict]:
        """All current auctions (cached 60 s): each with item, house, seller and prices."""
        def load():
            lk = self.lk.ensure()
            r = self.realm(realm)
            rows = self.q(r.characters_db,
                          "SELECT a.id, a.auctioneerguid, a.itemowner, a.buyoutprice, a.time, a.lastbid, a.startbid, "
                          "a.buyguid, i.itemEntry, i.count, c.name AS seller, c.account FROM auctionhouse a "
                          "JOIN item_instance i ON i.guid = a.itemguid LEFT JOIN characters c ON c.guid = a.itemowner")
            houses = self._auctioneer_houses(realm, {x["auctioneerguid"] for x in rows}, lk)
            accts = self.account_names({x["account"] for x in rows if x["account"]})
            items = self.items(realm, {x["itemEntry"] for x in rows})
            out = []
            for x in rows:
                it = items.get(x["itemEntry"]) or {}
                seller_acct = accts.get(x["account"], "")
                out.append({"id": x["id"], "house": houses.get(x["auctioneerguid"], "neutral"), "item": x["itemEntry"],
                            "name": it.get("name"), "quality": it.get("quality"), "quality_id": it.get("quality_id", 0),
                            "item_level": it.get("item_level"), "required_level": it.get("required_level"),
                            "class": it.get("class"), "subclass": it.get("subclass"), "icon": it.get("icon"),
                            "count": x["count"], "bid": x["lastbid"] or x["startbid"], "has_bid": bool(x["buyguid"]),
                            "buyout": x["buyoutprice"] or None, "expires": x["time"],
                            "seller": x["seller"], "ahbot": seller_acct.upper().startswith("AHBOT"),
                            "bot_seller": self.is_bot_account(seller_acct)})
            return out
        return self.cached(("ah", realm), 60, load)

    def _auctioneer_houses(self, realm: str, guids, lk) -> dict[int, str]:
        out = {}
        g = [x for x in guids if x]
        for ch in _chunks(g):
            for r in self.q(self.realm(realm).world_db,
                            f"SELECT c.guid, t.faction_A FROM creature c JOIN creature_template t ON t.entry = c.id "
                            f"WHERE c.guid IN ({_in(ch)})", ch):
                out[r["guid"]] = lk.faction_team.get(r["faction_A"], "neutral")
        return out

    def usable(self, it: dict, class_id: int | None) -> bool:
        """Can this class use the item: its allowed classes, and weapon/armor proficiency (client data)."""
        if not class_id:
            return True
        ac = it.get("allowable_class") or -1
        if ac not in (-1, 0) and ac & 0x7FF and not ac & (1 << (class_id - 1)):
            return False
        if it.get("class") in (2, 4):
            if (it["class"], it.get("subclass")) in self.lk.ensure().proficiency.get(class_id, set()):
                return True
            return it["class"] == 4 and it.get("subclass") not in (1, 2, 3, 4, 6)  # cosmetic, relics...
        return True

    def ah_search(self, realm: str, text: str = "", house: str | None = None, quality: int | None = None,
                  item_class: int | None = None, subclass: int | None = None, min_level: int | None = None,
                  max_level: int | None = None, item: int | None = None, sort: str = "unit",
                  limit: int = 100, offset: int = 0, desc: bool = False, usable_class: int | None = None,
                  usable_level: int | None = None, pawn_ctx: tuple | None = None,
                  upgrades_only: bool = False) -> dict:
        lk = self.lk.ensure()
        rows = self.auctions(realm)
        t = text.lower().strip()
        res = [a for a in rows
               if (not t or t in (a["name"] or "").lower()) and (not house or a["house"] == house)
               and (quality is None or a["quality_id"] >= quality) and (item_class is None or a["class"] == item_class)
               and (subclass is None or a["subclass"] == subclass) and (item is None or a["item"] == item)
               and (min_level is None or (a["required_level"] or 0) >= min_level)
               and (max_level is None or (a["required_level"] or 0) <= max_level)]
        if usable_class:
            items = self.items(realm, {a["item"] for a in res})
            res = [a for a in res if self.usable(items.get(a["item"]) or {}, usable_class)
                   and (usable_level is None or (a["required_level"] or 0) <= usable_level)]
        if pawn_ctx:  # (gear by slot, weights): score every result against what's equipped
            gear, w, cls = pawn_ctx
            items = self.items(realm, {a["item"] for a in res})
            scored = []
            for a in res:
                it = items.get(a["item"]) or {}
                p = pawn.compare(it, gear, w, cls) if self.usable(it, cls) else None
                if upgrades_only and not (p and p["diff"] > 0):
                    continue
                scored.append({**a, "pawn": p})
            res = scored
        elif sort == "upgrade":
            sort = "unit"
        # like the in-game browse: click a column to sort, again to reverse; ties by name, then unit price
        BIG = 1 << 62
        unit = lambda a: (a["buyout"] or BIG) / max(1, a["count"])  # noqa: E731
        keys = {
            "rarity": lambda a: (-a["quality_id"], a["name"] or "", unit(a)),
            "name": lambda a: (a["name"] or "", unit(a)),
            "level": lambda a: (a["required_level"] or 0, a["name"] or "", unit(a)),
            "ilvl": lambda a: (a["item_level"] or 0, a["name"] or "", unit(a)),
            "time": lambda a: (a["expires"], unit(a)),
            "seller": lambda a: ((a["seller"] or "").lower(), a["name"] or "", unit(a)),
            "bid": lambda a: (a["bid"] or 0, a["name"] or ""),
            "buyout": lambda a: (a["buyout"] or BIG, a["name"] or ""),
            "unit": lambda a: (unit(a), a["name"] or ""),
            "count": lambda a: (a["count"], a["name"] or "", unit(a)),
            # biggest upgrade first by default; items that aren't gear go last
            "upgrade": lambda a: (not a.get("pawn"), -_upgrade_rank(a.get("pawn")), unit(a)),
        }
        key = keys.get(sort, keys["unit"])
        if desc and sort in ("buyout", "unit"):  # auctions without a buyout stay last either way
            has = sorted((a for a in res if a["buyout"]), key=key, reverse=True)
            res = has + sorted((a for a in res if not a["buyout"]), key=keys["name"])
        elif desc:  # reverse only the column; ties stay name A-Z, cheapest first
            res.sort(key=lambda a: (a["name"] or "", unit(a)))
            res.sort(key=lambda a: key(a)[0], reverse=True)
        else:
            res.sort(key=key)
        return {"total": len(res), "offset": offset, "auctions": res[offset:offset + max(1, min(limit, 500))],
                "houses": {h: sum(1 for a in rows if a["house"] == h) for h in ("alliance", "horde", "neutral")}}

    def ah_stats_now(self, realm: str) -> list[tuple]:
        """(item, house, listed, min unit buyout, median unit buyout) for the stats history."""
        per: dict[tuple, list] = {}
        for a in self.auctions(realm):
            per.setdefault((a["item"], a["house"]), []).append(a)
        out = []
        for (item, house), xs in per.items():
            units = [a["buyout"] / max(1, a["count"]) for a in xs if a["buyout"]]
            out.append((item, house, sum(a["count"] for a in xs), int(min(units)) if units else None,
                        int(statistics.median(units)) if units else None))
        return out

    # ---------------- calendar ----------------
    def calendar(self, realm: str, account: int | None, admin: bool) -> dict:
        db = self.realm(realm).characters_db
        evs = self.q(db, "SELECT e.*, c.name AS creator_name FROM calendar_events e LEFT JOIN characters c ON "
                         "c.guid = e.creator WHERE e.eventtime > UNIX_TIMESTAMP() - 7*86400 ORDER BY e.eventtime")
        inv = self.q(db, "SELECT i.event, i.invitee, i.status, i.mod_rank, c.name, c.account FROM calendar_invites i "
                         "LEFT JOIN characters c ON c.guid = i.invitee")
        by_ev: dict[int, list] = {}
        for i in inv:
            by_ev.setdefault(i["event"], []).append(i)
        mine = set()
        if not admin and account:
            mine = {r["guid"] for r in self.q(db, "SELECT guid FROM characters WHERE account = %s", (account,))}
        out = []
        lk = self.lk.ensure()
        for e in evs:
            invs = by_ev.get(e["id"], [])
            if not admin and e["creator"] not in mine and not any(i["invitee"] in mine for i in invs):
                continue
            out.append({"id": e["id"], "title": e["title"], "description": e["description"],
                        "type": CALENDAR_TYPES.get(e["type"], e["type"]), "time": e["eventtime"],
                        "creator": e["creator_name"],
                        "dungeon": e["dungeon"] if e["dungeon"] and e["dungeon"] != -1 else None,
                        "invites": [{"name": i["name"], "status": INVITE_STATUS.get(i["status"], i["status"]),
                                     "moderator": bool(i["mod_rank"])} for i in invs]})
        return {"count": len(out), "events": out}

    # ---------------- realm status ----------------
    def realm_counts(self, realm: str) -> dict:
        def load():
            rows = self.q(self.realm(realm).characters_db,
                          "SELECT account, COUNT(*) AS n FROM characters WHERE online = 1 GROUP BY account")
            names = self.account_names([r["account"] for r in rows])
            bots = sum(r["n"] for r in rows if self.is_bot_account(names.get(r["account"], "")))
            total = sum(r["n"] for r in rows)
            chars = self.q(self.realm(realm).characters_db, "SELECT COUNT(*) AS n FROM characters WHERE deleteDate IS NULL")
            up = self.q(self.cfg.auth_db, "SELECT starttime, uptime, maxplayers FROM uptime WHERE realmid = %s "
                                          "ORDER BY starttime DESC LIMIT 1", (self.realm(realm).id,))
            return {"online_players": total - bots, "online_bots": bots, "characters": chars[0]["n"],
                    "started": up[0]["starttime"] if up else None, "uptime_s": up[0]["uptime"] if up else None,
                    "max_players": up[0]["maxplayers"] if up else None}
        return self.cached(("realm", realm), 15, load)
