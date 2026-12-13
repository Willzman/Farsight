"""Pawn-style item scores: sum of stat x weight, per spec, to rank items as upgrades for a character.

The default weights are Farsight's own rough MoP 5.4 values (primary stat = 1.0), meant to rank
items, not to replace a simulation. Hit and expertise are valued as if below the cap. Callers can
pass their own weights.

Items are compared as base items: the stats on the item plus its sockets, each filled with the best
plain gem for the weights (160 primary or 320 secondary stat, the 5.4 epic gems), the way Pawn
values sockets. Enchants, reforges and the gems actually worn are left out on both sides, so a
character's own upgrades don't hide a better base item.
"""
from __future__ import annotations

# stat ids (item_template stat_type) -> weight keys
STAT_KEY = {3: "Agility", 4: "Strength", 5: "Intellect", 6: "Spirit", 7: "Stamina", 13: "Dodge", 14: "Parry",
            31: "Hit", 16: "Hit", 17: "Hit", 18: "Hit", 32: "Crit", 19: "Crit", 20: "Crit", 21: "Crit",
            36: "Haste", 28: "Haste", 29: "Haste", 30: "Haste", 37: "Expertise", 49: "Mastery",
            38: "Attack Power", 45: "Spell Power", 57: "PvP Power", 35: "PvP Resilience"}
HYBRID = {71: ("Agility", "Strength", "Intellect"), 72: ("Agility", "Strength"), 73: ("Agility", "Intellect"),
          74: ("Strength", "Intellect")}
KEYS = ["Strength", "Agility", "Intellect", "Spirit", "Stamina", "Hit", "Expertise", "Crit", "Haste", "Mastery",
        "Dodge", "Parry", "Attack Power", "Spell Power", "PvP Power", "PvP Resilience"]


def _w(primary: str, hit=0.0, exp=0.0, crit=0.0, haste=0.0, mastery=0.0, spirit=0.0, stam=0.0, dodge=0.0,
       parry=0.0) -> dict:
    w = {primary: 1.0, "Hit": hit, "Expertise": exp, "Crit": crit, "Haste": haste, "Mastery": mastery,
         "Spirit": spirit, "Stamina": stam, "Dodge": dodge, "Parry": parry}
    if primary in ("Strength", "Agility"):
        w["Attack Power"] = 0.5
    else:
        w["Spell Power"] = 0.85
    return {k: v for k, v in w.items() if v}


# spec id (ChrSpecialization) -> weights
WEIGHTS = {
    # Warrior
    71: _w("Strength", hit=.75, exp=.7, crit=.5, haste=.3, mastery=.4),
    72: _w("Strength", hit=.8, exp=.75, crit=.5, haste=.3, mastery=.45),
    73: _w("Strength", hit=.6, exp=.6, crit=.3, haste=.2, mastery=.6, stam=.6, dodge=.45, parry=.45),
    # Paladin
    65: _w("Intellect", spirit=.55, haste=.45, mastery=.45, crit=.35),
    66: _w("Strength", hit=.55, exp=.55, haste=.6, mastery=.45, crit=.25, stam=.6, dodge=.35, parry=.35),
    70: _w("Strength", hit=.7, exp=.65, haste=.4, crit=.35, mastery=.35),
    # Hunter
    253: _w("Agility", hit=.7, exp=.65, crit=.45, haste=.35, mastery=.35),
    254: _w("Agility", hit=.7, exp=.65, crit=.45, haste=.35, mastery=.4),
    255: _w("Agility", hit=.7, exp=.65, crit=.45, haste=.35, mastery=.3),
    # Rogue
    259: _w("Agility", hit=.7, exp=.65, mastery=.5, crit=.4, haste=.4),
    260: _w("Agility", hit=.8, exp=.75, haste=.45, crit=.4, mastery=.35),
    261: _w("Agility", hit=.6, exp=.55, haste=.45, crit=.4, mastery=.4),
    # Priest
    256: _w("Intellect", spirit=.55, crit=.45, mastery=.4, haste=.35),
    257: _w("Intellect", spirit=.55, mastery=.45, haste=.4, crit=.35),
    258: _w("Intellect", hit=.8, spirit=.8, haste=.55, crit=.45, mastery=.35),
    # Death Knight
    250: _w("Strength", hit=.5, exp=.5, mastery=.55, haste=.3, crit=.2, stam=.6, dodge=.45, parry=.45),
    251: _w("Strength", hit=.7, exp=.65, haste=.45, mastery=.4, crit=.35),
    252: _w("Strength", hit=.7, exp=.6, haste=.5, crit=.4, mastery=.35),
    # Shaman
    262: _w("Intellect", hit=.8, spirit=.8, haste=.5, mastery=.4, crit=.4),
    263: _w("Agility", hit=.8, exp=.7, haste=.5, mastery=.45, crit=.35),
    264: _w("Intellect", spirit=.5, haste=.45, mastery=.45, crit=.35),
    # Mage
    62: _w("Intellect", hit=.8, mastery=.55, haste=.5, crit=.4),
    63: _w("Intellect", hit=.8, crit=.55, haste=.5, mastery=.4),
    64: _w("Intellect", hit=.8, haste=.5, crit=.45, mastery=.4),
    # Warlock
    265: _w("Intellect", hit=.8, haste=.6, mastery=.45, crit=.35),
    266: _w("Intellect", hit=.8, haste=.55, mastery=.5, crit=.4),
    267: _w("Intellect", hit=.8, haste=.5, mastery=.45, crit=.45),
    # Monk
    268: _w("Agility", hit=.5, exp=.5, crit=.4, mastery=.3, haste=.3, stam=.6, dodge=.3, parry=.3),
    269: _w("Agility", hit=.7, exp=.7, crit=.45, haste=.4, mastery=.35),
    270: _w("Intellect", spirit=.6, crit=.45, haste=.4, mastery=.35),
    # Druid
    102: _w("Intellect", hit=.8, spirit=.8, haste=.5, crit=.45, mastery=.4),
    103: _w("Agility", hit=.55, exp=.55, crit=.45, mastery=.4, haste=.35),
    104: _w("Agility", hit=.5, exp=.5, mastery=.45, crit=.35, haste=.25, stam=.7, dodge=.4),
    105: _w("Intellect", spirit=.55, haste=.5, mastery=.4, crit=.35),
}
# a class with no spec picked: its first DPS spec
CLASS_DEFAULT = {1: 71, 2: 70, 3: 253, 4: 259, 5: 258, 6: 251, 7: 262, 8: 63, 9: 265, 10: 269, 11: 102}
PRIMARY = ("Strength", "Agility", "Intellect")
GEM_PRIMARY, GEM_SECONDARY = 160, 320


def parse_weights(text: str) -> dict:
    """'Agility:1,Hit:0.7' -> {'Agility': 1.0, 'Hit': 0.7}; unknown names are refused."""
    out = {}
    for part in text.split(","):
        if not part.strip():
            continue
        k, _, v = part.partition(":")
        k = k.strip()
        key = next((x for x in KEYS if x.lower() == k.lower()), None)
        if not key:
            raise ValueError(f"unknown stat {k!r}; use {', '.join(KEYS)}")
        out[key] = float(v)
    return out


def weights_for(spec_id: int | None, class_id: int | None = None) -> tuple[int | None, dict]:
    sid = spec_id if spec_id in WEIGHTS else CLASS_DEFAULT.get(class_id or 0)
    return sid, dict(WEIGHTS.get(sid, {}))


def primary_ok(item: dict, w: dict) -> bool:
    """False when the item has primary stats and none of them is one the weights use."""
    prim = [st["type"] for st in item.get("stats") or [] if st.get("type") in (3, 4, 5) or st.get("type") in HYBRID]
    if not prim:
        return True
    for t in prim:
        keys = HYBRID.get(t) or (STAT_KEY[t],)
        if any(w.get(k, 0) > 0 for k in keys):
            return True
    return False


def socket_value(w: dict) -> float:
    prim = max((w.get(k, 0) for k in PRIMARY), default=0) * GEM_PRIMARY
    sec = max((w.get(k, 0) for k in KEYS if k not in PRIMARY), default=0) * GEM_SECONDARY
    return max(prim, sec)


def score(item: dict | None, w: dict) -> float:
    if not item:
        return 0.0
    s = 0.0
    for st in item.get("stats") or []:
        t, v = st.get("type"), st.get("value") or 0
        if t in HYBRID:
            s += v * max(w.get(k, 0) for k in HYBRID[t])
        elif t in STAT_KEY:
            s += v * w.get(STAT_KEY[t], 0)
    s += socket_value(w) * sum(1 for c in item.get("sockets") or [] if c not in ("Meta", "Cogwheel", "Hydraulic"))
    return round(s, 1)


# inventory type -> equipped slots it can replace
SLOTS = {1: ["head"], 2: ["neck"], 3: ["shoulder"], 5: ["chest"], 20: ["chest"], 6: ["waist"], 7: ["legs"],
         8: ["feet"], 9: ["wrist"], 10: ["hands"], 11: ["finger1", "finger2"], 12: ["trinket1", "trinket2"],
         16: ["back"], 13: ["main_hand", "off_hand"], 21: ["main_hand"], 14: ["off_hand"], 22: ["off_hand"],
         23: ["off_hand"], 15: ["main_hand"], 26: ["main_hand"], 17: ["main_hand"]}


RANGED = {2, 3, 18}  # bows, guns, crossbows (wands, 19, are caster main hands)


def compare(item: dict, gear: dict, w: dict, class_id: int | None = None) -> dict | None:
    """Upgrade of `item` over what's equipped. gear: slot -> item view. None when it's not wearable gear.

    Rings, trinkets and one-handers replace the weaker of the two; a two-hander replaces main hand +
    off hand together; anything replacing a two-hander (one-hander or off hand) is counted against it.
    """
    inv = item.get("inventory_type")
    slots = SLOTS.get(inv)
    if not slots:
        return None
    if class_id and item.get("class") == 2:  # in MoP only hunters shoot, and hunters only shoot
        if (item.get("subclass") in RANGED) != (class_id == 3):
            return None
    new = score(item, w)
    mh = gear.get("main_hand")
    two_hander_on = bool(mh and mh.get("inventory_type") == 17)
    if inv == 17:
        old, against = score(mh, w) + (0 if two_hander_on else score(gear.get("off_hand"), w)), ["main_hand", "off_hand"]
    elif two_hander_on and slots[0] in ("main_hand", "off_hand"):
        old, against = score(mh, w), ["main_hand"]  # a one-hander alone vs a two-hander: a rough guide only
    else:
        olds = [(score(gear.get(s), w), s) for s in slots]
        old, s = min(olds)
        against = [s]
    pct = round((new - old) / old * 100, 1) if old else None
    return {"score": new, "equipped": round(old, 1), "diff": round(new - old, 1), "upgrade_pct": pct,
            "against": against}
