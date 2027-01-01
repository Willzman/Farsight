"""Spell audit (DEV): cast a test character's damage and healing spells at the training dummy and compare
what they did with what the client's spell data says they should do.

For each spell with a damage or heal effect (direct or periodic) the character knows:
  - expected per hit or tick, from the client DBCs: the base value (gtSpellScaling x the effect's scaling
    coefficient with its variance, or base points + level points + dice) plus the effect's bonus
    coefficient x spell power (magic) or attack power (physical), at the character's level and with its
    saved stats (character_stats, saved by .save on DEV);
  - observed: each cast gets its own combat log capture (one hit per cast, so each value and its crit
    flag are exact); crits are left out of the ratio;
  - ratio = observed non-crit average / expected middle. Talents, mastery, spec passives and buffs raise
    damage, so ~1.0-1.6 is normal; below 0.8 or above 2.0 is flagged, and so is a cast that fails or
    does nothing. Weapon-based effects (and physical damage, which the dummy's armor lowers) are reported
    without a flag unless they do nothing;
  - cooldown: with a cooldown of 2 s or more in the client data, an immediate second cast must be refused.
Casts use .cheat power and .cheat casttime (no costs, instant casts), turned off again afterwards.
Formulas follow the server's SpellEffectInfo::CalcValue (SpellInfo.cpp), which follows the client data.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from .dbc import Dbc
from .store import now_ms

log = logging.getLogger("farsight.audit")

SCHOOL_DAMAGE, HEAL, APPLY_AURA = 2, 10, 6
PERIODIC_DAMAGE, PERIODIC_HEAL = 3, 8
PERIODIC_TRIGGER = (23, 226)             # SPELL_AURA_PERIODIC_TRIGGER_SPELL, _PERIODIC_DUMMY with a trigger spell
TARGET_UNIT_CASTER = 1
ADD_FLAT, ADD_PCT = 107, 108             # SPELL_AURA_ADD_FLAT_MODIFIER, SPELL_AURA_ADD_PCT_MODIFIER
MOD_DURATION, MOD_COOLDOWN, MOD_COST = 1, 11, 14     # SpellModOp
MOD_OPS = {MOD_DURATION: "duration", MOD_COOLDOWN: "cooldown", MOD_COST: "cost"}
# SPELL_AURA_416 (melee haste: Sanctity of Battle, Fighting Style) and SPELL_AURA_MOD_SPELL_COOLDOWN_BY_HASTE
# (spell haste): the cooldown of the spells they affect is shortened by haste (Player::AddSpellAndCategoryCooldowns)
HASTE_COOLDOWN_AURAS = {416: "melee haste", 347: "spell haste"}
ATTR5_HASTE_AFFECT_DURATION = 0x00002000   # haste shortens the tick period; the tick count is rounded
# spells that take more than their listed cost when more is there: Ferocious Bite up to 25 more energy, Light of
# Dawn, Word of Glory and Eternal Flame up to 3 holy power (tooltips: "consumes up to ...")
EXTRA_COST = {2944: 2, 22568: 25, 85222: 2, 85673: 2, 114163: 2}
WEAPON_EFFECTS = {17: "weapon_damage_noschool", 31: "weapon_percent_damage", 58: "weapon_damage",
                  121: "normalized_weapon_damage"}
ATTR0_PASSIVE = 0x40
ATTR2_AUTOREPEAT = 0x20
POWER_NAMES = {0: "mana", 1: "rage", 2: "focus", 3: "energy", 6: "runicpower", 7: "soulshards", 8: "eclipse",
               9: "holypower", 12: "chi", 13: "shadoworbs", 14: "embers", 15: "demonicfury", 16: "arcanecharges"}
# what one cost reading can be off by: regeneration between the cast and the reading (energy ~10/s, focus ~5/s)
COST_SLACK = {"energy": 6, "focus": 6}
MANA_SLACK = 0.003                       # of the mana pool (~900 of 300,000: regeneration before the reading)
COOLDOWN_PROBE_MAX_MS = 30000           # cooldowns up to this are probed for their end, not only their start
MAX_CLASSES = 12
# proc auras (SPELL_AURA_PROC_TRIGGER_SPELL, _PROC_TRIGGER_DAMAGE, _PROC_TRIGGER_SPELL_WITH_VALUE)
PROC_AURAS = {42: "trigger_spell", 43: "trigger_damage", 231: "trigger_spell_with_value"}
# the ProcFlags (SpellAuraOptions.ProcTypeMask) a hit of the audited spells can match, by damage class
PROC_DIRECT = {(0, False): 0x1000, (0, True): 0x400, (1, False): 0x10000, (1, True): 0x4000,
               (2, False): 0x10, (2, True): 0x10, (3, False): 0x100, (3, True): 0x100}
PROC_MAINHAND, PROC_OFFHAND = 0x400000, 0x800000
PROC_DONE_PERIODIC = 0x40000
PROC_EX_NORMAL_HIT, PROC_EX_CRITICAL_HIT = 0x1, 0x2
PROC_FLAG_P0 = 0.01                     # flagged when "never fired" had less than this chance
AUTO_SHOT = 75                           # hunters' ranged auto attack (an autorepeat spell)
AUTO_ATTACK_S = 45                       # auto attack phase of an audit: long enough for 15-30 swings
PROC_MELEE_AUTO, PROC_RANGED_AUTO = 0x4, 0x40
GCD_S = 1.6                              # wait out the global cooldown between casts
DRUID_FORMS = (768, 5487)               # Cat Form, Bear Form
MANA_CLASSES = {2, 5, 7, 8, 9, 10, 11}
NOT_TESTABLE = {"target_aurastate": "a target state (e.g. below 20% health)", "caster_aurastate": "a caster state or proc",
                "bad_targets": "another target (e.g. a friendly player)", "only_shapeshift": "a form",
                "not_shapeshift": "leaving a form", "requires_spell_focus": "an object nearby",
                "no_combo_points": "combo points", "only_stealthed": "stealth",
                "equipped_item_class": "another weapon type", "replaced": "its spec replacement",
                "not_behind": "standing behind the target", "no_power": "a resource .fstest power can't give"}   # spell power from intellect (Unit::SpellBaseDamageBonusDone)
STEALTH = {4: 1784, 11: 5215}             # Stealth, Prowl
DUMMY_SPAWN = 30886
LOW_HEALTH_PCT = 15                      # "target below 20%/35%" spells (Execute, Hammer of Wrath, Kill Shot)
# spells whose target needs an aura of the caster's first (target aura state): the spell cast before each try,
# on the same target (Swiftmend: Rejuvenation or Regrowth; Conflagrate: Immolate)
PREP_SPELL = {18562: 774, 17962: 348}
FRIEND_DUMMY_S = 150                     # .fstest dummy friend despawns after 180 s: summon a new one after this
DUMMY_ARMOR = 10419                      # Training Dummy 46647: level 85 warrior basearmor x Armor_mod 1
DUMMY_LEVEL = 85
SCHOOL_MASK_NORMAL = 1
# ItemDamage stores, as ObjectMgr's FillItemDamageFields picks them (inventory type, caster flag, subclass)
ITEM_DAMAGE_FILES = ("OneHand", "OneHandCaster", "TwoHand", "TwoHandCaster", "Ranged", "Thrown", "Wand")
NORMALIZED_SPEED = {"ranged": 2.8, "two_hand": 3.3, "dagger": 1.7, "one_hand": 2.4}                      # Stormwind level 85 training dummy, as the class tests
RANGED_SPOT = "go xyz -8716.6 366.5 101.0 0"
MELEE_SPOT = "go xyz -8722.3 362.3 101.0 0"


# DoTs that end before their duration by design, so fewer ticks are right: Seed of Corruption bursts on enough damage
BURSTS_EARLY = {27243, 114790}


class AuditError(Exception):
    pass


class SpellData:
    """The client DBC fields the audit needs, loaded once."""

    def __init__(self, dbc_dir: str):
        d = Path(dbc_dir).expanduser()
        f = Dbc.f
        s = Dbc(d / "Spell.dbc")
        # r[8]: the spell's attack power coefficient (Judgment 0.328, Execute 2.55, Thunder Clap 0.45; the core
        # doesn't load it: its DBCStructure calls it unk_f). With it, the effect coefficient is spell power
        self.spell = {r[0]: {"name": s.string(r[1]), "scaling": r[9], "categories": r[13], "class_opt": r[14],
                             "cooldowns": r[15], "levels": r[18], "misc": r[24], "ap_coef": f(r[8])} for r in s.rows()}
        self.effects: dict[int, list[dict]] = {}
        for r in Dbc(d / "SpellEffect.dbc").rows():
            if r[1]:   # other difficulties
                continue
            self.effects.setdefault(r[27], []).append({
                "id": r[0], "effect": r[2], "aura": r[4], "period": r[5], "bp": r[6] - (1 << 32) if r[6] >= 1 << 31 else r[6],
                "coef": f(r[7]), "per_combo": f(r[15]), "die": r[10] - (1 << 32) if r[10] >= 1 << 31 else r[10], "per_level": f(r[18]),
                "index": r[28], "mask": tuple(r[19:23]), "misc": _i(r[13]), "misc_b": _i(r[14]), "trigger": r[23],
                "target_a": r[25], "radius": r[16] or r[17]})
        self.eff_scaling = {r[5]: (f(r[1]), f(r[2]), f(r[3])) for r in Dbc(d / "SpellEffectScaling.dbc").rows()}
        self.scaling = {r[0]: {"cast_min": _i(r[1]), "cast_max": _i(r[2]), "cast_max_level": _i(r[3]),
                               "class": _i(r[4]), "coef_base": f(r[5]), "coef_level_base": _i(r[6]), "max_level": r[7]}
                        for r in Dbc(d / "SpellScaling.dbc").rows()}
        self.gt = [f(r[1]) for r in Dbc(d / "gtSpellScaling.dbc").rows()]
        self.categories = {r[0]: {"dmg_class": r[4]} for r in Dbc(d / "SpellCategories.dbc").rows()}
        self.cooldowns = {r[0]: {"category_ms": r[3], "ms": r[4], "gcd_ms": r[5]} for r in Dbc(d / "SpellCooldowns.dbc").rows()}
        self.levels = {r[0]: {"base": r[3], "max": r[4], "spell": r[5]} for r in Dbc(d / "SpellLevels.dbc").rows()}
        misc = list(Dbc(d / "SpellMisc.dbc").rows())
        self.misc_attr = {r[0]: r[3] for r in misc}
        self.misc_attr1 = {r[0]: r[4] for r in misc}
        self.misc_attr2 = {r[0]: r[5] for r in misc}
        self.misc_attr3 = {r[0]: r[6] for r in misc}
        self.misc_attr5 = {r[0]: r[8] for r in misc}
        # SpellClassOptions: spell family and class mask, which spell modifiers match against
        self.class_opt = {r[0]: (r[6], tuple(r[2:6])) for r in Dbc(d / "SpellClassOptions.dbc").rows()}
        # effects that change another spell's duration, cooldown or cost (SPELL_AURA_ADD_FLAT/PCT_MODIFIER),
        # or shorten its cooldown by haste (auras 416 and 347)
        self.modifiers = [dict(e, spell=sid) for sid, es in self.effects.items() for e in es
                          if e["effect"] == APPLY_AURA and (e["aura"] in (ADD_FLAT, ADD_PCT) and e["misc"] in MOD_OPS
                                                            or e["aura"] in HASTE_COOLDOWN_AURAS) and any(e["mask"])]
        self.school = {r[0]: r[25] for r in misc}
        self.duration_index = {r[0]: r[18] for r in misc}
        self.durations = {r[0]: (_i(r[1]), _i(r[2]), _i(r[3])) for r in Dbc(d / "SpellDuration.dbc").rows()}
        self.power: dict[int, list[dict]] = {}
        for r in Dbc(d / "SpellPower.dbc").rows():
            if r[2]:       # raid difficulty rows
                continue
            self.power.setdefault(r[1], []).append({"type": _i(r[3]), "cost": _i(r[4]), "per_level": r[5],
                                                    "pct": round(f(r[9]), 3), "form_spell": r[11]})
        # SpellAuraOptions: proc chance, ProcTypeMask, charges, internal cooldown, real-PPM id
        self.aura_opts = {}
        fp = d / "SpellAuraOptions.dbc"
        if fp.is_file():
            for r in Dbc(fp).rows():
                if not r[2]:
                    self.aura_opts[r[1]] = {"chance": r[4], "charges": r[5], "flags": r[6], "icd_ms": r[7],
                                            "rppm": r[8]}
        self.item_damage = {}
        for name in ITEM_DAMAGE_FILES:
            fp = d / f"ItemDamage{name}.dbc"
            if fp.is_file():
                self.item_damage[name] = {r[0]: [f(x) for x in r[1:8]] for r in Dbc(fp).rows()}

    def relevant(self, sid: int) -> list[dict]:
        out = []
        for e in self.effects.get(sid, []):
            if e["effect"] in (SCHOOL_DAMAGE, HEAL) or e["effect"] in WEAPON_EFFECTS or (
                    e["effect"] == APPLY_AURA and e["aura"] in (PERIODIC_DAMAGE, PERIODIC_HEAL)):
                out.append(e)
        return out

    def passive(self, sid: int) -> bool:
        sp = self.spell.get(sid)
        return bool(sp and self.misc_attr.get(sp["misc"], 0) & ATTR0_PASSIVE)

    def family(self, sid: int) -> tuple[int, tuple]:
        sp = self.spell.get(sid)
        return self.class_opt.get(sp["class_opt"], (0, (0, 0, 0, 0))) if sp else (0, (0, 0, 0, 0))

    def mods_for(self, sid: int, have: set[int]) -> list[dict]:
        """The duration, cooldown and cost modifiers (and haste cooldown auras) that the spells in `have` (the
        character's passives, talents and glyphs, and the auras on it) put on spell sid: same spell family and
        a class mask bit in common, as AuraEffect::IsAffectingSpell."""
        fam, mask = self.family(sid)
        if not fam:
            return []
        out = []
        for m in self.modifiers:
            if m["spell"] not in have or self.family(m["spell"])[0] != fam:
                continue
            if not any(a & b for a, b in zip(m["mask"], mask)):
                continue
            if m["aura"] in HASTE_COOLDOWN_AURAS:
                out.append({"spell": m["spell"], "name": self.spell[m["spell"]]["name"], "what": "cooldown",
                            "haste": HASTE_COOLDOWN_AURAS[m["aura"]]})
            else:
                out.append({"spell": m["spell"], "name": self.spell[m["spell"]]["name"], "what": MOD_OPS[m["misc"]],
                            "pct" if m["aura"] == ADD_PCT else "flat": m["bp"]})
        return out

    @staticmethod
    def apply_mods(value: float, mods: list[dict], what: str) -> float:
        """As Player::ApplySpellMod: (value + flat) x (1 + pct/100) for each percent modifier."""
        flat = sum(m.get("flat", 0) for m in mods if m["what"] == what)
        mul = 1.0
        for m in mods:
            if m["what"] == what and "pct" in m:
                mul *= 1 + m["pct"] / 100
        return max(0.0, (value + flat) * mul)

    def haste_ticks(self, sid: int) -> bool:
        """SPELL_ATTR5_HASTE_AFFECT_DURATION: haste shortens the tick period and the duration follows the ticks."""
        sp = self.spell.get(sid)
        return bool(sp and self.misc_attr5.get(sp["misc"], 0) & ATTR5_HASTE_AFFECT_DURATION)

    def is_area(self, sid: int) -> bool:
        """An effect hits everything within a radius (Frost Nova, Thunder Clap, Mind Sear's 49821)."""
        return any(e["radius"] for e in self.effects.get(sid, []))

    def triggered(self, sid: int) -> list[tuple[int, dict]]:
        """Damage effects of the spells this one triggers each tick (Hellfire -> Hellfire Effect 5857)."""
        out = []
        for e in self.effects.get(sid, []):
            if e["effect"] == APPLY_AURA and e["aura"] in PERIODIC_TRIGGER and e["trigger"] in self.spell:
                out += [(e["trigger"], t) for t in self.effects.get(e["trigger"], []) if t["effect"] == SCHOOL_DAMAGE]
        return out

    def proc_info(self, sid: int) -> dict | None:
        """A proc aura in the client data: its SpellAuraOptions (chance, ProcTypeMask, internal cooldown,
        real-PPM id) and the proc effects with the spell each triggers and the class mask of the spells that can
        set it off (EffectSpellClassMask; all zero = any spell)."""
        o = self.aura_opts.get(sid)
        if not o or not o["flags"]:
            return None
        effs = [e for e in self.effects.get(sid, []) if e["effect"] == APPLY_AURA and e["aura"] in PROC_AURAS]
        if not effs:
            return None
        trig = []
        for e in effs:
            t = sid if e["aura"] == 43 else e["trigger"]
            if t in self.spell:
                trig.append({"effect": e["index"], "aura": PROC_AURAS[e["aura"]], "trigger": t,
                             "trigger_name": self.spell[t]["name"], "mask": list(e["mask"]),
                             "observable": self.observable(t)})
        if not trig:
            return None
        return {"spell": sid, "name": self.spell[sid]["name"], "chance": o["chance"], "flags": o["flags"],
                "icd_ms": o["icd_ms"], "rppm": o["rppm"], "charges": o["charges"], "effects": trig}

    def observable(self, sid: int) -> bool:
        """Whether the headless client can see spell sid go off: it applies an aura (aura events) or deals
        damage or healing (combat log). Energize, dummy and script-only spells it can't see."""
        return any(e["effect"] == APPLY_AURA or e["effect"] in (SCHOOL_DAMAGE, HEAL) or e["effect"] in WEAPON_EFFECTS
                   for e in self.effects.get(sid, []))

    def autorepeat(self, sid: int) -> bool:
        """Auto Shot, Shoot, Throw: started and repeated by the client, no single cast to measure."""
        sp = self.spell.get(sid)
        return bool(sp and self.misc_attr2.get(sp["misc"], 0) & ATTR2_AUTOREPEAT)

    def duration_ms(self, sid: int, level: int) -> int:
        """Aura duration in the client data (SpellDuration: base + per level, up to max); -1 = until cancelled."""
        sp = self.spell.get(sid)
        d = self.durations.get(self.misc_duration(sp))
        if not d:
            return 0
        base, per_level, mx = d
        if base == -1:
            return -1
        v = base + per_level * level
        return min(v, mx) if mx > 0 else v

    def misc_duration(self, sp: dict | None) -> int:
        return self.duration_index.get(sp["misc"], 0) if sp else 0

    def costs(self, sid: int) -> list[dict]:
        """Power cost rows (SpellPower): power type, flat cost (rage and runic power in tenths), percent."""
        return [c for c in self.power.get(sid, []) if c["cost"] or c["pct"]]

    def dmg_class(self, sid: int) -> int:
        """SpellCategories damage class: 0 none, 1 magic, 2 melee, 3 ranged."""
        return (self.categories.get((self.spell.get(sid) or {}).get("categories")) or {}).get("dmg_class", 1)

    def offhand(self, sid: int) -> bool:
        """SPELL_ATTR3_REQ_OFFHAND: the spell hits with the off-hand weapon (Shiv)."""
        sp = self.spell.get(sid)
        return bool(sp and self.misc_attr3.get(sp["misc"], 0) & 0x01000000)

    def needs_combo(self, sid: int) -> bool:
        """SpellInfo::NeedsComboPoints: finishers (SPELL_ATTR1_REQ_COMBO_POINTS1/2)."""
        sp = self.spell.get(sid)
        return bool(sp and self.misc_attr1.get(sp["misc"], 0) & 0x00500000)

    def physical(self, sid: int) -> bool:
        sp = self.spell.get(sid)
        return bool(sp and self.school.get(sp["misc"], 0) == SCHOOL_MASK_NORMAL)

    @staticmethod
    def armor_factor(level: int) -> float:
        """Damage left after the dummy's armor, as Unit::CalcArmorReducedDamage (attacker level)."""
        lm = float(level)
        if lm > 85:
            lm = lm + 4.5 * (lm - 59) + 20 * (lm - 80) + 22 * (lm - 85)
        elif lm > 80:
            lm = lm + 4.5 * (lm - 59) + 20 * (lm - 80)
        elif lm > 59:
            lm = lm + 4.5 * (lm - 59)
        t = 0.1 * DUMMY_ARMOR / (8.5 * lm + 40)
        return 1 - min(max(t / (1 + t), 0.0), 0.75)

    def weapon_damage(self, item: dict) -> tuple[float, float]:
        """An item's weapon damage from its level and quality (ObjectMgr's FillItemDamageFields)."""
        inv, sub, caster = item["InventoryType"], item["subclass"], bool(item["FlagsExtra"] & 0x200)
        if inv == 17:
            store = "TwoHandCaster" if caster else "TwoHand"
        elif inv in (15, 25, 26):
            store = {19: "Wand", 16: "Thrown"}.get(sub, "Ranged" if sub in (2, 3, 18) else None)
        elif inv in (13, 21, 22):
            store = "OneHandCaster" if caster else "OneHand"
        else:
            return 0.0, 0.0
        row = (self.item_damage.get(store) or {}).get(item["ItemLevel"])
        if not row or item["Quality"] > 6:
            return 0.0, 0.0
        avg = row[item["Quality"]] * item["delay"] / 1000
        k = float(item["StatScalingFactor"] or 0)
        return (k * -0.5 + 1) * avg, float(int(avg * (k * 0.5 + 1) + 0.5))

    def weapon_expected(self, sid: int, weapon: dict, level: int, sp_power: float, ap: float) -> dict | None:
        """One hit of a weapon spell, as Spell::EffectWeaponDmg: the weapon roll + attack power / 14 x speed
        (the normalized speed with a normalized effect), with the fixed bonus and percent effects applied in
        effect order; then the dummy's armor for physical spells."""
        effs = sorted(self.effects.get(sid, []), key=lambda e: e["index"])
        if not weapon or not weapon.get("max"):
            return None
        normalized = any(e["effect"] == 121 for e in effs)
        speed = NORMALIZED_SPEED[weapon["kind"]] if normalized else weapon["delay"] / 1000
        lo, hi = weapon["min"] + ap / 14 * speed, weapon["max"] + ap / 14 * speed
        if weapon.get("hand") == "off":     # off-hand damage is halved (UNIT_MOD_DAMAGE_OFFHAND base 50%)
            lo, hi = lo * 0.5, hi * 0.5
        fixed = sum(sum(self.expected(sid, e, level, 0, 0, armor=False)["base"]) / 2 for e in effs if e["effect"] in (17, 58, 121))
        pct = 1.0
        for e in effs:
            if e["effect"] in (17, 58, 121):
                lo, hi = lo + fixed, hi + fixed
            elif e["effect"] == 31:
                v = sum(self.expected(sid, e, level, 0, 0, armor=False)["base"]) / 2
                lo, hi, pct = lo * v / 100, hi * v / 100, pct * v / 100
        arm = self.armor_factor(level) if self.physical(sid) else 1.0
        return {"min": round(lo * arm, 1), "max": round(hi * arm, 1), "coef": 0.0, "from": "weapon",
                "power": "attack power", "physical": self.physical(sid), "weapon_pct": round(pct, 3),
                "normalized": normalized, "armor": round(arm, 3), "base": [round(lo, 1), round(hi, 1)]}

    def expected(self, sid: int, e: dict, level: int, sp_power: float, ap: float, combo: int = 0,
                 armor: bool = True) -> dict:
        """Expected value of one hit/tick of effect e (no crit), as a range."""
        sp = self.spell[sid]
        sc = self.scaling.get(sp["scaling"])
        es = self.eff_scaling.get(e["id"])
        how = "base points"
        if sc and es and es[0]:
            cls = sc["class"]
            key_base = MAX_CLASSES - 2 - cls if cls <= -1 else cls - 1
            lvl = min(sc["max_level"], level) if sc["max_level"] else level
            idx = key_base * 100 + lvl - 1
            mult = self.gt[idx] if 0 <= idx < len(self.gt) else 0.0
            if sc["cast_max"] > 0 and sc["cast_max_level"] > level:
                mult *= (sc["cast_min"] + (level - 1) * (sc["cast_max"] - sc["cast_min"]) / (sc["cast_max_level"] - 1)) / sc["cast_max"]
            if sc["coef_level_base"] > level:
                mult *= (1 - sc["coef_base"]) * (level - 1) / (sc["coef_level_base"] - 1) + sc["coef_base"]
            mid = es[0] * mult + (es[2] * mult * combo if es[2] else e["per_combo"] * combo)
            delta = es[1] * es[0] * mult * 0.5 if es[1] else 0.0
            lo, hi = mid - delta, mid + delta
            how = "spell scaling"
        else:
            lv = self.levels.get(sp["levels"]) or {"base": 0, "max": 0, "spell": 0}
            L = level
            if lv["max"] and L > lv["max"]:
                L = lv["max"]
            elif L < lv["base"]:
                L = lv["base"]
            base = e["bp"] + int((L - lv["spell"]) * e["per_level"]) + int(e["per_combo"] * combo)
            die = e["die"]
            lo, hi = (base + 1, base + die) if die >= 1 else (base + die, base + 1) if die < 0 else (base, base)
        dmg_class = (self.categories.get(sp["categories"]) or {}).get("dmg_class", 1)
        apc = sp.get("ap_coef", 0.0)
        if apc > 0:
            # both: the effect coefficient on spell power ($SPH in the tooltips), the spell's own on attack power
            bonus, label = e["coef"] * sp_power + apc * ap, "spell power + attack power"
        else:
            power = ap if dmg_class in (2, 3) else sp_power
            bonus, label = e["coef"] * power, "attack power" if dmg_class in (2, 3) else "spell power"
        arm = self.armor_factor(level) if armor and self.physical(sid) else 1.0
        out = {"min": round((lo + bonus) * arm, 1), "max": round((hi + bonus) * arm, 1), "base": [round(lo, 1), round(hi, 1)],
               "coef": round(e["coef"], 4), "power": label,
               "from": how, "physical": dmg_class in (2, 3) or self.physical(sid)}
        if apc > 0:
            out["ap_coef"] = round(apc, 4)
        if arm != 1.0:
            out["armor"] = round(arm, 3)
        if combo:
            out["combo_points"] = combo
        return out

    def cooldown_ms(self, sid: int) -> int:
        c = self.cooldowns.get(self.spell.get(sid, {}).get("cooldowns"), {})
        return max(c.get("ms", 0), c.get("category_ms", 0))


def _i(v: int) -> int:
    return v - (1 << 32) if v >= 1 << 31 else v


class SpellAudit:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self.dir = Path(self.cfg.data_dir) / "audits"
        self._data: SpellData | None = None
        self.current: dict | None = None
        self.queue: list[int] = []     # audits waiting for the runner lock, oldest first
        self._close_interrupted()

    def _close_interrupted(self) -> None:
        """At startup: an audit still queued or running was cut off by a backend restart (it stayed "running")."""
        try:
            for p in self.dir.glob("*.json"):
                a = json.loads(p.read_text(encoding="utf-8"))
                if a.get("status") in ("queued", "running"):
                    a.update(status="interrupted", t_end=a.get("t_end") or now_ms(),
                             error="interrupted: the Farsight backend restarted; run it again")
                    p.write_text(json.dumps(a), encoding="utf-8")
        except Exception:  # noqa: BLE001
            log.exception("closing interrupted audits")

    @property
    def data(self) -> SpellData:
        if self._data is None:
            self._data = SpellData(self.cfg.dbc_dir)
        return self._data

    def list(self, limit: int = 30) -> list[dict]:
        out = []
        for p in sorted(self.dir.glob("*.json"), key=lambda p: -int(p.stem))[:limit]:
            try:
                a = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({k: a.get(k) for k in ("id", "character", "class", "spec", "level", "rev", "branch", "t_start",
                                              "t_end", "status", "summary")})
        return out

    def get(self, aid: int) -> dict:
        p = self.dir / f"{aid}.json"
        if not p.is_file():
            raise LookupError(f"no audit {aid}")
        return json.loads(p.read_text(encoding="utf-8"))

    def _write(self, a: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{a['id']}.json").write_text(json.dumps(a), encoding="utf-8")

    async def start(self, actor: str, realm: str, character: str, spells: list[int] | None = None,
                    casts: int = 3, wait: bool = False, spec: str | int | None = None) -> dict:
        rn = self.fs.runner
        rn._dev(realm)
        await asyncio.to_thread(lambda: self.data)   # load the DBCs (and fail early if they're missing)
        self.dir.mkdir(parents=True, exist_ok=True)
        aid = max([int(p.stem) for p in self.dir.glob("*.json")] or [0]) + 1
        rev, branch = rn._build(realm)
        a = {"id": aid, "character": character, "realm": realm, "actor": actor, "rev": rev, "branch": branch,
             "t_start": now_ms(), "status": "queued", "casts": max(1, min(int(casts), 5)), "spells": [],
             "spec_wanted": spec, "spells_only": bool(spells)}
        self._write(a)
        # queued: audits (and tests) take the runner lock one at a time, in the order they asked for it
        ahead = len(self.queue) + (1 if self.current else 0)
        self.queue.append(aid)
        task = asyncio.create_task(self._run(a, spells), name=f"audit-{aid}")
        if wait:
            await task
            return self.get(aid)
        return {"audit": aid, "status": "queued", "character": character, "spec": spec, "ahead": ahead}

    async def _run(self, a: dict, only: list[int] | None) -> None:
        rn, hc, realm = self.fs.runner, self.fs.headless, a["realm"]
        actor = f"audit:{a['actor']}"
        try:
            await rn.lock.acquire()
        finally:
            if a["id"] in self.queue:
                self.queue.remove(a["id"])
        try:
            self._proc_list = []
            self.current = a
            rn.current = {"run": None, "scenario": f"spell audit {a['id']}", "step": None, "t_start": now_ms()}
            a["status"] = "running"
            self._write(a)
            sid = None
            try:
                sid, s = await hc._gm_session(realm, actor, a["character"])
                w = s["world"]
                ch = w.character
                a.update({"class": ch.class_id, "level": ch.level})
                if a.get("spec_wanted") is not None:
                    a["spec"] = await self._set_spec(a, s, actor, a["spec_wanted"])
                await hc.gm(realm, actor, RANGED_SPOT, 0, a["character"], 3)
                await hc.gm(realm, actor, "save", 0, a["character"], 1.5)
                st = await asyncio.to_thread(
                    self.fs.names.query, self.cfg.realms[realm].characters_db,
                    "SELECT spellPower, attackPower, rangedAttackPower, intellect FROM character_stats WHERE guid = %s",
                    (ch.guid & 0xFFFFFFFF,))
                if not st:
                    raise AuditError("no saved stats (character_stats): set PlayerSave.Stats.MinLevel = 1 and "
                                     "PlayerSave.Stats.SaveOnlyOnLogout = 0 on DEV")
                # character_stats.spellPower is only the bonus from gear (GetBaseSpellPowerBonus); the server
                # adds intellect - 10 for classes with mana
                sp_power = float(st[0]["spellPower"]) + (max(0.0, float(st[0]["intellect"]) - 10)
                                                         if ch.class_id in MANA_CLASSES else 0.0)
                ap = float(st[0]["attackPower"])
                rap = float(st[0]["rangedAttackPower"])
                fp = self.fs.feeds[realm].players_by_name.get(a["character"].lower()) or {}
                a["stats"] = {"max_hp": fp.get("max_hp"), "spell_power": sp_power, "spell_power_gear": float(st[0]["spellPower"]),
                              "intellect": float(st[0]["intellect"]), "attack_power_base": ap, "ranged_attack_power_base": rap,
                              "note": "attack power is the saved base value (no buffs or multipliers)"}
                # live values from mod-farsight /v1/player (#9): what the server uses right now, with buffs,
                # auras, multipliers and "spell power from attack power" (Sword of Light); the saved ones above
                # stay as the fallback for a worldserver without /v1/player
                live = await hc.player_info(realm, ch.guid & 0xFFFFFFFF)
                if live is not None:
                    ls = live["stats"]
                    ap, rap = float(ls["attack_power"]), float(ls["ranged_attack_power"])
                    sp_power = float(max(ls["spell_power"].values() or [0]))
                    a["live_stats"] = ls
                    a["stats"].update({"spell_power": sp_power, "attack_power": ap, "ranged_attack_power": rap,
                                       "spell_healing": ls.get("spell_healing"),
                                       "note": "live values from the server (mod-farsight /v1/player)"})
                a["weapons"] = await self._weapons(realm, ch.guid & 0xFFFFFFFF)
                data = self.data
                fam = {v: k for k, v in self.fs.lookups.FAMILY_CLASS.items()}.get(ch.class_id)
                known = sorted(getattr(w, "known_spells", set()))
                todo = []
                for spid in (only or known):
                    if spid not in data.spell or data.passive(spid) or data.autorepeat(spid) or not data.relevant(spid):
                        continue
                    if not only and self.fs.lookups.spell_family.get(spid) != fam:
                        continue
                    todo.append(spid)
                a["planned"] = len(todo)
                self._proc_list = await self._procs(a, w, fam)
                for gm in ("cheat power on", "cheat casttime on", "combatstop"):
                    await hc.gm(realm, actor, gm, 0, a["character"], 1)
                for spid in todo:
                    rec = await self._audit_spell(a, sid, actor, spid, self._sp_for(a, spid, sp_power),
                                                  rap if data.dmg_class(spid) == 3 else ap)
                    a["spells"].append(rec)
                    self._write(a)
                if not only and a.get("auto_attack_s", AUTO_ATTACK_S) and a["weapons"].get("main"):
                    a["auto_attack"] = await self._auto_attack(a, sid, actor)
                    self._write(a)
                a["procs"] = self._proc_report(a)
                a["status"] = "done"
            except Exception as e:  # noqa: BLE001
                log.exception("audit %s", a["id"])
                a["status"], a["error"] = "error", f"{type(e).__name__}: {e}"
            finally:
                for gm in ("cheat power off", "cheat casttime off", "cooldown"):
                    try:
                        await hc.gm(realm, actor, gm, 0, a["character"], 1)
                    except Exception:  # noqa: BLE001
                        pass
                a["t_end"] = now_ms()
                flags = [s for s in a["spells"] if s.get("flag")]
                a["summary"] = {"spells": len(a["spells"]), "flagged": len(flags),
                                "ok": sum(1 for s in a["spells"] if s.get("verdict") == "ok"),
                                "flags": {s["spell"]: s["flag"] for s in flags}}
                if a.get("procs"):
                    pf = [p for p in a["procs"] if p.get("flag")]
                    a["summary"]["procs"] = {"checked": len(a["procs"]), "flagged": len(pf),
                                             "fired": sum(1 for p in a["procs"] if p["verdict"] == "fired"),
                                             "flags": {p["spell"]: p["flag"] for p in pf}}
                self._write(a)
                self.current = None
                rn.current = None
        finally:
            rn.lock.release()

    async def _weapons(self, realm: str, guid: int) -> dict:
        """The character's main and off hand weapons with their damage, from the item level (as the server)."""
        rc, data = self.cfg.realms[realm], self.data
        rows = await asyncio.to_thread(self.fs.names.query, rc.characters_db,
                                       "SELECT ci.slot, ii.itemEntry FROM character_inventory ci JOIN item_instance ii "
                                       "ON ii.guid = ci.item WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot IN (15, 16)",
                                       (guid,))
        out = {}
        for r in rows:
            it = await asyncio.to_thread(self.fs.names.query, rc.world_db,
                                         "SELECT entry, name, class, subclass, Quality, ItemLevel, InventoryType, FlagsExtra, "
                                         "delay, StatScalingFactor FROM item_template WHERE entry = %s", (r["itemEntry"],))
            if not it or it[0]["class"] != 2:
                continue
            it = it[0]
            lo, hi = data.weapon_damage(it)
            sub, inv = it["subclass"], it["InventoryType"]
            kind = ("ranged" if inv in (15, 25, 26) else "two_hand" if inv == 17 else
                    "dagger" if sub == 15 else "one_hand")
            out["main" if r["slot"] == 15 else "off"] = {
                "item": it["entry"], "name": it["name"], "item_level": it["ItemLevel"], "kind": kind,
                "delay": it["delay"], "min": round(lo, 1), "max": round(hi, 1)}
        return out

    def _spec(self, class_id: int, want: str | int) -> dict:
        """A spec of the class by tab index (0-3), ChrSpecialization id or name."""
        specs = sorted((x for x in self.fs.lookups.specs.values() if x["class"] == class_id and not x["pet"]),
                       key=lambda x: x["order"])
        w = str(want).strip().lower()
        for tab, x in enumerate(specs):
            if w in (str(tab), str(x["id"]), x["name"].lower()):
                return {"id": x["id"], "name": x["name"], "tab": tab}
        raise AuditError(f"no spec {want!r} for class {class_id}: " + ", ".join(
            f"{t} {x['name']} ({x['id']})" for t, x in enumerate(specs)))

    async def _set_spec(self, a: dict, s: dict, actor: str, want: str | int) -> dict:
        """Give the character the spec: .reset talents (clears talents and spec, removes its spells), then
        choose it as a player does (CMSG_SET_PRIMARY_TALENT_TREE); the server teaches its spells."""
        from farsight_client import actions
        w = s["world"]
        sp = self._spec(w.character.class_id, want)
        await self.fs.headless.gm(a["realm"], actor, "reset talents", 0, a["character"], 2)
        await actions.set_spec(w, sp["tab"])
        await asyncio.sleep(3)
        return sp

    def _sp_for(self, a: dict, spid: int, default: float) -> float:
        """The live spell power this spell scales with: healing power for heals, else the spell's school's
        (the first school in its mask). The saved value when there are no live stats."""
        ls = a.get("live_stats")
        if not ls:
            return default
        data = self.data
        effs = data.relevant(spid)
        if effs and all(e["effect"] == HEAL or e["aura"] == PERIODIC_HEAL for e in effs):
            return float(ls.get("spell_healing") or default)
        sp = data.spell.get(spid)
        mask = data.school.get(sp["misc"], 0) if sp else 0
        names = ["physical", "holy", "fire", "nature", "frost", "shadow", "arcane"]
        for i in range(1, 7):
            if mask & (1 << i):
                return float(ls["spell_power"].get(names[i], default))
        return default

    async def _audit_spell(self, a: dict, sid: int, actor: str, spid: int, sp_power: float, ap: float) -> dict:
        hc, realm, data = self.fs.headless, a["realm"], self.data
        effs = data.relevant(spid)
        heal = all(e["effect"] == HEAL or e["aura"] == PERIODIC_HEAL for e in effs)
        periodic = any(e["effect"] == APPLY_AURA for e in effs)
        weapon = any(e["effect"] in WEAPON_EFFECTS for e in effs)
        combo = 5 if data.needs_combo(spid) else 0
        # damage a spell does to its caster (Hellfire burns the warlock too) isn't what is measured at the dummy
        exp = [dict(data.expected(spid, e, a["level"], sp_power, ap, combo), effect=e["index"],
                    kind="periodic" if e["effect"] == APPLY_AURA else "direct") for e in effs
               if e["effect"] not in WEAPON_EFFECTS
               and not (e["target_a"] == TARGET_UNIT_CASTER and e["effect"] != HEAL and e["aura"] != PERIODIC_HEAL)]
        # what a channel or aura triggers each tick (Hellfire -> 5857) hits the dummy under the triggered spell's id
        exp += [dict(data.expected(tid, t, a["level"], sp_power, ap, combo), effect=t["index"], kind="direct",
                     spell=tid) for tid, t in data.triggered(spid)]
        if weapon:
            # weapon attacks: ranged spells use the ranged weapon (in the main hand slot in 5.4.8)
            hand = "off" if data.offhand(spid) else "main"
            wpn = (a.get("weapons") or {}).get(hand)
            wexp = data.weapon_expected(spid, dict(wpn, hand=hand) if wpn else None, a["level"], sp_power, ap)
            if wexp:
                exp.append(dict(wexp, effect=min(e["index"] for e in effs if e["effect"] in WEAPON_EFFECTS),
                                kind="direct"))
        # the server uses the world DB's spell_bonus_data coefficient when it has a row (>= 0) instead of the
        # client's: work out that value too, so a difference is reported as data, not as a server bug
        try:
            row = await asyncio.to_thread(
                self.fs.names.query, self.cfg.realms[realm].world_db,
                "SELECT direct_bonus, dot_bonus, ap_bonus, ap_dot_bonus FROM spell_bonus_data WHERE entry = %s", (spid,))
        except Exception:  # noqa: BLE001
            row = []
        if row:
            r0 = row[0]
            for e in exp:
                c = float(r0["dot_bonus"] if e["kind"] == "periodic" else r0["direct_bonus"])
                apc = float(r0["ap_dot_bonus"] if e["kind"] == "periodic" else r0["ap_bonus"])
                if (c >= 0 or apc > 0) and e.get("from") != "weapon" and "spell" not in e:
                    # an attack power coefficient replaces the client's for physical spells (their coef is AP)
                    if "ap_coef" in e:
                        # the client has both; the server only knows the row's AP share (it ignores Spell.dbc's)
                        add = ((c if c >= 0 else e["coef"]) - e["coef"]) * sp_power + (max(apc, 0) - e["ap_coef"]) * ap
                        add *= e.get("armor", 1.0)
                    elif e["physical"]:
                        add = ((apc if apc >= 0 else e["coef"]) - e["coef"]) * ap * e.get("armor", 1.0)
                    else:
                        add = ((c if c >= 0 else e["coef"]) - e["coef"]) * sp_power + max(apc, 0) * ap
                    e["server_coef"] = round(c if c >= 0 else e["coef"], 4)
                    if apc > 0:
                        e["server_ap_coef"] = round(apc, 4)
                    e["server_min"], e["server_max"] = round(e["min"] + add, 1), round(e["max"] + add, 1)
        try:
            scripted = bool(await asyncio.to_thread(
                self.fs.names.query, self.cfg.realms[realm].world_db,
                "SELECT ScriptName FROM spell_script_names WHERE spell_id IN (%s, %s)", (spid, -spid)))
        except Exception:  # noqa: BLE001
            scripted = False
        w = hc._acting(sid)["world"]
        # the character's talents, glyphs and passives (and the auras on it) that change this spell's duration,
        # cooldown or cost: the expected values follow them, and the record lists them
        mods = data.mods_for(spid, self._have(w))
        cd_client = data.cooldown_ms(spid)
        rec = {"spell": spid, "name": data.spell[spid]["name"], "heal": heal, "periodic": periodic,
               "max_hp": (a.get("stats") or {}).get("max_hp"), "scripted": scripted,
               "weapon": weapon, "expected": exp, "casts": [],
               "cooldown_ms": round(data.apply_mods(cd_client, mods, "cooldown")) if cd_client else 0}
        if mods:
            rec["mods"] = mods
        if rec["cooldown_ms"] != cd_client:
            rec["cooldown_client_ms"] = cd_client
        if any(m.get("haste") for m in mods):
            rec["cooldown_haste"] = next(m["haste"] for m in mods if m.get("haste"))
        if combo:
            rec["needs_combo"] = True
        if data.is_area(spid):
            rec["area"] = True
        if data.triggered(spid):
            # what it triggers hits around the caster (Hellfire: 10 yards): stand next to the dummy
            await hc.gm(realm, actor, MELEE_SPOT, 0, a["character"], 2)
        ev0 = w.event_count
        self._ev0 = ev0
        dur = data.duration_ms(spid, a["level"])
        if dur > 0 and any(m["what"] == "duration" for m in mods):
            rec["duration_client_ms"] = dur
            dur = round(data.apply_mods(dur, mods, "duration"))
        rec["duration_ms"] = dur
        for i in range(a["casts"]):
            await hc.gm(realm, actor, "cooldown", 0, a["character"], GCD_S)
            await self.fs.combat.start(realm, [a["character"]])
            full, res = False, {}
            try:
                res = await self._cast(a, sid, actor, spid, heal, rec)
                # the last cast of a periodic spell waits out its whole duration, to count the ticks
                full = periodic and i == a["casts"] - 1 and res.get("ok") and 0 < dur <= 25000
                await asyncio.sleep(dur / 1000 + 1.5 if full else 7 if periodic else 2.5)
            finally:
                summ = await self.fs.combat.stop(realm)
            me = (summ.get("characters") or [{}])[0]
            lines = [x for x in me.get("spells", []) if not x["pet"]]
            c = {"result": res.get("result"), "ok": res.get("ok")}
            if res.get("cast_as") and res["cast_as"] != spid:
                c["cast_as"] = res["cast_as"]
            for x in lines:
                c.setdefault("lines", []).append({k: x[k] for k in ("spell", "kind", "count", "hits", "crits", "amount",
                                                                      "over", "periodic", "max", "misses")})
            if full:
                c["full_duration"] = True
            rec["casts"].append(c)
            if not res.get("ok"):
                break
        self._check_aura_and_ticks(rec, w, ev0, data, spid)
        self._proc_seen(rec, w, ev0, spid)
        # cooldown: an immediate second cast must be refused when the client data has a cooldown >= 2 s
        if rec["cooldown_ms"] >= 2000 and rec["casts"] and rec["casts"][0]["ok"]:
            await hc.gm(realm, actor, "cooldown", 0, a["character"], GCD_S)
            w = hc._acting(sid)["world"]
            dummy = 0 if heal else (await asyncio.to_thread(hc._npc, realm, w, DUMMY_SPAWN, None))[0]
            # fill first (.cheat power takes no cost, so it lasts both casts): nothing may run between them, or
            # a short cooldown is over before the second cast
            await self._fill(a, actor, dummy, combo=bool(rec.get("needs_combo")))
            await self._prep(a, sid, actor, rec, dummy)
            r1 = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=3)
            t_r1 = time.monotonic()
            await asyncio.sleep(GCD_S)     # past the global cooldown: a refusal now is the spell's own cooldown
            r2 = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=3)
            rec["cooldown_check"] = {"first": r1.get("result"), "second": r2.get("result"),
                                     "ok": bool(r1.get("ok")) and not r2.get("ok")}
            if rec["cooldown_check"]["ok"] and rec["cooldown_ms"] <= COOLDOWN_PROBE_MAX_MS:
                await self._probe_cooldown(a, sid, actor, spid, heal, rec, t_r1)
        if rec["casts"] and rec["casts"][0]["ok"] and data.costs(spid):
            await self._check_cost(a, sid, actor, spid, heal, rec)
        self._verdict(rec)
        await asyncio.sleep(GCD_S)
        return rec

    async def _auto_attack(self, a: dict, sid: int, actor: str) -> dict:
        """Auto attack the dummy for a while (melee next to it; hunters Auto Shot from range) with the combat log
        on, so the procs that fire on white hits (The Art of War, Sudden Death, Maelstrom Weapon, ...) get their
        chances. Recorded like an audited spell (spell 0 melee, 75 Auto Shot), for the proc report only."""
        hc, realm = self.fs.headless, a["realm"]
        ranged = a["weapons"]["main"]["kind"] == "ranged"
        spid = AUTO_SHOT if ranged else 0
        secs = int(a.get("auto_attack_s", AUTO_ATTACK_S))
        rec = {"spell": spid, "name": "Auto Shot" if ranged else "Auto attack", "heal": False, "casts": [],
               "seconds": secs}
        await hc.gm(realm, actor, "combatstop", 0, a["character"], 0.5)
        await hc.gm(realm, actor, RANGED_SPOT if ranged else MELEE_SPOT, 0, a["character"], 2)
        w = hc._acting(sid)["world"]
        ev0 = w.event_count
        await self.fs.combat.start(realm, [a["character"]])
        res: dict = {}
        try:
            if ranged:
                res = await hc.cast(sid, actor, AUTO_SHOT, DUMMY_SPAWN, False, face=True, wait=3)
            else:
                res = {**await hc.attack(sid, actor, DUMMY_SPAWN), "ok": True}
            await asyncio.sleep(secs)
        finally:
            try:
                await hc.attack(sid, actor, stop=True)
                await hc.gm(realm, actor, "combatstop", 0, a["character"], 0.5)
            finally:
                summ = await self.fs.combat.stop(realm)
        me = (summ.get("characters") or [{}])[0]
        c = {"result": res.get("result") or res.get("attack"), "ok": bool(res.get("ok"))}
        for x in me.get("spells", []):
            if not x["pet"]:
                c.setdefault("lines", []).append({k: x[k] for k in ("spell", "kind", "count", "hits", "crits", "amount",
                                                                      "over", "periodic", "max", "misses")})
        rec["casts"].append(c)
        swings = sum(x["hits"] + sum((x.get("misses") or {}).values()) if isinstance(x.get("misses"), dict)
                     else x["hits"] for x in c.get("lines", []) if x["spell"] == spid)
        rec["swings"] = swings
        if not swings:
            rec["note"] = "no white hits in the combat log: the dummy was not attacked"
        self._proc_seen(rec, w, ev0, spid)
        return rec

    async def _procs(self, a: dict, w, fam: int | None) -> list[dict]:
        """The class's proc auras on the character now (talents, spec and class passives, glyphs, buffs), from the
        client data, with the world DB's spell_proc_event row when it has one (the server uses that instead)."""
        data, out = self.data, []
        for sid in sorted(self._have(w)):
            p = data.proc_info(sid)
            if not p or (fam is not None and data.family(sid)[0] != fam):
                continue
            try:
                row = await asyncio.to_thread(
                    self.fs.names.query, self.cfg.realms[a["realm"]].world_db,
                    "SELECT SchoolMask, SpellFamilyName fam, SpellFamilyMask0 m0, SpellFamilyMask1 m1, SpellFamilyMask2 m2, "
                    "SpellFamilyMask3 m3, procFlags, procEx, ppmRate, CustomChance, Cooldown FROM spell_proc_event "
                    "WHERE entry = %s", (sid,))
            except Exception:  # noqa: BLE001
                row = []
            if row:
                r = row[0]
                srv = {"school": int(r["SchoolMask"]), "family": int(r["fam"]), "mask": [int(r["m0"]), int(r["m1"]), int(r["m2"]), int(r["m3"])],
                       "flags": int(r["procFlags"]), "proc_ex": int(r["procEx"]), "ppm": float(r["ppmRate"]),
                       "chance": float(r["CustomChance"]), "cooldown_s": int(r["Cooldown"])}
                p["server"] = {k: v for k, v in srv.items() if v and (k != "mask" or any(v))}
            out.append(p)
        return out

    def _proc_chances(self, p: dict, spid: int, rec: dict) -> int:
        """How many times the audited casts of spid could set proc p off: its hits whose kind is in the proc
        flags (direct hits by damage class, periodic ticks), only crits when the server's procEx wants crits, and
        none when the proc's class mask leaves the spell out."""
        data = self.data
        srv = p.get("server") or {}
        flags = srv.get("flags") or p["flags"]
        ex = srv.get("proc_ex", 0)
        crit_only = bool(ex & PROC_EX_CRITICAL_HIT) and not ex & PROC_EX_NORMAL_HIT
        if spid == 0 or (spid == AUTO_SHOT and rec.get("seconds")):
            # white hits: no spell family, so any class mask leaves them out; physical school
            if srv.get("mask") or any(any(e["mask"]) for e in p["effects"]):
                return 0
            if srv.get("school") and not srv["school"] & 1:
                return 0
            want = (PROC_MELEE_AUTO | PROC_MAINHAND) if spid == 0 else PROC_RANGED_AUTO
            if not flags & want:
                return 0
            return sum((x["crits"] if crit_only else x["hits"]) for c in rec["casts"] for x in c.get("lines", [])
                       if x["spell"] == spid and not x["periodic"])
        sfam, smask = data.family(spid)
        pfam = data.family(p["spell"])[0]

        def allowed(mask: list, fam: int) -> bool:
            return not any(mask) or (sfam == fam and any(x & y for x, y in zip(mask, smask)))

        if srv.get("mask"):
            if not allowed(srv["mask"], srv.get("family") or pfam):
                return 0
        elif not any(allowed(e["mask"], pfam) for e in p["effects"]):
            return 0
        if srv.get("school"):
            sp = data.spell.get(spid)
            if not (data.school.get(sp["misc"], 0) if sp else 0) & srv["school"]:
                return 0
        dc = data.dmg_class(spid)
        direct_ok = bool(flags & PROC_DIRECT.get((dc, bool(rec["heal"])), 0)) or (
            dc == 2 and bool(flags & (PROC_OFFHAND if data.offhand(spid) else PROC_MAINHAND)))
        periodic_ok = bool(flags & PROC_DONE_PERIODIC)
        n = 0
        for c in rec["casts"]:
            for x in c.get("lines", []):
                if x["spell"] != spid:
                    continue
                direct, ticks = max(0, x["hits"] - x["periodic"]), x["periodic"]
                if crit_only:
                    n += x["crits"] if (direct and direct_ok) or (ticks and periodic_ok) else 0
                else:
                    n += (direct if direct_ok else 0) + (ticks if periodic_ok else 0)
        return n

    def _proc_seen(self, rec: dict, w, ev0: int, spid: int) -> None:
        """For each proc aura: the chances this spell's casts gave it, and how often what it triggers was seen
        (an aura the character applied, or a combat-log line of the triggered spell)."""
        procs = getattr(self, "_proc_list", None) or []
        if not procs:
            return
        me = w.character.guid
        applied: dict[int, int] = {}
        for e in w.events_since(ev0):
            if e.kind == "aura_applied" and e.data.get("caster") == me:
                applied[e.data.get("spell")] = applied.get(e.data.get("spell"), 0) + 1
        lines: dict[int, int] = {}
        for c in rec["casts"]:
            for x in c.get("lines", []):
                lines[x["spell"]] = lines.get(x["spell"], 0) + x["count"]
        out = {}
        for p in procs:
            trig = {e["trigger"] for e in p["effects"] if e["observable"] and e["trigger"] != spid}
            n = self._proc_chances(p, spid, rec)
            k = sum(applied.get(t, 0) + lines.get(t, 0) for t in trig)
            if n or k:
                out[str(p["spell"])] = {"chances": n, "fired": k}
        if out:
            rec["procs"] = out

    def _proc_report(self, a: dict) -> list[dict]:
        """One verdict per proc aura over the whole audit. Flagged only when it never fired although, with its
        chance and the chances it got, that had less than a 1% likelihood; procs by (real) procs per minute,
        procs whose triggered spell the client can't see, and procs with no chance are reported, not flagged."""
        out = []
        for p in getattr(self, "_proc_list", None) or []:
            key = str(p["spell"])
            recs = a["spells"] + ([a["auto_attack"]] if a.get("auto_attack") else [])
            per = [(s["spell"], s["procs"][key]) for s in recs if key in (s.get("procs") or {})]
            chances = sum(x["chances"] for _, x in per)
            fired = sum(x["fired"] for _, x in per)
            srv = p.get("server") or {}
            chance = srv.get("chance") or p["chance"]
            icd = srv.get("cooldown_s", 0) * 1000 or p["icd_ms"]
            # with an internal cooldown, at most one chance per audited spell (each spell takes longer than it)
            eff = sum(min(x["chances"], 1) if icd else x["chances"] for _, x in per)
            r = {**p, "chances": chances, "fired": fired, "by_spell": {str(sid): x for sid, x in per}}
            if not any(e["observable"] for e in p["effects"]):
                r["verdict"], r["note"] = "not_observable", "what it triggers (energize, dummy, script) isn't seen by the client"
            elif fired:
                r["verdict"] = "fired"
            elif not chances:
                r["verdict"] = "no_chance"
            elif p["rppm"] or srv.get("ppm"):
                r["verdict"], r["note"] = "ppm", "procs per minute: not compared"
            elif chance <= 0:
                r["verdict"], r["note"] = "no_chance", "proc chance 0"
            else:
                p0 = (1 - min(chance, 100) / 100) ** eff
                r["p_none"] = round(p0, 4)
                # with no class mask in the client data or the server row, the core often limits the proc to some
                # spells itself (a SpellIconID check in Unit's proc code: Improved Counterspell only from
                # Counterspell), which the data doesn't show: reported, not flagged
                restricted = bool(srv.get("mask")) or any(any(e["mask"]) for e in p["effects"])
                if p0 < PROC_FLAG_P0 and not restricted:
                    r["verdict"], r["note"] = "not_seen", ("no class mask in the data: the core may limit it to "
                                                           "some spells (check its proc code)")
                elif p0 < PROC_FLAG_P0:
                    r["verdict"] = "missing"
                    r["flag"] = (f"{p['name']} ({p['spell']}) never fired in {chances} chances "
                                 f"({chance:g}% each" + (f", {icd / 1000:g} s cooldown" if icd else "")
                                 + f"; {p0:.1%} likely)")
                else:
                    r["verdict"] = "not_seen"
            out.append(r)
        return out

    def _have(self, w) -> set[int]:
        """Spells whose modifiers apply to the character now: its known passives (talents, spec and class
        passives) and the auras on it (glyphs, buffs)."""
        data = self.data
        have = {s for s in getattr(w, "known_spells", set()) if data.passive(s)}
        return have | {x.get("spell") for x in w.auras_on(w.character.guid) if x.get("spell")}

    async def _fill(self, a: dict, actor: str, target: int = 0, combo: bool = False) -> None:
        """Fill the character's power (.fstest power, mod-farsight-remote, DEV) and, with combo, put 5 combo
        points on target. .cheat power skips taking a cost, but Spell::CheckPower still wants the resource."""
        hc, realm = self.fs.headless, a["realm"]
        out = (await hc.gm(realm, actor, "fstest power all", 0, a["character"], 0.5)).get("output") or []
        if a["class"] in MANA_CLASSES and not any("fstest power" in str(x) for x in out):
            await hc.gm(realm, actor, "modify mana 300000", 0, a["character"], 0.5)   # module off: mana only
        if combo and target:
            await hc.gm(realm, actor, "fstest combo 5", target, a["character"], 0.5)

    async def _behind(self, a: dict, actor: str) -> None:
        """Go to a spot 2 yards behind the dummy (from its spawn orientation)."""
        import math
        rows = await asyncio.to_thread(self.fs.names.query, self.cfg.realms[a["realm"]].world_db,
                                       "SELECT position_x x, position_y y, position_z z, orientation o FROM creature "
                                       "WHERE guid = %s", (DUMMY_SPAWN,))
        r = rows[0]
        x, y = r["x"] - 2 * math.cos(r["o"]), r["y"] - 2 * math.sin(r["o"])
        await self.fs.headless.gm(a["realm"], actor, f"go xyz {x:.2f} {y:.2f} {r['z']:.2f} 0 {r['o']:.3f}", 0,
                                  a["character"], 2)

    async def _form(self, a: dict, sid: int, actor: str, form: int, rec: dict) -> bool:
        """Shift into a druid form and check its aura is on the character (retry once)."""
        hc = self.fs.headless
        w = hc._acting(sid)["world"]
        if any(x.get("spell") == form for x in w.auras_on(w.character.guid)):
            return True
        # the real client cancels the current form before casting another (the server refuses a form spell
        # in a form: not_shapeshift)
        for other in DRUID_FORMS:
            if other != form:
                await hc.gm(a["realm"], actor, f"unaura {other}", 0, a["character"], 0.5)
        for _ in range(2):
            r = await hc.cast(sid, actor, form, None, True, face=False, wait=1.5)
            rec.setdefault("form_casts", []).append({"form": form, "result": r.get("result")})
            await asyncio.sleep(GCD_S)
            if any(x.get("spell") == form for x in w.auras_on(w.character.guid)):
                return True
        return False

    async def _cast(self, a: dict, sid: int, actor: str, spid: int, heal: bool, rec: dict) -> dict:
        """One cast at the dummy (or self), fixing what the dummy test can fix and casting again: range,
        resources, combo points, druid forms."""
        hc, realm = self.fs.headless, a["realm"]
        target = None if heal else DUMMY_SPAWN
        w = hc._acting(sid)["world"]
        dummy = 0 if heal else (await asyncio.to_thread(hc._npc, realm, w, DUMMY_SPAWN, None))[0]
        await self._clear_own_buffs(a, sid, actor)
        if rec.get("needs_combo"):
            await self._fill(a, actor, dummy, combo=True)
        await self._prep(a, sid, actor, rec, dummy)
        res = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=4)
        tried: set[str] = set()
        for _ in range(5):
            r = res.get("result")
            if res.get("ok") or r in tried:
                break
            tried.add(r)
            if r in ("out_of_range", "too_close") and target:
                await hc.gm(realm, actor, MELEE_SPOT if r == "out_of_range" else RANGED_SPOT, 0, a["character"], 2)
            elif r == "no_power":
                await self._fill(a, actor)
            elif r == "no_combo_points" and dummy:
                rec["needs_combo"] = True
                await self._fill(a, actor, dummy, combo=True)
            elif r == "only_stealthed" or (r == "only_shapeshift" and a["class"] == 4):
                # stealth openers: out of combat, Stealth (Prowl for druids), then the opener
                await hc.gm(realm, actor, "combatstop", 0, a["character"], 0.5)
                await asyncio.sleep(1)
                st = await hc.cast(sid, actor, STEALTH.get(a["class"], 1784), None, True, face=False, wait=1.5)
                rec.setdefault("stealth_casts", []).append(st.get("result"))
                await asyncio.sleep(0.5)
            elif r == "target_aurastate" and (spid in PREP_SPELL or dummy):
                # Swiftmend and Conflagrate need their partner spell on the target first; the "below 20%/35%
                # health" spells get the dummy at 15% (.fstest health, mod-farsight-remote)
                if spid in PREP_SPELL:
                    rec["prep_spell"] = PREP_SPELL[spid]
                else:
                    rec["low_health"] = True
                await self._prep(a, sid, actor, rec, dummy)
            elif r == "bad_targets" and heal:
                # heals that can't target the caster (Binding Heal): a friendly dummy at half health
                rec["friend"] = True
                await self._prep(a, sid, actor, rec, dummy)
            elif r in ("not_behind", "unit_not_behind") and dummy:
                await self._behind(a, actor)
            elif r == "not_shapeshift":
                for form in DRUID_FORMS:      # a caster spell after a form spell: leave the form
                    await hc.gm(realm, actor, f"unaura {form}", 0, a["character"], 0.5)
            elif r == "only_shapeshift" and a["class"] == 11:
                # druid form spells: cat, then bear form (the form stays for the next spells); the new form
                # starts with no energy or rage, so fill it
                for form in ([rec["form"]] if rec.get("form") else list(DRUID_FORMS)):
                    if not await self._form(a, sid, actor, form, rec):
                        continue
                    await self._fill(a, actor, dummy, combo=bool(rec.get("needs_combo")))
                    res = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=4)
                    if res.get("result") != "only_shapeshift":
                        rec["form"] = form
                        break
                continue
            else:
                break
            res = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=4)
        return res

    @staticmethod
    def _tgt(rec: dict, heal: bool) -> dict:
        """hc.cast's target for this spell: the friendly dummy (heals that can't target the caster), the caster
        (heals) or the training dummy."""
        if rec.get("friend_guid"):
            return {"target_spawn": None, "target_self": False, "target_guid": rec["friend_guid"]}
        return {"target_spawn": None if heal else DUMMY_SPAWN, "target_self": heal}

    async def _prep(self, a: dict, sid: int, actor: str, rec: dict, dummy: int = 0, health_only: bool = False) -> None:
        """What the spell's target needs before each cast, once a first try said so (#10): the dummy at 15%
        health (the dummy goes back to full health 5 s after its last hit), the partner spell on the target, a
        friendly dummy. Needs mod-farsight-remote (DEV)."""
        hc, realm = self.fs.headless, a["realm"]
        if rec.get("friend") and not health_only and (not rec.get("friend_guid") or time.monotonic() - rec["friend_t"] > FRIEND_DUMMY_S):
            out = (await hc.gm(realm, actor, "fstest dummy friend 1 50", 0, a["character"], 0.5)).get("output") or []
            guids = [int(t) for line in out if "fstest dummy:" in str(line)
                     for t in str(line).split(":", 1)[1].split() if t.isdigit()]
            if guids:
                rec["friend_guid"], rec["friend_t"] = guids[0], time.monotonic()
                rec.setdefault("target_setup", []).append("friendly dummy")
            else:
                rec["friend"] = False
                rec.setdefault("target_setup", []).append(f"no friendly dummy: {out}")
        if not (rec.get("low_health") or rec.get("prep_spell")):
            return
        heal = bool(rec.get("heal"))
        if not dummy and not heal:
            w = hc._acting(sid)["world"]
            dummy = (await asyncio.to_thread(hc._npc, realm, w, DUMMY_SPAWN, None))[0]
        if rec.get("low_health") and dummy:
            out = (await hc.gm(realm, actor, f"fstest health {LOW_HEALTH_PCT}", dummy, a["character"], 0.3)).get("output")
            if f"dummy at {LOW_HEALTH_PCT}% health" not in rec.setdefault("target_setup", []):
                rec["target_setup"].append(f"dummy at {LOW_HEALTH_PCT}% health" if "fstest health" in str(out)
                                           else f"no .fstest health: {out}")
        if rec.get("prep_spell") and not health_only:
            r = await hc.cast(sid, actor, rec["prep_spell"], **self._tgt(rec, heal), face=True, wait=2)
            if not r.get("ok"):
                await self._fill(a, actor)
                r = await hc.cast(sid, actor, rec["prep_spell"], **self._tgt(rec, heal), face=True, wait=2)
            note = f"{rec['prep_spell']} cast first"
            if note not in rec.setdefault("target_setup", []):
                rec["target_setup"].append(note if r.get("ok") else f"{note}: {r.get('result')}")
            await asyncio.sleep(GCD_S)

    async def _clear_own_buffs(self, a: dict, sid: int, actor: str) -> None:
        """Remove the auras this spell's earlier casts put on the character (Arcane Charges raise Arcane Blast's
        damage and cost), so each cast is measured fresh. Forms and stealth stay."""
        hc = self.fs.headless
        w = hc._acting(sid)["world"]
        me = w.character.guid
        keep = set(DRUID_FORMS) | set(STEALTH.values())
        ids = {e.data.get("spell") for e in w.events_since(getattr(self, "_ev0", w.event_count))
               if e.kind == "aura_applied" and e.data.get("unit") == me and e.data.get("caster") == me}
        on = {x.get("spell") for x in w.auras_on(me)}
        for spell in sorted((ids & on) - keep - {None}):
            await hc.gm(a["realm"], actor, f"unaura {spell}", 0, a["character"], 0.3)

    def _check_aura_and_ticks(self, rec: dict, w, ev0: int, data: SpellData, spid: int) -> None:
        """Duration of the aura the spell applied (aura events) and the ticks of the full-duration cast, compared
        with the client data. Spells whose duration depends on combo points are reported, not compared."""
        me = w.character.guid
        durs = [e.data.get("ms") for e in w.events_since(ev0)
                if e.kind == "aura_applied" and e.data.get("spell") == spid and e.data.get("caster") == me
                and e.data.get("ms")]
        exp = rec.get("duration_ms") or 0
        periods = [e["period"] for e in data.effects.get(spid, []) if e["effect"] == APPLY_AURA
                   and e["aura"] in (PERIODIC_DAMAGE, PERIODIC_HEAL) and e["period"]]
        if durs:
            obs = max(durs)
            chk = {"observed_ms": obs, "expected_ms": exp}
            if exp > 0 and not rec.get("needs_combo"):
                # the event comes a moment after the server set the duration, and durations count down in 1 s
                # steps on refresh; more than 1.5 s off is a difference
                chk["ok"] = abs(obs - exp) <= 1500
                if not chk["ok"] and periods and data.haste_ticks(spid):
                    self._haste_duration(chk, obs, exp, periods[0])
            rec["duration_check"] = chk
        full = [c for c in rec["casts"] if c.get("full_duration")]
        if full and periods and exp > 0:
            ticks = sum(x["hits"] for x in full[0].get("lines", []) if x["spell"] == spid and x["periodic"])
            want = exp // periods[0]
            chk = {"observed": ticks, "expected": int(want), "period_ms": periods[0]}
            if spid in BURSTS_EARLY:
                chk["ok"] = True
                chk["note"] = "ends early by design"
            elif not rec.get("needs_combo"):
                # haste adds ticks (and partial ticks in 5.4); fewer than three quarters is a dropped DoT
                chk["ok"] = ticks >= 0.75 * want
            rec["tick_check"] = chk

    @staticmethod
    def _haste_duration(chk: dict, obs: int, exp: int, period: int) -> None:
        """A DoT/HoT whose ticks haste speeds up (SPELL_ATTR5_HASTE_AFFECT_DURATION) lasts its tick count x the
        hasted period. In 5.4.8 the tick count is the base duration over the hasted period, rounded to the nearest
        whole tick (an extra tick once haste passes half a tick). Find the tick count n and hasted period obs/n
        (no longer than the base period) that the observed duration fits; it is right when n is that rounded
        count, a difference when n is the count rounded down."""
        for n in range(max(1, exp // period), 3 * exp // period + 2):
            p = obs / n
            if p > period * 1.01 or p < period * 0.4:
                continue
            want = max(1, int(exp / p + 0.5))
            chk.update({"ticks": n, "hasted_period_ms": round(p)})
            if want == n:
                chk["ok"] = True
                chk["note"] = f"haste: {n} ticks every {p / 1000:.2f} s"
                return
            if int(exp / p) == n:
                chk["rounded_down"] = {"ticks": n, "expected_ticks": want}
                return

    async def _probe_cooldown(self, a: dict, sid: int, actor: str, spid: int, heal: bool, rec: dict,
                              t_cast: float) -> None:
        """The server keeps cooldowns in whole seconds, so a cooldown of N s ends between N-1 and N s after the
        cast: a cast 1.5 s before the expected end (client data plus the character's modifiers) must be refused,
        and one 0.5 s after it must go. A cooldown shortened by haste (Sanctity of Battle) may end earlier; if the
        first probe already goes, it started a new cooldown, so the second isn't tried."""
        hc = self.fs.headless
        target = None if heal else DUMMY_SPAWN
        cd = rec["cooldown_ms"] / 1000
        dummy = 0
        if rec.get("needs_combo") and target:
            w = hc._acting(sid)["world"]
            dummy = (await asyncio.to_thread(hc._npc, a["realm"], w, DUMMY_SPAWN, None))[0]
        out = {}
        for label, at in (("before_end", cd - 1.5), ("after_end", cd + 0.5)):
            if dummy:
                # a finisher spends its combo points: put them back first (before the wait, it takes ~0.5 s)
                await hc.gm(a["realm"], actor, "fstest combo 5", dummy, a["character"], 0.5)
            if rec.get("prep_spell"):
                await self._prep(a, sid, actor, rec)      # a cast and a GCD: before the wait
            delay = t_cast + at - time.monotonic() - (0.4 if rec.get("low_health") else 0)
            if delay > 0:
                await asyncio.sleep(delay)
            if rec.get("low_health"):
                # after the wait: the dummy is back to full health 5 s after its last hit
                await self._prep(a, sid, actor, rec, health_only=True)
            t_try = time.monotonic() - t_cast
            r = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=3)
            out[label] = r.get("result")
            if label == "before_end" and r.get("ok"):
                out["ended_by_s"] = round(t_try, 1)
                break
        if "after_end" not in out:
            # it ended early: fine within the whole-second rounding (a short cooldown's first probe can only go
            # after the second-cast check, 1.6 s in) or with a haste cooldown aura, else a difference
            out["ok"] = bool(rec.get("cooldown_haste")) or out["ended_by_s"] >= cd - 1.0
            if out["ok"] and not rec.get("cooldown_haste"):
                out["note"] = "over in the last second: the server keeps cooldowns in whole seconds"
        else:
            out["ok"] = out["before_end"] != "cast" and out["after_end"] == "cast"
        rec["cooldown_check"]["end"] = out

    @staticmethod
    def _powers(out: list) -> dict:
        """Powers from a .fstest power reply: {name: (current, max)}."""
        got = {}
        for line in out or []:
            for tok in str(line).split():
                if "=" in tok and "/" in tok:
                    name, v = tok.split("=", 1)
                    cur, mx = v.split("/", 1)
                    try:
                        got[name] = (int(cur), int(mx))
                    except ValueError:
                        pass
        return got

    async def _check_cost(self, a: dict, sid: int, actor: str, spid: int, heal: bool, rec: dict) -> None:
        """What one cast costs (.cheat power off, full power, cast, read the power at once) against SpellPower.
        Paying more than the client data says is flagged; paying less is noted (talents and passives lower
        costs, and some spells give power back)."""
        hc, realm, data = self.fs.headless, a["realm"], self.data
        await hc.gm(realm, actor, "cooldown", 0, a["character"], GCD_S)
        w = hc._acting(sid)["world"]
        dummy = 0 if heal else (await asyncio.to_thread(hc._npc, realm, w, DUMMY_SPAWN, None))[0]
        await self._clear_own_buffs(a, sid, actor)
        await hc.gm(realm, actor, "cheat power off", 0, a["character"], 0.5)
        try:
            before = self._powers((await hc.gm(realm, actor, "fstest power all", 0, a["character"], 0.5)).get("output"))
            if rec.get("needs_combo"):
                await hc.gm(realm, actor, "fstest combo 5", dummy, a["character"], 0.5)
            await self._prep(a, sid, actor, rec, dummy)
            r = await hc.cast(sid, actor, spid, **self._tgt(rec, heal), face=True, wait=3)
            after = self._powers((await hc.gm(realm, actor, "fstest power show", 0, a["character"], 0.3)).get("output"))
        finally:
            await hc.gm(realm, actor, "cheat power on", 0, a["character"], 0.5)
        if not r.get("ok") or not before:
            rec["cost_check"] = {"result": r.get("result"), "note": "no reading (cast failed or .fstest is off)"}
            return
        rows = data.costs(spid)
        row = next((c for c in rows if c["form_spell"] and c["form_spell"] == rec.get("form")), None) or \
            next((c for c in rows if POWER_NAMES.get(c["type"]) in before), None)
        if not row:
            rec["cost_check"] = {"note": f"costs {[POWER_NAMES.get(c['type'], c['type']) for c in rows]}, "
                                         f"which the character doesn't have"}
            return
        name = POWER_NAMES[row["type"]]
        cur0, mx = before[name]
        cur1 = after.get(name, (cur0, mx))[0]
        exp = row["cost"] + row["per_level"] * a["level"] + (row["pct"] / 100 * mx if row["pct"] else 0)
        chk = {}
        # the modifiers in effect for this cast: the buffs were cleared above, so a proc buff seen earlier
        # (Combo Breaker: Blackout Kick, -100% cost) no longer applies (#21)
        w = hc._acting(sid)["world"]
        cost_mods = [m for m in data.mods_for(spid, self._have(w)) if m["what"] == "cost"]
        if cost_mods:
            chk["client_data"] = round(exp, 1)
            chk["mods"] = [m["spell"] for m in cost_mods]
            exp = data.apply_mods(exp, cost_mods, "cost")
        obs = cur0 - cur1
        slack = MANA_SLACK * mx if name == "mana" else COST_SLACK.get(name, 0)
        chk.update({"power": name, "expected": round(exp, 1), "observed": obs})
        extra = EXTRA_COST.get(spid, 0)
        if extra:
            chk["up_to"] = round(exp + extra, 1)      # it takes more when more is there (tooltip: "up to")
        chk["ok"] = obs <= exp + extra + max(slack, 0.5)
        if obs < exp - max(slack, 0.5):
            chk["note"] = "less than the client data (a passive, refund or power gain)"
        rec["cost_check"] = chk

    @staticmethod
    def _verdict(rec: dict) -> None:
        casts = rec["casts"]
        if casts and casts[0].get("cast_as"):
            # the spec (or a talent or glyph) replaces the spell: the server cast another one, audited on its own
            rec["verdict"], rec["note"] = "not_testable", f"replaced: the server cast {casts[0]['cast_as']} instead"
            return
        if casts and not casts[0]["ok"] and casts[0]["result"] in NOT_TESTABLE:
            # the spell needs a state the dummy test can't give (target below 20%, another friendly target,
            # a form or proc): reported, not flagged
            rec["verdict"], rec["note"] = "not_testable", f"needs {NOT_TESTABLE[casts[0]['result']]}"
            return
        if not casts or not casts[0]["ok"]:
            rec["verdict"], rec["flag"] = "cast_failed", f"cast failed: {casts[0]['result'] if casts else 'not cast'}"
            return
        # non-crit values per hit/tick of the spell itself (and of spells it triggers, which have other ids)
        direct, ticks, crits, total = [], [], 0, 0
        trig_ids = {e["spell"] for e in rec["expected"] if "spell" in e}
        trig: dict[int, list] = {}
        for c in casts:
            for x in c.get("lines", []):
                total += x["amount"]
                if x["spell"] in trig_ids and x["hits"] and not x["periodic"]:
                    # what the spell triggers each tick (Hellfire's 5857): its average non-crit hit. Many hits per
                    # cast nearly always hold a crit, so a crit counts as two hits (spell crits do 200%)
                    trig.setdefault(x["spell"], []).append(x["amount"] / (x["hits"] + x["crits"]))
                if x["spell"] != rec["spell"]:
                    continue        # other triggered spells and procs: counted in total, not compared
                crits += x["crits"]
                # a combat-log line adds up one spell's hits; only clean ones can be compared: all ticks
                # without crits, or a single direct non-crit hit
                if x["hits"] and x["periodic"] == x["hits"] and not x["crits"]:
                    ticks.append(x["amount"] / x["hits"])
                elif x["periodic"] == 0 and x["hits"] == 1 and not x["crits"]:
                    direct.append(x["amount"])
                elif x["periodic"] == 0 and x["hits"] > 1 and not x["crits"] and rec.get("area"):
                    # an area spell hits each dummy around once: the line's average is one hit
                    direct.append(x["amount"] / x["hits"])
                elif x["periodic"] == 0 and x["hits"] > 1 and x["crits"] == 1 and rec.get("area"):
                    # one of the targets took a crit (Shatter on frozen dummies): that hit is the line's max
                    direct.append((x["amount"] - x["max"]) / (x["hits"] - 1))
        rec["observed"] = {"direct_non_crit": [round(v) for v in direct], "tick_non_crit": [round(v) for v in ticks],
                           "crits": crits, "total": total}
        if total == 0:
            rec["verdict"], rec["flag"] = "no_effect", "cast went off but did no damage/healing"
            return
        if trig:
            rec["observed"]["triggered_non_crit"] = {str(k): [round(v) for v in vs] for k, vs in trig.items()}
        rec["verdict"] = "ok"
        groups = [(kind, vals, [e for e in rec["expected"] if e["kind"] == kind and "spell" not in e])
                  for kind, vals in (("direct", direct), ("periodic", ticks))]
        groups += [(f"triggered {tid}", vals, [e for e in rec["expected"] if e.get("spell") == tid])
                   for tid, vals in trig.items()]
        for kind, vals, effs in groups:
            if not effs or not vals:
                continue
            avg = sum(vals) / len(vals)
            # one hit can be one effect or the sum of the spell's effects of that kind (the server adds
            # up several damage effects on the same target): the closest to 1.0-1.6 counts
            # the MoP client data has no attack power coefficient (it is only in the tooltip formulas), so when
            # the world DB gives one, the client base alone is no valid match: a hit with no AP bonus at all
            # (Icy Touch with ranged AP 0, Willzman/SkyFire_548#662) would pass as "ok" against it
            # (#21: only when the client value has no power bonus of its own; Eviscerate's client formula scales
            # with attack power, and its script doesn't use the DB row, so the client value stays a candidate)
            cands = [(f"effect {e['effect']}", (e["min"] + e["max"]) / 2, e) for e in effs
                     if not e.get("server_ap_coef") or (e.get("coef", 0) > 0 and e.get("power") == "attack power")]
            # some heals are a percent of max health (Gift of the Naaru: 4% a tick): base points as a percent
            if rec["heal"] and rec.get("max_hp"):
                cands += [(f"effect {e['effect']} as {e['base'][0]:g}% of max health",
                           e["base"][0] / 100 * rec["max_hp"], None) for e in effs if 0 < e["base"][0] <= 100]
            cands += [(f"effect {e['effect']} with spell_bonus_data coef {e['server_coef']}"
                       + (f" + {e['server_ap_coef']} x attack power" if "server_ap_coef" in e else "")
                       + f" (client data: {e['coef']})", (e["server_min"] + e["server_max"]) / 2, None)
                      for e in effs if "server_min" in e]
            if len(effs) > 1:
                cands.append(("all effects", sum((e["min"] + e["max"]) / 2 for e in effs), None))
            best = None
            for label, mid, e in cands:
                if mid <= 0:
                    continue
                r = avg / mid
                if e is not None:
                    e["ratio"] = round(r, 2)
                dist = 0 if 1.0 <= r <= 1.6 else min(abs(r - 1.0), abs(r - 1.6))
                if best is None or dist < best[0]:
                    best = (dist, label, r)
            if not best:
                continue
            rec.setdefault("ratio", {})[kind] = {"vs": best[1], "ratio": round(best[2], 2)}
            if "spell_bonus_data" in best[1] and best[0] == 0:
                rec["note"] = (f"{kind}: the server uses the world DB's {best[1]}; the hit matches that, "
                               f"not the client data")
            # physical and weapon hits: the weapon roll, the dummy's armor and the saved attack power (no buffs or
            # multipliers) are modelled, but less exactly than spell power, so the band is wider
            lo_b, hi_b = (0.5, 2.5) if any(e["physical"] for e in effs) or rec["weapon"] else (0.8, 2.0)
            if rec.get("scripted") and not lo_b <= best[2] <= hi_b:
                rec["verdict"] = "scripted"
                rec["note"] = (f"{kind} hit {avg:.0f}: {best[2]:.2f}x ({best[1]}); the server computes it in a spell "
                               f"script (spell_script_names), check the script")
                continue
            if best[2] < lo_b:
                rec["verdict"], rec["flag"] = "low", f"{kind} hit {avg:.0f}: {best[2]:.2f}x the closest expected value ({best[1]})"
            elif best[2] > hi_b:
                rec["verdict"], rec["flag"] = "high", f"{kind} hit {avg:.0f}: {best[2]:.2f}x the closest expected value ({best[1]})"
        if rec["verdict"] == "ok" and not rec.get("ratio"):
            rec["verdict"] = "no_data"    # it did damage/healing, but no clean hit to compare (all crits, AoE, mixed)
        cc = rec.get("cooldown_check")
        if cc and not cc["ok"] and cc["first"] == "cast":
            rec["verdict"], rec["flag"] = "cooldown", (f"cooldown {rec['cooldown_ms'] / 1000:.0f} s in client data, "
                                                      f"but an immediate second cast gave {cc['second']}")
        elif cc and cc.get("end") and not cc["end"]["ok"]:
            e = cc["end"]
            src = "client data" if "cooldown_client_ms" not in rec else "client data with the character's modifiers"
            if "after_end" not in e:
                msg = (f"cooldown {rec['cooldown_ms'] / 1000:g} s ({src}), but it was over {e['ended_by_s']:g} s "
                       f"after the cast")
            else:
                msg = (f"cooldown {rec['cooldown_ms'] / 1000:g} s ({src}), but a cast 1.5 s before its end gave "
                       f"{e['before_end']} and 0.5 s after it gave {e['after_end']}")
            rec["verdict"], rec["flag"] = "cooldown", msg
        extra = []
        dc, tc, pc = rec.get("duration_check"), rec.get("tick_check"), rec.get("cost_check")
        if dc and dc.get("ok") is False and dc.get("rounded_down"):
            rd = dc["rounded_down"]
            extra.append(("duration", f"aura lasts {dc['observed_ms'] / 1000:g} s = {rd['ticks']} hasted ticks of "
                                      f"{dc['hasted_period_ms'] / 1000:g} s; 5.4.8 rounds to {rd['expected_ticks']} "
                                      f"ticks ({dc['expected_ms'] / 1000:g} s / hasted period, to the nearest tick)"))
        elif dc and dc.get("ok") is False:
            extra.append(("duration", f"aura lasts {dc['observed_ms'] / 1000:g} s, client data {dc['expected_ms'] / 1000:g} s"))
        if tc and tc.get("ok") is False:
            extra.append(("ticks", f"{tc['observed']} ticks over the full duration, client data {tc['expected']} "
                                   f"(every {tc['period_ms'] / 1000:g} s)"))
        if pc and pc.get("ok") is False:
            extra.append(("cost", f"cost {pc['observed']} {pc['power']}, client data {pc['expected']:g}"))
        if extra and not rec.get("flag"):
            rec["verdict"], rec["flag"] = extra[0][0], "; ".join(x[1] for x in extra)
        elif extra:
            rec["flag"] += "; " + "; ".join(x[1] for x in extra)
