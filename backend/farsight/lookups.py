"""Names and game rules for the Armory, read from the client DBC/DB2 files the server already has
(~/skyfire/data/dbc and ../db2). Loaded once, lazily, in a worker thread (about 2 s, ~150 MB).

Field positions are the 5.4.8 ones (the fork's DBCfmt.h / DBCStructure.h, checked against the client
files). Nothing here is committed: the files are read at runtime.
"""
from __future__ import annotations

import logging
import re
import struct
import threading
from pathlib import Path

from .dbc import Dbc

log = logging.getLogger("farsight.lookups")

QUALITY = {0: "poor", 1: "common", 2: "uncommon", 3: "rare", 4: "epic", 5: "legendary", 6: "artifact",
           7: "heirloom"}
INVENTORY_TYPES = {0: "", 1: "Head", 2: "Neck", 3: "Shoulder", 4: "Shirt", 5: "Chest", 6: "Waist", 7: "Legs",
                   8: "Feet", 9: "Wrist", 10: "Hands", 11: "Finger", 12: "Trinket", 13: "One-Hand",
                   14: "Off Hand", 15: "Ranged", 16: "Back", 17: "Two-Hand", 18: "Bag", 19: "Tabard",
                   20: "Chest", 21: "Main Hand", 22: "Off Hand", 23: "Held In Off-hand", 24: "Ammo",
                   25: "Thrown", 26: "Ranged", 28: "Relic"}
EQUIP_SLOTS = ["head", "neck", "shoulder", "shirt", "chest", "waist", "legs", "feet", "wrist", "hands",
               "finger1", "finger2", "trinket1", "trinket2", "back", "main_hand", "off_hand", "ranged", "tabard"]
BONDING = {1: "Binds when picked up", 2: "Binds when equipped", 3: "Binds when used", 4: "Quest Item",
           5: "Quest Item", 7: "Binds to Battle.net account", 8: "Binds to Battle.net account"}
STATS = {0: "Mana", 1: "Health", 3: "Agility", 4: "Strength", 5: "Intellect", 6: "Spirit", 7: "Stamina",
         12: "Defense Rating", 13: "Dodge", 14: "Parry", 15: "Block", 16: "Hit (melee)", 17: "Hit (ranged)",
         18: "Hit (spell)", 19: "Crit (melee)", 20: "Crit (ranged)", 21: "Crit (spell)", 28: "Haste (melee)",
         29: "Haste (ranged)", 30: "Haste (spell)", 31: "Hit", 32: "Critical Strike", 35: "PvP Resilience",
         36: "Haste", 37: "Expertise", 38: "Attack Power", 39: "Ranged Attack Power", 41: "Spell Healing",
         42: "Spell Damage", 43: "Mana Regeneration", 44: "Armor Penetration", 45: "Spell Power",
         46: "Health Regen", 47: "Spell Penetration", 48: "Block Value", 49: "Mastery", 50: "Bonus Armor",
         51: "Fire Resistance", 52: "Frost Resistance", 53: "Holy Resistance", 54: "Shadow Resistance",
         55: "Nature Resistance", 56: "Arcane Resistance", 57: "PvP Power", 71: "Agility or Strength or Intellect",
         72: "Agility or Strength", 73: "Agility or Intellect", 74: "Strength or Intellect"}
PRIMARY_STATS = {3, 4, 5, 7, 71, 72, 73, 74}
SOCKET_COLORS = {1: "Meta", 2: "Red", 4: "Yellow", 8: "Blue", 14: "Prismatic", 16: "Cogwheel", 32: "Hydraulic"}
REP_RANKS = [(-42000, "Hated"), (-6000, "Hostile"), (-3000, "Unfriendly"), (0, "Neutral"), (3000, "Friendly"),
             (9000, "Honored"), (21000, "Revered"), (42000, "Exalted")]
GUILD_NEWS = {0: "guild_achievement", 1: "player_achievement", 2: "boss_kill", 3: "item_looted",
              4: "item_crafted", 5: "item_purchased", 6: "guild_level", 7: "guild_created", 8: "event"}
CALENDAR_TYPES = {0: "raid", 1: "dungeon", 2: "pvp", 3: "meeting", 4: "other", 5: "heroic"}
INVITE_STATUS = {0: "invited", 1: "accepted", 2: "declined", 3: "confirmed", 4: "out", 5: "standby",
                 6: "signed_up", 7: "not_signed_up", 8: "tentative"}
DIFFICULTY = {0: "normal", 1: "normal", 2: "heroic", 3: "10 normal", 4: "25 normal", 5: "10 heroic",
              6: "25 heroic", 7: "LFR", 8: "challenge", 9: "40", 11: "heroic scenario", 12: "scenario",
              14: "flex"}
# skill line -> (item class, subclass) it lets a class use
PROFICIENCY_SKILLS = {44: (2, 0), 172: (2, 1), 45: (2, 2), 46: (2, 3), 54: (2, 4), 160: (2, 5), 229: (2, 6),
                      43: (2, 7), 55: (2, 8), 136: (2, 10), 473: (2, 13), 173: (2, 15), 226: (2, 18),
                      228: (2, 19), 415: (4, 1), 414: (4, 2), 413: (4, 3), 293: (4, 4), 433: (4, 6)}
MOUNTED_AURA = 78
APPLY_AURA = 6
APPLY_GLYPH = 74


def rep_rank(total: int) -> tuple[str, int, int]:
    """(rank name, value inside the rank, rank size)."""
    edges = [-42000, -6000, -3000, 0, 3000, 9000, 21000, 42000, 43000]
    for i in range(len(edges) - 1):
        if total < edges[i + 1]:
            return REP_RANKS[i][1], total - edges[i], edges[i + 1] - edges[i]
    return "Exalted", 999, 1000


class Db2:
    """WDB2 / WCH2 (5.4.8 DB2) reader: same record layout as WDBC, a longer header and an optional index."""

    def __init__(self, path: Path):
        data = path.read_bytes()
        magic, n, fields, size, strsize, _hash, build, _ts = struct.unpack_from("<4s7I", data)
        if magic not in (b"WDB2", b"WCH2"):
            raise ValueError(f"{path.name}: not a DB2 file")
        off = 32
        if build > 12880:
            min_id, max_id, _locale, _copy = struct.unpack_from("<4I", data, off)
            off += 16
            if max_id:
                off += (max_id - min_id + 1) * 6
        self.n, self.fields, self.size = n, fields, size
        self._rec = data[off:off + n * size]
        self._str = data[off + n * size:off + n * size + strsize]

    rows = Dbc.rows
    string = Dbc.string


class Lookups:
    def __init__(self, dbc_dir: str, icons_dir: str | None = None):
        self.dir = Path(dbc_dir).expanduser()
        self.icons_dir = Path(icons_dir).expanduser() if icons_dir else None
        self.db2_dir = self.dir.parent / "db2"
        self._lock = threading.Lock()
        self.loaded = False
        self.error: str | None = None

    def ensure(self) -> "Lookups":
        if not self.loaded:
            with self._lock:
                if not self.loaded:
                    try:
                        self._load()
                    except Exception as e:  # noqa: BLE001
                        self.error = str(e)
                        log.exception("loading DBCs failed")
                    self.loaded = True
        return self

    def _dbc(self, name: str) -> Dbc | None:
        p = self.dir / f"{name}.dbc"
        if not p.is_file():
            log.warning("missing %s", p)
            return None
        return Dbc(p)

    def _load(self) -> None:
        s = self.dir
        log.info("loading Armory lookups from %s", s)
        # icons
        d = self._dbc("SpellIcon")
        self.spell_icons = {r[0]: d.string(r[1]).rsplit("\\", 1)[-1].lower() for r in d.rows()} if d else {}
        d = self._dbc("ItemDisplayInfo")
        self.display_icons = {r[0]: d.string(r[5]).lower() for r in d.rows() if r[5]} if d else {}
        # spells: name + icon (Spell.dbc field 24 -> SpellMisc, SpellMisc field 23 -> SpellIcon)
        misc_icon = {}
        d = self._dbc("SpellMisc")
        if d:
            misc_icon = {r[0]: r[23] for r in d.rows()}
        d = self._dbc("SpellClassOptions")
        family_of_opt = {r[0]: r[6] for r in d.rows()} if d else {}
        self.spells: dict[int, tuple[str, str, int]] = {}
        self.spell_family: dict[int, int] = {}
        d = self._dbc("Spell")
        if d:
            for r in d.rows():
                self.spells[r[0]] = (d.string(r[1]), d.string(r[3]), misc_icon.get(r[24], 0))
                if r[14] and family_of_opt.get(r[14]):
                    self.spell_family[r[0]] = family_of_opt[r[14]]
        # spell effects: mounts and glyph spells
        self.mount_spells: set[int] = set()
        self.glyph_spell: dict[int, int] = {}  # glyph property id -> teaching spell
        d = self._dbc("SpellEffect")
        if d:
            for r in d.rows():
                if r[2] == APPLY_AURA and r[4] == MOUNTED_AURA:
                    self.mount_spells.add(r[27])
                elif r[2] == APPLY_GLYPH and r[13]:
                    self.glyph_spell.setdefault(r[13], r[27])
        # classes, races, specs, talents, glyphs
        d = self._dbc("ChrClasses")
        self.classes = {r[0]: d.string(r[3]) for r in d.rows()} if d else {}
        d = self._dbc("ChrRaces")
        self.races = {r[0]: {"name": d.string(r[14]), "team": {0: "alliance", 1: "horde"}.get(r[13], "neutral")}
                      for r in d.rows()} if d else {}
        d = self._dbc("ChrSpecialization")
        self.specs = {}
        if d:
            for r in d.rows():
                self.specs[r[0]] = {"id": r[0], "class": r[2], "order": r[5], "pet": bool(r[6]),
                                    "name": d.string(r[11]), "description": d.string(r[12]),
                                    "icon": self.spell_icons.get(r[8], "")}
        d = self._dbc("Talent")
        self.talents = {}
        self.talent_by_spell = {}
        if d:
            for r in d.rows():
                t = {"id": r[0], "tier": r[2], "column": r[3], "spell": r[4], "class": r[8]}
                self.talents[r[0]] = t
                self.talent_by_spell[r[4]] = t
        # which specs have which spells (SpecializationSpells: 1 spec, 2 spell, 3 spell it replaces)
        self.spec_spells: dict[int, set[int]] = {}
        self.spec_removes: dict[int, set[int]] = {}
        d = self._dbc("SpecializationSpells")
        if d:
            for r in d.rows():
                self.spec_spells.setdefault(r[2], set()).add(r[1])
                if r[3]:
                    self.spec_removes.setdefault(r[3], set()).add(r[1])
        self._glyph_specs: dict[int, list[int] | None] = {}
        d = self._dbc("GlyphProperties")
        self.glyphs = {}
        if d:
            for r in d.rows():
                self.glyphs[r[0]] = {"id": r[0], "spell": r[1], "type": {0: "major", 1: "minor"}.get(r[2], "prime"),
                                     "icon": self.spell_icons.get(r[3], "")}
        # achievements
        d = self._dbc("Achievement_Category")
        self.ach_categories = {r[0]: {"id": r[0], "parent": r[1] if r[1] != 0xFFFFFFFF else None,
                                      "name": d.string(r[2]), "order": r[3]} for r in d.rows()} if d else {}
        d = self._dbc("Achievement")
        self.achievements = {}
        self.ach_by_tree = {}
        if d:
            for r in d.rows():
                a = {"id": r[0], "faction": {0: "horde", 1: "alliance"}.get(r[1]), "name": d.string(r[4]),
                     "description": d.string(r[5]), "category": r[6], "points": r[7], "flags": r[9],
                     "icon": self.spell_icons.get(r[10], ""), "reward": d.string(r[11]), "tree": r[14]}
                self.achievements[r[0]] = a
                if r[14]:
                    self.ach_by_tree[r[14]] = r[0]
        d = self._dbc("CriteriaTree")
        self.tree_parent, self.tree_by_criteria, self.tree_info = {}, {}, {}
        if d:
            for r in d.rows():
                self.tree_parent[r[0]] = r[5]
                self.tree_info[r[0]] = (r[1], r[2], d.string(r[7]))
                if r[1]:
                    self.tree_by_criteria.setdefault(r[1], []).append(r[0])
        # titles, factions, skills, currencies, encounters, auction houses, item classes
        d = self._dbc("CharTitles")
        self.titles = {r[4]: d.string(r[2]) for r in d.rows()} if d else {}
        d = self._dbc("Faction")
        self.factions = {}
        if d:
            for r in d.rows():
                self.factions[r[0]] = {"id": r[0], "name": d.string(r[23]), "parent": r[18],
                                       "race_mask": r[2:6], "class_mask": r[6:10], "base": r[10:14],
                                       "flags": r[14:18]}
        d = self._dbc("SkillLine")
        self.skills = {r[0]: {"id": r[0], "category": r[1], "name": d.string(r[2])} for r in d.rows()} if d else {}
        d = self._dbc("CurrencyTypes")
        self.currencies = {r[0]: {"id": r[0], "category": r[1], "name": d.string(r[2]),
                                  "icon": d.string(r[3]).lower()} for r in d.rows()} if d else {}
        d = self._dbc("DungeonEncounter")
        self.encounters = {}
        self.encounters_by_map: dict[tuple, list] = {}
        if d:
            for r in d.rows():
                e = {"id": r[0], "map": r[1], "difficulty": r[2], "index": r[4], "name": d.string(r[5])}
                self.encounters[r[0]] = e
                self.encounters_by_map.setdefault((r[1], r[2]), []).append(e)
        d = self._dbc("FactionTemplate")
        self.faction_team = {}
        if d:
            for r in d.rows():
                self.faction_team[r[0]] = "alliance" if r[3] & 2 else "horde" if r[3] & 4 else "neutral"
        d = self._dbc("ItemClass")
        self.item_classes = {r[0]: d.string(r[3]) for r in d.rows()} if d else {}
        d = self._dbc("ItemSubClass")
        self.item_subclasses = {(r[1], r[2]): d.string(r[11]) for r in d.rows()} if d else {}
        # weapon / armor proficiency per class, from SkillRaceClassInfo (skill line -> class mask)
        self.proficiency: dict[int, set] = {c: {(4, 0), (4, 1)} for c in range(1, 12)}  # misc + cloth: all
        d = self._dbc("SkillRaceClassInfo")
        if d:
            for r in d.rows():
                kind = PROFICIENCY_SKILLS.get(r[1])
                if not kind:
                    continue
                for c in range(1, 12):
                    if r[3] == 0xFFFFFFFF or r[3] & (1 << (c - 1)):
                        self.proficiency[c].add(kind)
        d = self._dbc("SpellItemEnchantment")
        self.enchants = {}
        if d:  # text like "+$k1 Agility": $k<n> / $i is the n-th effect amount
            for r in d.rows():
                txt = d.string(r[11])
                for n in range(3):
                    txt = txt.replace(f"$k{n + 1}", str(r[5 + n])).replace(f"$K{n + 1}", str(r[5 + n]))
                self.enchants[r[0]] = txt.replace("$i", str(r[5]))
        d = self._dbc("ItemReforge")
        self.reforges = {r[0]: (r[1], r[3]) for r in d.rows()} if d else {}
        d = self._dbc("ItemSet")
        self.item_sets = {r[0]: d.string(r[1]) for r in d.rows()} if d else {}
        d = self._dbc("GuildPerkSpells")
        self.guild_perks = sorted(((r[1], r[2]) for r in d.rows()), key=lambda x: x[0]) if d else []
        # battle pets (DB2)
        self.pet_species = {}
        p = self.db2_dir / "BattlePetSpecies.db2"
        try:
            d2 = Db2(p) if p.is_file() else None
        except ValueError as e:
            log.warning("%s", e)
            d2 = None
        if d2:
            for r in d2.rows():
                self.pet_species[r[0]] = {"id": r[0], "npc": r[1], "icon": r[2], "spell": r[3], "family": r[4],
                                          "flags": r[6]}
        log.info("lookups: %d spells, %d achievements, %d talents, %d glyphs, %d mounts, %d pet species",
                 len(self.spells), len(self.achievements), len(self.talents), len(self.glyphs),
                 len(self.mount_spells), len(self.pet_species))

    # ---------------- helpers ----------------
    def spell(self, sid: int) -> dict:
        s = self.spells.get(sid)
        return {"id": sid, "name": s[0] if s else None, "icon": self.spell_icons.get(s[2], "") if s else ""}

    def achievement_root(self, criteria_id: int) -> list[tuple[int, int, int]]:
        """(achievement, tree node, amount needed) for every achievement this criteria counts toward."""
        out = []
        for node in self.tree_by_criteria.get(criteria_id, []):
            amount = self.tree_info.get(node, (0, 0, ""))[1]
            cur, seen = node, 0
            while cur and seen < 20:
                if cur in self.ach_by_tree:
                    out.append((self.ach_by_tree[cur], node, amount))
                    break
                cur = self.tree_parent.get(cur, 0)
                seen += 1
        return out

    def base_reputation(self, faction: dict, race: int, cls: int) -> int:
        rbit, cbit = 1 << (race - 1), 1 << (cls - 1)
        for i in range(4):
            rm, cm = faction["race_mask"][i], faction["class_mask"][i]
            if (not rm and not cm) or (rm and not rm & rbit) or (cm and not cm & cbit):
                continue
            v = faction["base"][i]
            return v - (1 << 32) if v >= 1 << 31 else v
        return 0

    def class_talents(self, cls: int) -> list[dict]:
        out = []
        for t in self.talents.values():
            if t["class"] == cls:
                out.append({**t, **{k: v for k, v in self.spell(t["spell"]).items() if k != "id"},
                            "description": (self.spells.get(t["spell"]) or ("", "", 0))[1]})
        return sorted(out, key=lambda t: (t["tier"], t["column"]))

    def class_specs(self, cls: int) -> list[dict]:
        return sorted((s for s in self.specs.values() if s["class"] == cls and not s["pet"]),
                      key=lambda s: s["order"])

    FAMILY_CLASS = {3: 8, 4: 1, 5: 9, 6: 5, 7: 11, 8: 4, 9: 3, 10: 2, 11: 7, 15: 6, 53: 10}

    def glyph_class(self, gid: int) -> int | None:
        """Class of a glyph from its spell's class family (client data), not the item's subclass:
        the world DB has at least one glyph item in the wrong class (Glyph of Black Ice)."""
        g = self.glyphs.get(gid)
        return self.FAMILY_CLASS.get(self.spell_family.get(g["spell"], 0)) if g else None

    def glyph(self, gid: int) -> dict | None:
        g = self.glyphs.get(gid)
        if not g:
            return None
        s = self.spells.get(g["spell"]) or ("", "", 0)
        return {**g, "name": s[0], "description": s[1], "icon": self.glyph_icon(gid), "specs": self.glyph_specs(gid)}

    def glyph_specs(self, gid: int) -> list[int] | None:
        """The specs a glyph does something for, or None for all of the class's specs. From client data:
        the glyph is named after a spell only some specs have (SpecializationSpells), e.g. Glyph of
        Conflagrate -> Destruction; else its description names such a spell of two words or more.
        Spell-family masks and one-word names were tried and dropped: they marked glyphs like Polymorph,
        Ice Block or Power Word: Shield as one spec's."""
        if gid in self._glyph_specs:
            return self._glyph_specs[gid]
        out = None
        g = self.glyphs.get(gid)
        cls = self.glyph_class(gid)
        if g and cls:
            specs = {s for s, v in self.specs.items() if v["class"] == cls and not v["pet"]}
            fam = {v: k for k, v in self.FAMILY_CLASS.items()}.get(cls)
            by_name: dict[str, set[int]] = {}
            general: set[str] = set()
            for sp, f in self.spell_family.items():
                if f != fam:
                    continue
                n = (self.spells.get(sp) or ("",))[0].lower()
                if not n:
                    continue
                have = self.spec_spells.get(sp, set()) & specs
                if have:
                    by_name.setdefault(n, set()).update(have)
                elif not (self.spec_removes.get(sp, set()) & specs):
                    general.add(n)
            for sp, have in self.spec_spells.items():   # spec spells outside the class family (rare)
                n = (self.spells.get(sp) or ("",))[0].lower()
                if n and have & specs and self.spell_family.get(sp) != fam:
                    by_name.setdefault(n, set()).update(have & specs)
            name, desc = (self.spells.get(g["spell"]) or ("", "", 0))[:2]
            base = re.sub(r"^glyph of (the )?", "", name.lower())
            hit = by_name.get(base)
            if not hit:
                text = desc.lower()
                hit = set()
                for n, have in by_name.items():
                    if " " in n and n not in general and re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", text):
                        hit |= have
            if hit and hit != specs:
                out = sorted(hit, key=lambda s: self.specs[s]["order"])
        self._glyph_specs[gid] = out
        return out

    def glyph_icon(self, gid: int) -> str:
        """GlyphProperties' own icon is a spellbook rune texture (not in Interface/Icons), so use the
        glyph spell's icon, else the inscription icon glyph items have."""
        g = self.glyphs.get(gid) or {}
        icon = self.spell(g.get("spell", 0))["icon"]
        if icon and (not self.icons_dir or (self.icons_dir / f"{icon}.webp").is_file()):
            return icon
        return "inv_inscription_tradeskill01"
