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


async def gm(s: WorldSession, command: str, wait: float = 1.5) -> list[str]:
    """Run a GM command as the session's character (the account must have the GM level for it). Returns the
    system messages the server sent back within `wait` seconds."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    n = len(s.events)
    await s.chat("say", "." + command.lstrip("."))
    await asyncio.sleep(wait)
    out = []
    for e in s.events[n:]:
        if e.kind == "chat" and e.data.get("type") == "system":
            out.append(re.sub(r"\|c[0-9a-fA-F]{8}|\|r|\|H[^|]*\|h|\|h", "", e.data.get("text", "")))
    return out


def autoequip(s: WorldSession, bag: int, slot: int) -> None:
    s.send("CMSG_AUTOEQUIP_ITEM", Writer().u8(slot).u8(bag).bytes())


def _ms(s: WorldSession) -> int:
    return int((time.monotonic() - s.started) * 1000)


async def move_to(s: WorldSession, x: float, y: float, z: float, speed: float = RUN_SPEED) -> dict:
    """Run in a straight line to (x, y, z): face, start forward, heartbeats, stop."""
    if s.state != "in_world" or not s.character:
        raise WorldError("not in the world")
    p = s.position
    x0, y0, z0 = p["x"], p["y"], p["z"]
    dist = math.dist((x0, y0, z0), (x, y, z))
    if dist > MAX_MOVE_YARDS:
        raise WorldError(f"{dist:.0f} yards is too far for one move (max {MAX_MOVE_YARDS:.0f})")
    speed = max(1.0, min(float(speed), RUN_SPEED))
    o = math.atan2(y - y0, x - x0) % (2 * math.pi)
    g = s.character.guid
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


async def face(s: WorldSession, o: float) -> dict:
    p = s.position
    s.send("MSG_MOVE_SET_FACING", movement_packet("MSG_MOVE_SET_FACING", s.character.guid, p["x"], p["y"], p["z"], o, 0, _ms(s)))
    await s._w.drain()
    s.position["o"] = round(o, 3)
    return {"o": round(o, 3)}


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
                                     "SMSG_TRAINER_LIST", "SMSG_SHOW_BANK", "SMSG_BINDER_CONFIRM", timeout=5)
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


async def cast(s: WorldSession, spell: int, target: int = 0, wait: float = 2.0) -> dict:
    """Cast a spell on a unit (target GUID) or with no explicit target (self / no target). The answer is
    SMSG_CAST_FAILED for this spell, or 'sent' when the server raised no error within `wait` seconds."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    if target:
        set_selection(s, target)
    s._cast_count = (getattr(s, "_cast_count", 0) + 1) & 0xFF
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
    w.bits(0x2 if target else 0x0, 20)   # TARGET_FLAG_UNIT or none
    for i in (3, 4, 7, 6, 2, 0, 1, 5):
        if tb[i]:
            w.u8(tb[i] ^ 1)
    w.u8(s._cast_count).u32(spell)
    seen_from = len(s.events)
    s.send("CMSG_CAST_SPELL", w.bytes())
    await s._w.drain()
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(0.1)
        for e in s.events[seen_from:]:
            if e.kind == "cast_failed" and e.data.get("spell") == spell:
                return {"spell": spell, "ok": False, "result": e.data["result"]}
    return {"spell": spell, "ok": True, "result": "sent"}


def parse_cast_failed(data: bytes) -> dict:
    r = Reader(data)
    spell, res, count = r.u32(), r.u32(), r.u8()
    return {"spell": spell, "result": SPELL_CAST_RESULTS.get(res, res), "cast_count": count}
