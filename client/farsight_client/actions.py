"""Move, target, talk (gossip) and cast over the game protocol. Packet layouts from the SkyFire fork:
- movement: Player::ReadMovementInfo + MovementStructures.cpp (sequences generated into movement_seq.py);
- selection: MiscHandler.cpp ReadSetSelectionRequest;
- gossip: NPCHandler.cpp HandleGossipHelloOpcode, MiscHandler.cpp ReadGossipSelectOptionRequest,
  GossipDef.cpp PlayerMenu::SendGossipMenu;
- cast: SpellHandler.cpp ReadCastSpellRequest, Spell.cpp Spell::SendCastResult.

Movement is a straight line at run speed with no path finding or ground following: the server takes the
client's positions as they are (there is no anti-cheat hook in use), so this is a DEV testing tool only.
"""
from __future__ import annotations

import asyncio
import math
import struct
import re
import time

from .bits import Reader, Writer
from .movement_seq import SEQUENCES
from .spell_results import SPELL_CAST_RESULTS
from .world import WorldError, WorldSession

RUN_SPEED = 7.0           # yards per second (base run speed)
HEARTBEAT_S = 0.5
MAX_MOVE_YARDS = 300.0
MOVEFLAG_FORWARD = 0x1

# "has" bits the server reads inverted (bit set = field absent)
_INVERTED = {"HasMovementFlags", "HasMovementFlags2", "HasTimestamp", "HasOrientation", "HasPitch",
             "HasSplineElevation", "HasCounter", "HasMountDisplayId"}


def movement_packet(op: str, guid: int, x: float, y: float, z: float, o: float, flags: int, ms: int) -> bytes:
    """One movement packet with position, orientation, timestamp and flags; no transport, fall or pitch."""
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    has = {"HasMovementFlags": bool(flags), "HasMovementFlags2": False, "HasTimestamp": True,
           "HasOrientation": True, "HasPitch": False, "HasSplineElevation": False, "HasCounter": False,
           "HasMountDisplayId": False}
    w = Writer()
    for el in SEQUENCES[op]:
        if el.startswith("HasGuidByte"):
            w.bit(gb[int(el[-1])] != 0)
        elif el.startswith("GuidByte"):
            b = gb[int(el[-1])]
            if b:
                w.u8(b ^ 1)
        elif el in _INVERTED:
            w.bit(not has[el])
        elif el in ("HasTransportData", "HasFallData", "HasSpline", "ZeroBit", "OneBit"):
            w.bit(0)
        elif el == "ForcesCount":
            w.bits(0, 22)
        elif el == "MovementFlags":
            if flags:
                w.bits(flags, 30)
        elif el == "Timestamp":
            w.u32(ms & 0xFFFFFFFF)
        elif el in ("PositionX", "PositionY", "PositionZ"):
            w.f32({"PositionX": x, "PositionY": y, "PositionZ": z}[el])
        elif el in ("Orientation", "OrientationWithoutCheck"):
            w.f32(o)
        elif el == "FlushBits":
            w.flush()
        elif el in ("Count", "UintCount", "AckCount"):
            w.u32(0)
        # everything else (transport, fall, pitch, spline elevation, counter, forces, flags2) is absent
    return w.bytes()


def read_movement(op: str, data: bytes) -> dict:
    """Read a server movement packet laid out by SEQUENCES[op] (as Unit::WriteMovementInfo writes it)."""
    r = Reader(data)
    m, v = [0] * 8, [0] * 8
    tm, tv = [0] * 8, [0] * 8
    has_t = False
    out = {}
    for el in SEQUENCES[op]:
        if el.startswith("HasGuidByte"):
            m[int(el[-1])] = r.bit()
        elif el.startswith("HasTransportGuidByte"):
            if has_t:
                tm[int(el[-1])] = r.bit()
        elif el.startswith("GuidByte"):
            r.guid_bytes(m, v, int(el[-1]))
        elif el.startswith("TransportGuidByte"):
            if has_t:
                r.guid_bytes(tm, tv, int(el[-1]))
        elif el == "HasTransportData":
            has_t = bool(r.bit())
        elif el in ("ZeroBit", "OneBit"):
            r.bit()
        elif el in ("PositionX", "PositionY", "PositionZ"):
            out[el[-1].lower()] = r.f32()
        elif el == "OrientationWithoutCheck":
            out["o"] = r.f32()
        elif el in ("Count", "UintCount"):
            out["counter"] = r.u32()
        else:
            raise ValueError(f"movement element {el} not supported in {op}")
    out["guid"] = Reader.guid(v)
    return out


def teleport_ack(s: WorldSession, counter: int) -> None:
    g = s.character.guid
    gb = [(g >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer().u32(counter).u32(_ms(s))
    for i in (0, 7, 3, 5, 4, 6, 1, 2):
        w.bit(gb[i] != 0)
    for i in (4, 1, 6, 7, 0, 2, 5, 3):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_MOVE_TELEPORT_ACK", w.bytes())


async def gm(s: WorldSession, command: str, wait: float | None = 1.5) -> list[str]:
    """Run a GM command as the session's character (the account must have the GM level for it). Returns the
    system messages the server sent back within `wait` seconds. wait=None: return as soon as the command has
    run: a played-time request sent after it is answered only after the command (the server handles both
    in order, thread-unsafe), so its output has arrived by then (falls back to 3 s)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    n = s.event_count
    await s.chat("say", "." + command.lstrip("."))
    if wait is None:
        s.send("CMSG_REQUEST_PLAYED_TIME", b"\x00")
        await s._w.drain()
        t_end = time.monotonic() + 3.0
        while time.monotonic() < t_end:
            await asyncio.sleep(0.05)
            if any(e.kind == "played_time" for e in s.events_since(n)):
                break
        await asyncio.sleep(0.1)
    else:
        await asyncio.sleep(wait)
    out = []
    for e in s.events_since(n):
        if e.kind == "chat" and e.data.get("type") == "system":
            out.append(re.sub(r"\|c[0-9a-fA-F]{8}|\|r|\|H[^|]*\|h|\|h", "", e.data.get("text", "")))
    return out


# InventoryResult (SkyFire Item.h), names only (generated from the server source, not client data)
EQUIP_ERRORS = {0: 'ok', 1: 'cant_equip_level_i', 2: 'cant_equip_skill', 3: 'wrong_slot', 4: 'bag_full', 5: 'bag_in_bag', 6: 'trade_equipped_bag', 7: 'ammo_only', 8: 'proficiency_needed', 9: 'no_slot_available', 10: 'cant_equip_ever', 11: 'cant_equip_ever_2', 12: 'no_slot_available_2', 13: '2handed_equipped', 14: '2hskillnotfound', 15: 'wrong_bag_type', 16: 'wrong_bag_type_2', 17: 'item_max_count', 18: 'no_slot_available_3', 19: 'cant_stack', 20: 'not_equippable', 21: 'cant_swap', 22: 'slot_empty', 23: 'item_not_found', 24: 'drop_bound_item', 25: 'out_of_range', 26: 'too_few_to_split', 27: 'split_failed', 28: 'spell_failed_reagents_generic', 29: 'not_enough_money', 30: 'not_a_bag', 31: 'destroy_nonempty_bag', 32: 'not_owner', 33: 'only_one_quiver', 34: 'no_bank_slot', 35: 'no_bank_here', 36: 'item_locked', 37: 'generic_stunned', 38: 'player_dead', 39: 'client_locked_out', 40: 'internal_bag_error', 41: 'only_one_bolt', 42: 'only_one_ammo', 43: 'cant_wrap_stackable', 44: 'cant_wrap_equipped', 45: 'cant_wrap_wrapped', 46: 'cant_wrap_bound', 47: 'cant_wrap_unique', 48: 'cant_wrap_bags', 49: 'loot_gone', 50: 'inv_full', 51: 'bank_full', 52: 'vendor_sold_out', 53: 'bag_full_2', 54: 'item_not_found_2', 55: 'cant_stack_2', 56: 'bag_full_3', 57: 'vendor_sold_out_2', 58: 'object_is_busy', 59: 'cant_be_disenchanted', 60: 'not_in_combat', 61: 'not_while_disarmed', 62: 'bag_full_4', 63: 'cant_equip_rank', 64: 'cant_equip_reputation', 65: 'too_many_special_bags', 66: 'loot_cant_loot_that_now', 67: 'item_unique_equippable', 68: 'vendor_missing_turnins', 69: 'not_enough_honor_points', 70: 'not_enough_arena_points', 71: 'item_max_count_socketed', 72: 'mail_bound_item', 73: 'internal_bag_error_2', 74: 'bag_full_5', 75: 'item_max_count_equipped_socketed', 76: 'item_unique_equippable_socketed', 77: 'too_much_gold', 78: 'not_during_arena_match', 79: 'trade_bound_item', 80: 'cant_equip_rating', 81: 'no_output', 82: 'not_same_account', 84: 'item_max_limit_category_count_exceeded_is', 85: 'item_max_limit_category_socketed_exceeded_is', 86: 'scaling_stat_item_level_exceeded', 87: 'purchase_level_too_low', 88: 'cant_equip_need_talent', 89: 'item_max_limit_category_equipped_exceeded_is', 90: 'shapeshift_form_cannot_equip', 91: 'item_inventory_full_satchel', 92: 'scaling_stat_item_level_too_low', 93: 'cant_buy_quantity', 94: 'item_still_waiting_to_be_unlocked'}


def parse_equip_error(data: bytes) -> dict:
    """SMSG_INVENTORY_CHANGE_FAILURE as Player::SendEquipError writes it."""
    r = Reader(data)
    m1, v1, m2, v2 = [0] * 8, [0] * 8, [0] * 8, [0] * 8
    for g, i in ((2, 4), (1, 3), (2, 6), (2, 2), (1, 4), (2, 5), (1, 1), (1, 6), (2, 0), (2, 3), (2, 1),
                 (1, 2), (1, 0), (1, 5), (1, 7), (2, 7)):
        (m1 if g == 1 else m2)[i] = r.bit()
    r.guid_bytes(m2, v2, 0)
    r.u8()
    r.guid_bytes(m2, v2, 6)
    r.guid_bytes(m1, v1, 4, 0, 7, 3)
    r.guid_bytes(m2, v2, 1, 5)
    r.guid_bytes(m1, v1, 5)
    r.guid_bytes(m2, v2, 7, 2)
    r.guid_bytes(m1, v1, 1, 6, 2)
    r.guid_bytes(m2, v2, 3, 4)
    code = r.u8()
    return {"result": EQUIP_ERRORS.get(code, code), "item_guid": Reader.guid(v1) & 0xFFFFFFFF}


def swap_inv(s: WorldSession, src_slot: int, dst_slot: int) -> None:
    """CMSG_SWAP_INV_ITEM: move between two slots of the character's own inventory (equipment 0-18,
    backpack 23-38)."""
    s.send("CMSG_SWAP_INV_ITEM", Writer().u8(src_slot).u8(dst_slot).bytes())


async def equip(s: WorldSession, bag: int, slot: int, to: int | None = None, wait: float = 1.0) -> dict:
    """Equip an item from the bags: autoequip (the server picks the slot), or into equipment slot `to`
    (backpack items only). Returns ok, or the server's equip error."""
    n = s.event_count
    if to is None:
        autoequip(s, bag, slot)
    else:
        if bag != 255:
            raise WorldError("an explicit target slot needs an item in the backpack (bag 255)")
        swap_inv(s, slot, to)
    await asyncio.sleep(wait)
    errs = [e.data for e in s.events_since(n) if e.kind == "equip_error"]
    return {"ok": not errs, **({"error": errs[0]["result"]} if errs else {"result": "sent"})}


def autoequip(s: WorldSession, bag: int, slot: int) -> None:
    s.send("CMSG_AUTOEQUIP_ITEM", Writer().u8(slot).u8(bag).bytes())


def _ms(s: WorldSession) -> int:
    return int((time.monotonic() - s.started) * 1000)


async def move_to(s: WorldSession, x: float, y: float, z: float, speed: float = RUN_SPEED,
                  mover: int | None = None, start: tuple | None = None) -> dict:
    """Run in a straight line to (x, y, z): face, start forward, heartbeats, stop. `mover`/`start`: drive the
    vehicle the character controls (its guid and position) instead of walking."""
    if s.state != "in_world" or not s.character:
        raise WorldError("not in the world")
    p = s.position
    x0, y0, z0 = start if start else (p["x"], p["y"], p["z"])
    dist = math.dist((x0, y0, z0), (x, y, z))
    if dist > MAX_MOVE_YARDS:
        raise WorldError(f"{dist:.0f} yards is too far for one move (max {MAX_MOVE_YARDS:.0f})")
    speed = max(1.0, min(float(speed), RUN_SPEED))
    o = math.atan2(y - y0, x - x0) % (2 * math.pi)
    g = mover or s.character.guid
    s.send("MSG_MOVE_SET_FACING", movement_packet("MSG_MOVE_SET_FACING", g, x0, y0, z0, o, 0, _ms(s)))
    s.send("MSG_MOVE_START_FORWARD", movement_packet("MSG_MOVE_START_FORWARD", g, x0, y0, z0, o, MOVEFLAG_FORWARD, _ms(s)))
    await s._w.drain()
    total = dist / speed
    t0 = time.monotonic()
    while True:
        await asyncio.sleep(HEARTBEAT_S)
        f = min(1.0, (time.monotonic() - t0) / total) if total else 1.0
        cx, cy, cz = x0 + (x - x0) * f, y0 + (y - y0) * f, z0 + (z - z0) * f
        if f >= 1.0:
            break
        s.send("MSG_MOVE_HEARTBEAT", movement_packet("MSG_MOVE_HEARTBEAT", g, cx, cy, cz, o, MOVEFLAG_FORWARD, _ms(s)))
        s.position.update(x=round(cx, 2), y=round(cy, 2), z=round(cz, 2), o=round(o, 3))
        await s._w.drain()
    s.send("MSG_MOVE_STOP", movement_packet("MSG_MOVE_STOP", g, x, y, z, o, 0, _ms(s)))
    await s._w.drain()
    s.position.update(x=round(x, 2), y=round(y, 2), z=round(z, 2), o=round(o, 3))
    s._event("moved", x=round(x, 2), y=round(y, 2), z=round(z, 2), yards=round(dist, 1), seconds=round(total, 1))
    return {"x": round(x, 2), "y": round(y, 2), "z": round(z, 2), "o": round(o, 3), "yards": round(dist, 1),
            "seconds": round(total, 1)}


async def move_path(s: WorldSession, points: list, speed: float = RUN_SPEED) -> dict:
    """Run along a path (points from the server's navmesh, e.g. mod-farsight /v1/path): face the first
    leg, start forward, heartbeats along the legs (facing each leg), stop at the last point."""
    if s.state != "in_world" or not s.character:
        raise WorldError("not in the world")
    p = s.position
    pts = [(p["x"], p["y"], p["z"])] + [tuple(map(float, q[:3])) for q in points]
    legs = [(a, b, math.dist(a, b)) for a, b in zip(pts, pts[1:]) if math.dist(a, b) > 0.05]
    if not legs:
        return {"x": p["x"], "y": p["y"], "z": p["z"], "o": p.get("o", 0.0), "yards": 0.0, "seconds": 0.0}
    dist = sum(d for _, _, d in legs)
    if dist > MAX_MOVE_YARDS * 1.5:
        raise WorldError(f"{dist:.0f} yards is too far for one move")
    speed = max(1.0, min(float(speed), RUN_SPEED))
    g = s.character.guid

    def heading(a, b):
        return math.atan2(b[1] - a[1], b[0] - a[0]) % (2 * math.pi)

    o = heading(legs[0][0], legs[0][1])
    x0, y0, z0 = pts[0]
    s.send("MSG_MOVE_SET_FACING", movement_packet("MSG_MOVE_SET_FACING", g, x0, y0, z0, o, 0, _ms(s)))
    s.send("MSG_MOVE_START_FORWARD", movement_packet("MSG_MOVE_START_FORWARD", g, x0, y0, z0, o, MOVEFLAG_FORWARD, _ms(s)))
    await s._w.drain()
    total = dist / speed
    t0 = time.monotonic()
    while True:
        await asyncio.sleep(HEARTBEAT_S)
        done = min(dist, (time.monotonic() - t0) * speed)
        if done >= dist:
            break
        acc = 0.0
        for a, b, d in legs:
            if acc + d >= done:
                f = (done - acc) / d
                cx, cy, cz = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f
                no = heading(a, b)
                break
            acc += d
        if abs(no - o) > 0.01:
            o = no
            s.send("MSG_MOVE_SET_FACING", movement_packet("MSG_MOVE_SET_FACING", g, cx, cy, cz, o, MOVEFLAG_FORWARD, _ms(s)))
        s.send("MSG_MOVE_HEARTBEAT", movement_packet("MSG_MOVE_HEARTBEAT", g, cx, cy, cz, o, MOVEFLAG_FORWARD, _ms(s)))
        s.position.update(x=round(cx, 2), y=round(cy, 2), z=round(cz, 2), o=round(o, 3))
        await s._w.drain()
    x, y, z = legs[-1][1]
    o = heading(legs[-1][0], legs[-1][1])
    s.send("MSG_MOVE_STOP", movement_packet("MSG_MOVE_STOP", g, x, y, z, o, 0, _ms(s)))
    await s._w.drain()
    s.position.update(x=round(x, 2), y=round(y, 2), z=round(z, 2), o=round(o, 3))
    s._event("moved", x=round(x, 2), y=round(y, 2), z=round(z, 2), yards=round(dist, 1), seconds=round(total, 1),
             points=len(legs))
    return {"x": round(x, 2), "y": round(y, 2), "z": round(z, 2), "o": round(o, 3), "yards": round(dist, 1),
            "seconds": round(total, 1), "points": len(legs)}


# QuestFailedReason (QuestDef.h)
QUEST_FAILED = {0: "dont_have_req", 1: "low_level", 6: "wrong_race", 7: "already_done", 12: "only_one_timed",
                13: "already_on", 16: "expansion", 18: "already_on", 21: "missing_items", 23: "not_enough_money",
                26: "daily_quests_remaining", 27: "cais", 29: "daily_quest_completed_today"}


async def quest_accept(s: WorldSession, npc: int, quest: int, wait: float = 1.5) -> dict:
    """CMSG_QUEST_GIVER_ACCEPT_QUEST (QuestHandler.cpp HandleQuestgiverAcceptQuestOpcode). The server answers
    only on failure, so: ok unless QUEST_INVALID / QUEST_FAILED comes back within `wait` seconds."""
    w = Writer().u32(quest).guid_mask(npc, 6, 0).bit(0).guid_mask(npc, 2, 7, 5, 4, 3, 1).guid_bytes(npc, 5, 4, 0, 1, 6, 2, 3, 7)
    s.send("CMSG_QUEST_GIVER_ACCEPT_QUEST", w.bytes())
    try:
        name, data = await s._expect("SMSG_QUESTGIVER_QUEST_INVALID", "SMSG_QUESTGIVER_QUEST_FAILED", timeout=wait)
    except (WorldError, asyncio.TimeoutError):
        return {"quest": quest, "ok": True, "result": "sent"}
    code = int.from_bytes(data[1:5], "little") if name.endswith("INVALID") and len(data) >= 5 else None
    return {"quest": quest, "ok": False, "result": name.removeprefix("SMSG_QUESTGIVER_").lower(), "code": code,
            "reason": QUEST_FAILED.get(code) if code is not None else None}


async def quest_complete(s: WorldSession, npc: int, quest: int, reward: int = 0, timeout: float = 5) -> dict:
    """Hand in a quest at an NPC: COMPLETE_QUEST, then (after REQUEST_ITEMS) REQUEST_REWARD, then on
    OFFER_REWARD CHOOSE_REWARD with `reward` (an item id in 5.4.8, 0 for none). Done on QUEST_COMPLETE."""
    me = s.character.guid
    w = Writer().u32(quest).guid_mask(npc, 4, 2, 1, 5, 6, 7, 3).bit(0).guid_mask(npc, 0).guid_bytes(npc, 0, 2, 1, 4, 3, 6, 7, 5)
    s.send("CMSG_QUEST_GIVER_COMPLETE_QUEST", w.bytes())
    steps = []
    fails = ("SMSG_QUESTGIVER_QUEST_INVALID", "SMSG_QUESTGIVER_QUEST_FAILED")
    try:
        name, data = await s._expect("SMSG_QUESTGIVER_REQUEST_ITEMS", "SMSG_QUESTGIVER_OFFER_REWARD", *fails, timeout=timeout)
        steps.append(name)
        if name == "SMSG_QUESTGIVER_REQUEST_ITEMS":
            w = Writer().u32(quest).guid_mask(npc, 6, 3, 1, 2, 4, 0, 5, 7).guid_bytes(npc, 3, 0, 7, 6, 2, 1, 5, 4)
            s.send("CMSG_QUEST_GIVER_REQUEST_REWARD", w.bytes())
            name, data = await s._expect("SMSG_QUESTGIVER_OFFER_REWARD", *fails, timeout=timeout)
            steps.append(name)
        if name in fails:
            return {"quest": quest, "ok": False, "result": name.removeprefix("SMSG_QUESTGIVER_").lower(), "steps": steps}
        w = Writer().u32(reward).u32(quest).guid_mask(npc, 2, 6, 0, 5, 1, 3, 7, 4).guid_bytes(npc, 1, 2, 5, 7, 0, 3, 6, 4)
        s.send("CMSG_QUEST_GIVER_CHOOSE_REWARD", w.bytes())
        name, data = await s._expect("SMSG_QUESTGIVER_QUEST_COMPLETE", *fails, timeout=timeout)
        steps.append(name)
    except (WorldError, asyncio.TimeoutError):
        return {"quest": quest, "ok": False, "result": "no_answer", "steps": steps}
    ok = name == "SMSG_QUESTGIVER_QUEST_COMPLETE"
    return {"quest": quest, "ok": ok, "result": "rewarded" if ok else name.removeprefix("SMSG_QUESTGIVER_").lower(),
            "steps": [x.removeprefix("SMSG_QUESTGIVER_").lower() for x in steps]}


async def face(s: WorldSession, o: float) -> dict:
    p = s.position
    s.send("MSG_MOVE_SET_FACING", movement_packet("MSG_MOVE_SET_FACING", s.character.guid, p["x"], p["y"], p["z"], o, 0, _ms(s)))
    await s._w.drain()
    s.position["o"] = round(o, 3)
    return {"o": round(o, 3)}


async def set_spec(s: WorldSession, tab: int) -> None:
    """Choose the specialization (CMSG_SET_PRIMARY_TALENT_TREE: its tab index 0-3 in ChrSpecialization order).
    The server takes it only while the character has no specialization (.reset talents clears it)."""
    s.send("CMSG_SET_PRIMARY_TALENT_TREE", struct.pack("<I", tab))
    await s._w.drain()


def set_selection(s: WorldSession, guid: int) -> None:
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (7, 6, 5, 4, 3, 2, 1, 0):
        w.bit(gb[i] != 0)
    for i in (0, 7, 3, 5, 1, 4, 6, 2):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_SET_SELECTION", w.bytes())


def parse_gossip(data: bytes) -> dict:
    r = Reader(data)
    nq = r.bits(19)
    qlens = []
    for _ in range(nq):
        r.bit()
        qlens.append(r.bits(9))
    m, v = [0] * 8, [0] * 8
    r.guid_mask(m, 5, 7, 4, 0)
    ng = r.bits(20)
    r.guid_mask(m, 6, 2)
    glens = [(r.bits(12), r.bits(12)) for _ in range(ng)]
    r.guid_mask(m, 3, 1)
    quests = []
    for ln in qlens:
        title = r.raw(ln).decode("utf-8", "replace")
        flags, level, icon, qid, _f2 = r.i32(), r.i32(), r.i32(), r.i32(), r.i32()
        quests.append({"quest": qid, "title": title, "level": level, "icon": icon})
    r.guid_bytes(m, v, 1, 0)
    options = []
    for box_len, msg_len in glens:
        money = r.i32()
        box = r.raw(box_len).decode("utf-8", "replace")
        idx = r.i32()
        coded = r.u8()
        text = r.raw(msg_len).decode("utf-8", "replace")
        icon = r.u8()
        options.append({"index": idx, "text": text, "icon": icon, "coded": bool(coded),
                        **({"box_money": money, "box_text": box} if money or box else {})})
    r.guid_bytes(m, v, 5, 3)
    menu = r.i32()
    r.guid_bytes(m, v, 2, 6, 4)
    r.i32()
    r.guid_bytes(m, v, 7)
    text_id = r.i32()
    return {"npc_guid": Reader.guid(v), "menu": menu, "text_id": text_id, "options": options, "quests": quests}


async def spell_click(s: WorldSession, guid: int) -> None:
    """Click an NPC with a spell click (CMSG_SPELLCLICK: board a vehicle, use a launcher, ...); no reply."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (7, 4, 0, 3, 6, 5):
        w.bit(gb[i] != 0)
    w.bit(False)                       # tryAutoDismount
    for i in (1, 2):
        w.bit(gb[i] != 0)
    for i in (6, 1, 5, 4, 7, 2, 3, 0):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_SPELLCLICK", w.bytes())
    await s._w.drain()


async def area_trigger(s: WorldSession, trigger: int, enter: bool = True) -> None:
    """Tell the server the character walked into (or out of) a client area trigger (AreaTrigger.dbc); no reply."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    w = Writer()
    w.u32(trigger)
    w.bit(True)
    w.bit(enter)
    s.send("CMSG_AREATRIGGER", w.bytes())
    await s._w.drain()


async def attack(s: WorldSession, guid: int) -> None:
    """Start auto attack on a unit (CMSG_ATTACKSWING: mask 6,5,7,0,3,1,4,2, bytes 6,7,1,3,2,0,4,5)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    set_selection(s, guid)
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (6, 5, 7, 0, 3, 1, 4, 2):
        w.bit(gb[i] != 0)
    for i in (6, 7, 1, 3, 2, 0, 4, 5):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_ATTACKSWING", w.bytes())
    await s._w.drain()


async def loot(s: WorldSession, guid: int, wait: float = 4.0) -> dict | None:
    """Open a corpse (CMSG_LOOT: mask 4,5,2,7,0,1,3,6, bytes 3,5,0,6,4,1,7,2) and read what is in it, without
    taking anything. None: the server showed no loot window (not lootable, not ours, too far)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (4, 5, 2, 7, 0, 1, 3, 6):
        w.bit(gb[i] != 0)
    for i in (3, 5, 0, 6, 4, 1, 7, 2):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    n0 = s.event_count
    s.send("CMSG_LOOT", w.bytes())
    await s._w.drain()
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait:
        for e in s.events_since(n0):
            if e.kind == "loot" and e.data["guid"] == guid:
                return e.data
        await asyncio.sleep(0.1)
    return None


async def set_difficulty(s: WorldSession, difficulty: int) -> None:
    """Choose the dungeon (1 normal, 2 heroic, 8 challenge) or raid (3-7, 9, 14) difficulty, outside the instance."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    w = Writer()
    w.u32(difficulty)
    s.send("CMSG_SET_DUNGEON_DIFFICULTY" if difficulty in (1, 2, 8) else "CMSG_SET_RAID_DIFFICULTY", w.bytes())
    await s._w.drain()


def parse_loot(data: bytes) -> dict:
    """SMSG_LOOT_RESPONSE as LootView::WriteData writes it: the corpse, its items, gold (copper), currencies."""
    r = Reader(data)
    g, gv, lg, lgv = [0] * 8, [0] * 8, [0] * 8, [0] * 8
    r.bit(); r.bit()
    r.guid_mask(g, 4)
    cur = r.bits(20)
    r.guid_mask(lg, 2, 3, 7, 1)
    r.guid_mask(g, 6, 7)
    gold = not r.bit()
    r.bit(); r.bit(); r.bit()
    r.guid_mask(g, 5)
    r.guid_mask(lg, 6)
    n = r.bits(19)
    r.guid_mask(lg, 0)
    for _ in range(n):
        r.bits(8)                         # slot type and flags
    r.guid_mask(g, 1, 0)
    for _ in range(cur):
        r.bits(3)
    r.guid_mask(lg, 5)
    r.guid_mask(g, 3)
    r.guid_mask(lg, 4)
    r.bit()
    r.guid_mask(g, 2)
    r.bits(10)                            # loot method, threshold
    items = []
    for _ in range(n):
        _suffix, count, item, _size, _situ, _prop, slot, _display = r.unpack("IIIIIIBI")
        items.append({"item": item, "count": count, "slot": slot})
    r.guid_bytes(lg, lgv, 2)
    money = r.u32() if gold else 0
    r.guid_bytes(lg, lgv, 7)
    r.guid_bytes(g, gv, 5)
    r.guid_bytes(lg, lgv, 3, 4)
    r.u8()                                # loot type
    r.guid_bytes(g, gv, 4)
    r.guid_bytes(lg, lgv, 5)
    currencies = []
    for _ in range(cur):
        count, _slot, cid = r.unpack("IBI")
        currencies.append({"currency": cid, "count": count})
    r.guid_bytes(g, gv, 2, 3)
    r.guid_bytes(lg, lgv, 1)
    r.guid_bytes(g, gv, 0)
    r.guid_bytes(lg, lgv, 0)
    r.guid_bytes(g, gv, 6, 7, 1)
    return {"guid": Reader.guid(gv), "items": items, "gold": money, "currencies": currencies}


async def attack_stop(s: WorldSession) -> None:
    """Stop auto attack (CMSG_ATTACKSTOP, no body)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    s.send("CMSG_ATTACKSTOP", b"")
    await s._w.drain()


async def vehicle_exit(s: WorldSession) -> None:
    """Leave the vehicle (CMSG_REQUEST_VEHICLE_EXIT, no body); the seat must allow it."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    s.send("CMSG_REQUEST_VEHICLE_EXIT", b"")
    await s._w.drain()


async def gossip_hello(s: WorldSession, guid: int) -> dict:
    if s.state != "in_world":
        raise WorldError("not in the world")
    set_selection(s, guid)
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (2, 4, 0, 3, 6, 7, 5, 1):
        w.bit(gb[i] != 0)
    for i in (4, 7, 1, 0, 5, 3, 6, 2):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_GOSSIP_HELLO", w.bytes())
    await s._w.drain()
    try:
        name, data = await s._expect("SMSG_GOSSIP_MESSAGE", "SMSG_QUESTGIVER_QUEST_DETAILS", "SMSG_LIST_INVENTORY",
                                     "SMSG_TRAINER_LIST", "SMSG_SHOW_BANK", "SMSG_BINDER_CONFIRM",
                                     "SMSG_AUCTION_HELLO", "SMSG_SHOW_TAXI_NODES",
                                     "SMSG_QUESTGIVER_REQUEST_ITEMS", "SMSG_QUESTGIVER_OFFER_REWARD",
                                     "SMSG_QUESTGIVER_QUEST_LIST", timeout=5)
    except WorldError:
        raise WorldError("no answer (not in reach, not a gossip NPC, or the NPC is busy)") from None
    if name == "SMSG_GOSSIP_MESSAGE":
        return {"opened": "gossip", **parse_gossip(data)}
    return {"opened": name.removeprefix("SMSG_").lower()}


async def gossip_select(s: WorldSession, guid: int, menu: int, index: int, code: str = "") -> dict:
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    code_b = code.encode()[:255]
    w = Writer().u32(index).u32(menu)
    for i in (3, 0, 1, 4, 7, 5, 6):
        w.bit(gb[i] != 0)
    w.bits(len(code_b), 8)
    w.bit(gb[2] != 0)
    pkt = w.bytes()
    for i in (7, 3, 4, 6, 0, 5):
        if gb[i]:
            pkt += bytes([gb[i] ^ 1])
    pkt += code_b
    for i in (2, 1):
        if gb[i]:
            pkt += bytes([gb[i] ^ 1])
    s.send("CMSG_GOSSIP_SELECT_OPTION", pkt)
    await s._w.drain()
    try:
        name, data = await s._expect("SMSG_GOSSIP_MESSAGE", "SMSG_GOSSIP_COMPLETE", "SMSG_QUESTGIVER_QUEST_DETAILS",
                                     "SMSG_LIST_INVENTORY", "SMSG_TRAINER_LIST", "SMSG_SHOW_BANK", timeout=5)
    except WorldError:
        return {"selected": index, "answer": None}
    if name == "SMSG_GOSSIP_MESSAGE":
        return {"selected": index, "answer": "gossip", **parse_gossip(data)}
    return {"selected": index, "answer": name.removeprefix("SMSG_").lower()}


def _petition_guid(item_low: int) -> int:
    return item_low | (0x400 << 52)     # a charter is an item; its guid names the petition


async def petition_buy(s: WorldSession, npc: int, name: str) -> None:
    """Buy a guild charter from a guild registrar in reach (PetitionsHandler.cpp HandlePetitionBuyOpcode); no reply."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    name_b = name.encode()[:127]
    w = Writer().guid_mask(npc, 5, 2, 3).bits(len(name_b), 7).guid_mask(npc, 4, 1, 7, 0, 6)
    w.raw(name_b).guid_bytes(npc, 1, 7, 4, 6, 0, 5, 2, 3)
    s.send("CMSG_PETITION_BUY", w.bytes())
    await s._w.drain()


async def petition_offer(s: WorldSession, item_low: int, player: int) -> None:
    """Ask a player to sign the charter (HandleOfferPetitionOpcode); no reply."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    p, t = _petition_guid(item_low), player
    w = Writer().u32(0)
    for g, order in ((t, (4, 1)), (p, (2,)), (t, (6,)), (p, (1,)), (t, (2,)), (p, (4,)), (t, (3, 7)), (p, (0, 6)),
                     (t, (5, 0)), (p, (3, 5, 7))):
        w.guid_mask(g, *order)
    w.flush()
    for g, order in ((t, (7,)), (p, (1, 4, 2)), (t, (6,)), (p, (3, 0, 5)), (t, (0, 2, 5, 3, 4)), (p, (7,)), (t, (1,)),
                     (p, (6,))):
        w.guid_bytes(g, *order)
    s.send("CMSG_OFFER_PETITION", w.bytes())
    await s._w.drain()


async def petition_turn_in(s: WorldSession, item_low: int) -> dict:
    """Hand in the signed charter (HandleTurnInPetitionOpcode)."""
    p = _petition_guid(item_low)
    s.send("CMSG_TURN_IN_PETITION",
           Writer().guid_mask(p, 1, 2, 3, 0, 5, 7, 4, 6).guid_bytes(p, 2, 1, 4, 6, 0, 7, 5, 3).bytes())
    await s._w.drain()
    try:
        _, data = await s._expect("SMSG_TURN_IN_PETITION_RESULTS", timeout=5)
    except WorldError:
        return {"result": "no answer (guild name taken or not valid?)"}
    code = Reader(data).bits(4)
    return {"result": {0: "ok", 2: "already in a guild", 4: "needs more signatures"}.get(code, f"code {code}")}


async def bg_join(s: WorldSession, bg_type: int) -> dict:
    """Queue alone for a battleground by its type id, 32 = random (HandleBattlemasterJoinOpcode)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    g = bg_type
    w = Writer().u32(0).u32(0).guid_mask(g, 1, 7, 0, 3).bit(0).guid_mask(g, 4).bit(1).guid_mask(g, 6, 2, 5)
    w.flush().guid_bytes(g, 7, 2, 4, 5, 0, 6, 3, 1)
    s.send("CMSG_BATTLEMASTER_JOIN", w.bytes())
    await s._w.drain()
    try:
        name, _ = await s._expect("SMSG_BATTLEFIELD_STATUS_QUEUED", "SMSG_BATTLEFIELD_STATUS_FAILED",
                                  "SMSG_BATTLEFIELD_STATUS_NEEDCONFIRMATION", timeout=5)
    except WorldError:
        return {"result": "no answer"}
    return {"result": name.removeprefix("SMSG_BATTLEFIELD_STATUS_").lower()}


async def bg_port(s: WorldSession, enter: bool, slot: int = 0) -> None:
    """Take the invitation of a queue slot, or leave the queue (HandleBattleFieldPortOpcode)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    s.send("CMSG_BATTLEFIELD_PORT", Writer().bit(enter).u32(slot).u32(0).u32(0).bits(0, 8).bytes())
    await s._w.drain()


async def bg_leave(s: WorldSession) -> None:
    """Leave the battleground the character is in (HandleBattlefieldLeaveOpcode)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    s.send("CMSG_BATTLEFIELD_LEAVE", bytes(8))
    await s._w.drain()


async def object_use(s: WorldSession, guid: int) -> None:
    """Click a game object (CMSG_GAME_OBJ_REPORT_USE: mask 6,1,3,4,0,5,7,2); no reply."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (6, 1, 3, 4, 0, 5, 7, 2):
        w.bit(gb[i] != 0)
    for i in (0, 1, 6, 2, 3, 4, 5, 7):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_GAME_OBJ_REPORT_USE", w.bytes())
    await s._w.drain()


async def loot_take(s: WorldSession, guid: int, slots: list[int]) -> None:
    """Take the items in these slots of the open loot window (CMSG_AUTOSTORE_LOOT_ITEM)."""
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    w.bits(len(slots), 23)
    for _ in slots:
        for i in (2, 7, 0, 6, 5, 3, 1, 4):
            w.bit(gb[i] != 0)
    w.flush()
    for slot in slots:
        for i in (0, 4, 1, 7, 6, 5, 3, 2):
            if gb[i]:
                w.u8(gb[i] ^ 1)
        w.u8(slot)
    s.send("CMSG_AUTOSTORE_LOOT_ITEM", w.bytes())
    await s._w.drain()


async def loot_release(s: WorldSession, guid: int) -> None:
    """Close the loot window (CMSG_LOOT_RELEASE: mask 7,4,2,3,0,5,6,1, bytes 0,6,4,2,5,3,7,1)."""
    gb = [(guid >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    for i in (7, 4, 2, 3, 0, 5, 6, 1):
        w.bit(gb[i] != 0)
    for i in (0, 6, 4, 2, 5, 3, 7, 1):
        if gb[i]:
            w.u8(gb[i] ^ 1)
    s.send("CMSG_LOOT_RELEASE", w.bytes())
    await s._w.drain()


async def cast(s: WorldSession, spell: int, target: int = 0, wait: float = 6.0, on_object: bool = False) -> dict:
    """Cast a spell on a unit (target GUID) or with no explicit target (self / no target).

    The answer is the server's: SMSG_CAST_FAILED for this cast (ok:false, its reason), or SMSG_SPELL_GO
    for it (ok:true, result "cast", with the units hit and missed). Both carry the cast counter we sent,
    so other spells (triggered ones, the pet's) are never mistaken for this one. Cast-time spells answer
    when the cast finishes, channels when they start. Nothing within `wait` seconds: ok:false,
    result "no_answer" (the server dropped the cast without saying why, or it was interrupted)."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    if target and not on_object:
        set_selection(s, target)
    n = (getattr(s, "_cast_count", 0) % 255) + 1     # 1..255: the server treats 0 as "no client cast"
    s._cast_count = n
    tb = [(target >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    w.bit(0)              # fake bit
    w.bit(1)              # no target string
    w.bit(0)              # fake bit
    w.bit(0)              # has cast count
    w.bit(0)              # no src location
    w.bit(0)              # no dest location
    w.bit(0)              # has spell id
    w.bits(0, 2)          # research data count
    w.bit(0)              # has target mask
    w.bit(1)              # no missile speed
    w.bit(1)              # no glyph index
    w.bit(0)              # no movement
    w.bit(1)              # no elevation
    w.bit(1)              # no cast flags
    for i in (5, 4, 2, 7, 1, 6, 3, 0):
        w.bit(tb[i] != 0)
    for _ in range(8):    # item target guid: empty
        w.bit(0)
    w.bits((0x800 if on_object else 0x2) if target else 0x0, 20)   # TARGET_FLAG_GAMEOBJECT, _UNIT or none
    for i in (3, 4, 7, 6, 2, 0, 1, 5):
        if tb[i]:
            w.u8(tb[i] ^ 1)
    w.u8(n).u32(spell)
    seen_from = s.event_count
    t0 = time.monotonic()
    s.send("CMSG_CAST_SPELL", w.bytes())
    await s._w.drain()
    deadline = t0 + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        for e in s.events_since(seen_from):
            if e.kind == "cast_failed" and (e.data.get("cast_count") == n or e.data.get("spell") == spell):
                return {"spell": spell, "ok": False, "result": e.data["result"]}
            if e.kind == "spell_go" and e.data.get("cast_count") == n:
                out = {"spell": spell, "ok": True, "result": "cast", "ms": int((time.monotonic() - t0) * 1000),
                       "hits": len(e.data["hits"]), "misses": e.data["misses"]}
                if e.data["spell"] != spell:
                    out["cast_as"] = e.data["spell"]    # the server cast a replacement (talent, glyph, spec)
                return out
    return {"spell": spell, "ok": False, "result": "no_answer"}


async def use_item(s: WorldSession, bag: int, slot: int, item_guid: int, spell: int, target: int = 0,
                   wait: float = 6.0) -> dict:
    """Use an item in the bags (CMSG_USE_ITEM, as SkyFire's ReadUseItemRequest reads it): bag 255 is the
    backpack (slot 23-38), bags 19-22 are the equipped bags (slot 0-35). `item_guid` is the full item GUID,
    `spell` the item's spell (the server casts the item's own spells; the id only names the cast). The answer
    is the cast's, as for `cast`: spell_go (ok) or cast_failed for our cast counter, else no_answer."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    if target:
        set_selection(s, target)
    n = (getattr(s, "_cast_count", 0) % 255) + 1
    s._cast_count = n
    ib = [(item_guid >> (8 * i)) & 0xFF for i in range(8)]
    tb = [(target >> (8 * i)) & 0xFF for i in range(8)]
    w = Writer()
    w.u8(slot).u8(bag)
    w.bit(1)              # no elevation
    w.bit(ib[6] != 0)
    w.bit(1)              # no target string
    w.bit(ib[1] != 0)
    w.bit(1)              # no cast flags
    w.bit(0)              # no dest location
    w.bit(ib[2] != 0)
    w.bit(ib[7] != 0)
    w.bit(ib[0] != 0)
    w.bit(0)              # has target mask
    w.bit(1)              # no missile speed
    w.bit(0)              # no movement
    w.bit(0)              # has cast count
    w.bit(0)              # has spell id
    w.bit(0)              # unknown
    w.bit(1)              # no glyph index
    w.bit(0)              # unknown
    w.bit(ib[4] != 0)
    w.bit(0)              # no src location
    w.bit(ib[3] != 0)
    w.bit(ib[5] != 0)
    w.bits(0, 2)          # research data count
    for i in (1, 0, 5, 3, 6, 4, 7, 2):
        w.bit(tb[i] != 0)
    for _ in range(8):    # item target guid: empty
        w.bit(0)
    w.bits(0x2 if target else 0x0, 20)   # TARGET_FLAG_UNIT or none
    for i in (0, 5, 6, 3, 4, 2, 1):
        if ib[i]:
            w.u8(ib[i] ^ 1)
    if ib[7]:
        w.u8(ib[7] ^ 1)
    w.u32(spell)
    for i in (1, 4, 3, 6, 2, 0, 7, 5):
        if tb[i]:
            w.u8(tb[i] ^ 1)
    w.u8(n)
    seen_from = s.event_count
    t0 = time.monotonic()
    s.send("CMSG_USE_ITEM", w.bytes())
    await s._w.drain()
    deadline = t0 + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        for e in s.events_since(seen_from):
            if e.kind == "cast_failed" and (e.data.get("cast_count") == n or e.data.get("spell") == spell):
                return {"spell": spell, "ok": False, "result": e.data["result"]}
            if e.kind == "equip_error":
                return {"spell": spell, "ok": False, "result": e.data.get("result", "equip_error")}
            if e.kind == "spell_go" and e.data.get("cast_count") == n:
                return {"spell": e.data["spell"], "ok": True, "result": "cast",
                        "ms": int((time.monotonic() - t0) * 1000), "hits": len(e.data["hits"]),
                        "misses": e.data["misses"]}
    seen = [(e.kind, e.data.get("spell"), e.data.get("cast_count")) for e in s.events_since(seen_from)
            if e.kind in ("spell_go", "cast_failed", "spell_start", "aura_applied", "equip_error")][:12]
    return {"spell": spell, "ok": False, "result": "no_answer", "cast_count": n, "seen": seen}


SPELL_MISS = {1: "miss", 2: "resist", 3: "dodge", 4: "parry", 5: "block", 6: "evade", 7: "immune", 8: "immune",
              9: "deflect", 10: "absorb", 11: "reflect"}


def parse_spell_go(data: bytes) -> dict:
    """SMSG_SPELL_GO as Spell::SendSpellGo writes it (5.4.8): caster, spell, cast counter, units hit
    and missed (with the miss type)."""
    r = Reader(data)
    cu, cg, tg, it, uk, st, dt = ([0] * 8 for _ in range(7))
    cuv, cgv, tgv, itv, ukv, stv, dtv = ([0] * 8 for _ in range(7))
    r.guid_mask(cu, 2)
    r.bit()                               # ammo display type (absent)
    has_src = r.bit()
    r.guid_mask(cg, 2)
    if has_src:
        r.guid_mask(st, 3, 7, 4, 2, 0, 6, 1, 5)
    r.guid_mask(cg, 6)
    has_dest_byte = not r.bit()
    r.guid_mask(cu, 7)
    extra = r.bits(20)
    miss_type_count = r.bits(25)
    miss_count = r.bits(24)
    r.guid_mask(cu, 1)
    r.guid_mask(cg, 0)
    r.bits(13)
    miss_m = []
    for _ in range(miss_count):
        m = [0] * 8
        r.guid_mask(m, 1, 3, 6, 4, 5, 2, 0, 7)
        miss_m.append(m)
    if extra:
        raise ValueError("SMSG_SPELL_GO with extra targets (not written by this core)")
    r.guid_mask(cu, 5)
    r.bit(); r.bit()                      # fake bits
    has_str = not r.bit()
    r.guid_mask(it, 7, 2, 1, 3, 6, 0, 5, 4)
    r.guid_mask(cg, 7)
    r.guid_mask(tg, 0, 6, 5, 7, 4, 2, 3, 1)
    runes_before = not r.bit()
    power_count = r.bits(21)
    r.guid_mask(cg, 1)
    has_pred_type = not r.bit()
    has_mask = not r.bit()
    r.guid_mask(cu, 3)
    str_len = r.bits(7) if has_str else 0
    r.bit(); r.bit(); r.bit()             # predicted heal, power data, cast immunities
    r.guid_mask(cu, 6)
    r.bit()                               # fake bit
    has_chain = r.bit()
    r.guid_mask(uk, 7, 6, 1, 2, 0, 5, 3, 4)
    has_delay = not r.bit()
    r.bit()                               # school immunities
    rune_passed = r.bits(3)
    r.guid_mask(cu, 0)
    miss_types = []
    for _ in range(miss_type_count):
        t = r.bits(4)
        if t == 11:
            r.bits(4)
        miss_types.append(t)
    if has_mask:
        r.bits(20)
    has_elev = not r.bit()
    runes_after = not r.bit()
    r.guid_mask(cg, 4)
    r.bit()                               # ammo display id (absent)
    has_dest = r.bit()
    r.guid_mask(cg, 5)
    hit_count = r.bits(24)
    if has_dest:
        r.guid_mask(dt, 0, 3, 2, 1, 4, 5, 6, 7)
    r.guid_mask(cu, 4)
    hit_m = []
    for _ in range(hit_count):
        m = [0] * 8
        r.guid_mask(m, 2, 7, 1, 6, 4, 5, 0, 3)
        hit_m.append(m)
    r.guid_mask(cg, 3)
    r.guid_bytes(tg, tgv, 5, 2, 1, 6, 0, 3, 4, 7)
    r.guid_bytes(it, itv, 5, 2, 0, 6, 7, 3, 1, 4)
    r.guid_bytes(cg, cgv, 2)
    hits = []
    for m in hit_m:
        v = [0] * 8
        r.guid_bytes(m, v, 0, 6, 2, 7, 5, 4, 3, 1)
        hits.append(Reader.guid(v))
    r.guid_bytes(uk, ukv, 6, 2, 7, 1, 4, 3, 5, 0)
    if has_delay:
        r.u32()
    r.u32()                               # spell go time
    misses = []
    for m, t in zip(miss_m, miss_types):
        v = [0] * 8
        r.guid_bytes(m, v, 4, 2, 0, 6, 7, 5, 1, 3)
        misses.append({"guid": Reader.guid(v), "type": SPELL_MISS.get(t, t)})
    if has_dest:
        r.f32(); r.f32()
        r.guid_bytes(dt, dtv, 4, 5, 7, 6, 1, 2)
        r.f32()
        r.guid_bytes(dt, dtv, 0, 3)
    r.guid_bytes(cg, cgv, 6)
    r.guid_bytes(cu, cuv, 7)
    r.guid_bytes(cg, cgv, 1)
    if has_chain:
        r.u32(); r.u32()
    r.u32()                               # cast flags
    if has_src:
        r.guid_bytes(st, stv, 2)
        r.f32(); r.f32()
        r.guid_bytes(st, stv, 6, 5, 1, 7)
        r.f32()
        r.guid_bytes(st, stv, 3, 0, 4)
    r.guid_bytes(cu, cuv, 6)
    if has_pred_type:
        r.u8()
    r.guid_bytes(cg, cgv, 4)
    r.guid_bytes(cu, cuv, 1)
    for _ in range(power_count):
        r.u8(); r.i32()
    if runes_after:
        r.u8()
    for _ in range(rune_passed):
        r.u8()
    if runes_before:
        r.u8()
    r.guid_bytes(cg, cgv, 0)
    if has_dest_byte:
        r.u8()
    cast_count = r.u8()
    r.guid_bytes(cg, cgv, 5)
    r.guid_bytes(cu, cuv, 2)
    r.guid_bytes(cg, cgv, 3)
    r.guid_bytes(cu, cuv, 5)
    if has_str:
        r.string(str_len)
    spell = r.u32()
    if has_elev:
        r.f32()
    r.guid_bytes(cu, cuv, 0, 3, 4)
    r.guid_bytes(cg, cgv, 7)
    return {"caster": Reader.guid(cuv), "spell": spell, "cast_count": cast_count, "target": Reader.guid(tgv),
            "hits": hits, "misses": misses}


def parse_item_push(data: bytes) -> dict:
    """SMSG_ITEM_PUSH_RESULT as Player::SendNewItem writes it."""
    r = Reader(data)
    im, iv, pm, pv = [0] * 8, [0] * 8, [0] * 8, [0] * 8
    flags = {}
    for k in ("i2", "p4", "i5", "chat", "p1", "received", "i4", "p6", "p5", "p7", "p0", "i0", "i7", "p2", "i6",
              "bonus", "p3", "i1", "created", "i3"):
        b = r.bit()
        if k[0] in "ip" and k[1:].isdigit():
            (im if k[0] == "i" else pm)[int(k[1])] = b
        else:
            flags[k] = b
    r.guid_bytes(pm, pv, 1)
    r.guid_bytes(im, iv, 1)
    r.u32()
    r.guid_bytes(im, iv, 0)
    r.guid_bytes(pm, pv, 5, 2)
    r.u32()
    r.guid_bytes(im, iv, 7)
    r.u32()
    item = r.u32()
    r.i32()
    r.guid_bytes(im, iv, 6)
    r.u32()
    total = r.u32()
    r.guid_bytes(im, iv, 2)
    r.guid_bytes(pm, pv, 0)
    count = r.u32()
    return {"item": item, "count": count, "in_bags": total, "received": bool(flags["received"]),
            "created": bool(flags["created"])}


def parse_cast_failed(data: bytes) -> dict:
    r = Reader(data)
    spell, res, count = r.u32(), r.u32(), r.u8()
    return {"spell": spell, "result": SPELL_CAST_RESULTS.get(res, res), "cast_count": count}
