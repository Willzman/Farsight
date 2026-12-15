"""SMSG_AURA_UPDATE (5.4.8): the buffs and debuffs on a unit.

Layout from the server (SpellAuraApplication.cpp AuraApplication::ClientUpdate for one aura,
Player.cpp SendAurasForTarget for all of a unit's auras; same per-aura fields):

  bits: target guid[7], update_all, count(24), target guid[6,1,3,0,4,2,5],
        per aura: not_remove, [effect_count(22), has_caster, caster guid mask 3,4,6,1,5,2,0,7,
                               unk_count(22), has_duration, has_max_duration]
  bytes per aura: [caster guid 3,2,1,6,4,0,5,7, u8 flags, u16 caster level, u32 spell,
                   u32 max duration, u32 duration (both only with the duration flag),
                   u8 stacks or charges, u32 effect mask, effect_count x f32 amounts], u8 slot
  then target guid bytes 2,6,7,1,3,4,0,5

The server sends it to every player who can see the unit, so the headless client tracks auras on
itself, its target and creatures around it.
"""
from __future__ import annotations

from .bits import Reader

AFLAG_CASTER, AFLAG_POSITIVE, AFLAG_DURATION, AFLAG_AMOUNTS, AFLAG_NEGATIVE = 0x01, 0x02, 0x04, 0x08, 0x10


def parse_aura_update(data: bytes) -> dict:
    r = Reader(data)
    tm, tv = [0] * 8, [0] * 8
    tm[7] = r.bit()
    update_all = bool(r.bit())
    n = r.bits(24)
    r.guid_mask(tm, 6, 1, 3, 0, 4, 2, 5)
    heads = []
    for _ in range(n):
        h = {"remove": not r.bit()}
        if not h["remove"]:
            h["effects"] = r.bits(22)
            h["has_caster"] = bool(r.bit())
            if h["has_caster"]:
                h["cm"] = [0] * 8
                r.guid_mask(h["cm"], 3, 4, 6, 1, 5, 2, 0, 7)
            h["unk"] = r.bits(22)
            h["has_duration"] = bool(r.bit())
            h["has_max"] = bool(r.bit())
        heads.append(h)
    auras = []
    for h in heads:
        a = {"remove": h["remove"]}
        if not h["remove"]:
            if h["has_caster"]:
                cv = [0] * 8
                r.guid_bytes(h["cm"], cv, 3, 2, 1, 6, 4, 0, 5, 7)
                a["caster"] = Reader.guid(cv)
            a["flags"] = r.u8()
            a["caster_level"] = r.u16()
            a["spell"] = r.u32()
            if h["has_max"]:
                a["max_ms"] = r.u32()
            if h["has_duration"]:
                a["ms"] = r.u32()
            a["stacks"] = r.u8()
            a["effect_mask"] = r.u32()
            a["amounts"] = [round(r.f32(), 2) for _ in range(h["effects"])]
            for _ in range(h["unk"]):
                r.f32()
        a["slot"] = r.u8()
        auras.append(a)
    r.guid_bytes(tm, tv, 2, 6, 7, 1, 3, 4, 0, 5)
    return {"target": Reader.guid(tv), "all": update_all, "auras": auras}


def spawn_of(guid: int) -> tuple[int, int] | None:
    """(spawn, entry) of a creature or vehicle guid (high 0xF13 / 0xF15, entry in bits 32-51), else None."""
    if guid >> 52 in (0xF13, 0xF15):
        return guid & 0xFFFFFFFF, (guid >> 32) & 0xFFFFF
    return None
