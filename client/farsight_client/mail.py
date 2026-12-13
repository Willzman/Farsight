"""Mail over the game protocol (5.4.8, layouts from the fork's MailHandler.cpp). With a mailbox guid the
character must stand at that mailbox; with mailbox 0 only a mod-farsight-remote session may list mail
and take items/money from auction house mail."""
from __future__ import annotations

import struct

from .bits import Reader, Writer
from .world import WorldError, WorldSession

MAIL_TYPES = {0: "normal", 2: "auction", 3: "creature", 4: "gameobject", 5: "calendar", 6: "blackmarket"}
MAIL_ERRORS = {0: "ok", 1: "equip error", 2: "cannot send to self", 3: "not enough money", 4: "recipient not found",
               5: "not your team", 6: "internal error", 14: "disabled for trial", 15: "recipient cap reached",
               16: "cant send wrapped cod", 17: "mail and chat suspended", 18: "too many attachments",
               19: "mail attachment invalid", 21: "item has expired"}
GO_HIGH = 0xF11


def gameobject_guid(spawn: int, entry: int) -> int:
    return spawn | (entry << 32) | (GO_HIGH << 52)


def _mailbox(w: Writer, guid: int, mask, order) -> None:
    w.guid_mask(guid, *mask).flush()
    w.guid_bytes(guid, *order)


async def mail_list(s: WorldSession, mailbox: int = 0) -> dict:
    w = Writer()
    _mailbox(w, mailbox, (6, 3, 7, 5, 4, 1, 2, 0), (7, 1, 6, 5, 4, 2, 3, 0))
    s.send("CMSG_GET_MAIL_LIST", w.bytes())
    await s._w.drain()
    _, data = await s._expect("SMSG_MAIL_LIST_RESULT", timeout=15)
    return parse_mail_list(data)


def parse_mail_list(data: bytes) -> dict:
    r = Reader(data)
    total = r.u32()
    count = r.bits(18)
    heads = []
    for _ in range(count):
        has_sender = r.bit()
        subj_len, body_len = r.bits(8), r.bits(13)
        r.bit(); r.bit()
        n_items = r.bits(17)
        r.bit()  # has guid
        g = [0] * 8
        r.guid_mask(g, 2, 6, 7, 0, 5, 3, 1, 4)
        for _ in range(n_items):
            r.bit()
        heads.append((has_sender, subj_len, body_len, n_items, g))
    mails = []
    for has_sender, subj_len, body_len, n_items, g in heads:
        items = []
        for _ in range(n_items):
            item_guid, _u4, charges, dur, _u0 = r.unpack("IIIII")
            r.raw(8 * 12)  # enchantments
            _suffix, rand_prop, _maxdur, cnt = r.unpack("IiII")
            slot = r.u8()
            entry = r.u32()
            items.append({"item_guid": item_guid, "item": entry, "count": cnt, "slot": slot})
        body = r.string(body_len)
        mid = r.u32()
        gv = [0] * 8
        r.guid_bytes(g, gv, 4, 0, 5, 3, 1, 7, 2, 6)
        template = r.u32()
        cod = r.u64()
        subject = r.string(subj_len)
        _stationery = r.u32()
        days = r.f32()
        money = r.u64()
        checked = r.u32()
        sender = r.u32() if has_sender else (Reader.guid(gv) & 0xFFFFFFFF)
        mtype = r.u8()
        r.u32()
        mails.append({"id": mid, "type": MAIL_TYPES.get(mtype, mtype), "sender": sender, "subject": subject,
                      "body": body[:500], "money": money, "cod": cod, "items": items,
                      "expires_days": round(days, 2), "read": bool(checked & 1), "template": template})
    if r.left():
        raise WorldError(f"mail list: {r.left()} bytes left over (layout mismatch)")
    return {"total": total, "count": count, "mails": mails}


async def _result(s: WorldSession) -> dict:
    _, data = await s._expect("SMSG_SEND_MAIL_RESULT", timeout=15)
    mid, equip, err, action, item_guid, count = struct.unpack_from("<IIIIII", data)
    out = {"ok": err == 0, "mail": mid, "result": MAIL_ERRORS.get(err, err),
           "action": {0: "send", 1: "money_taken", 2: "item_taken", 3: "returned", 4: "deleted", 5: "made_copy"}.get(action, action)}
    if equip:
        out["equip_error"] = equip
    if item_guid:
        out["item_guid"] = item_guid
    return out


async def take_money(s: WorldSession, mail_id: int, money: int, mailbox: int = 0) -> dict:
    w = Writer().u32(mail_id).u64(money)
    _mailbox(w, mailbox, (7, 6, 3, 2, 4, 5, 0, 1), (7, 1, 4, 0, 3, 2, 6, 5))
    s.send("CMSG_MAIL_TAKE_MONEY", w.bytes())
    await s._w.drain()
    return await _result(s)


async def take_item(s: WorldSession, mail_id: int, item_guid: int, mailbox: int = 0) -> dict:
    w = Writer().u32(mail_id).u32(item_guid)
    _mailbox(w, mailbox, (6, 5, 2, 3, 0, 1, 4, 7), (0, 1, 4, 2, 5, 6, 3, 7))
    s.send("CMSG_MAIL_TAKE_ITEM", w.bytes())
    await s._w.drain()
    return await _result(s)
