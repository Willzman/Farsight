"""Auction House over the game protocol (5.4.8, layouts from the fork's AuctionHouseHandler.cpp and
AuctionEntry::BuildAuctionInfo). Away from an auctioneer this works only for a remote session that
mod-farsight-remote accepted; the auctioneer guid is then 0 and the server uses the faction's house."""
from __future__ import annotations

import struct

from .bits import Reader, Writer
from .world import WorldError, WorldSession

ALL = 0xFFFFFFFF
RESULT = {0: "ok", 1: "inventory", 2: "database error", 3: "not enough money", 4: "item not found",
          5: "higher bid", 7: "bid increment", 10: "own auction", 13: "restricted account"}
ACTION = {0: "sell", 1: "cancel", 2: "bid"}


def _auction(r: Reader) -> dict:
    aid, entry = r.u32(), r.u32()
    ench = [r.unpack("III") for _ in range(8)]  # PROP_ENCHANTMENT_SLOT_0 = 8 in the fork
    _unk, rand_prop, suffix, count, charges, _unk2 = r.unpack("iiIIII")
    owner, start_bid, min_outbid, buyout = r.unpack("QQQQ")
    left_ms = r.u32()
    bidder, bid = r.unpack("QQ")
    out = {"id": aid, "item": entry, "count": count, "owner_guid": owner & 0xFFFFFFFF, "start_bid": start_bid,
           "bid": bid, "min_outbid": min_outbid, "buyout": buyout, "time_left_s": left_ms // 1000,
           "has_bidder": bool(bidder)}
    if rand_prop:
        out["random_property"] = rand_prop
        out["suffix_factor"] = suffix
    enchants = [e[0] for e in ench if e[0]]
    if enchants:
        out["enchants"] = enchants
    if charges:
        out["charges"] = charges
    return out


async def list_items(s: WorldSession, search: str = "", page: int = 0, item_class: int = ALL,
                     subclass: int = ALL, inv_type: int = ALL, quality: int = ALL, level_min: int = 0,
                     level_max: int = 0, usable: bool = False, exact: bool = False) -> dict:
    """One page (50 auctions) of CMSG_AUCTION_LIST_ITEMS."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    sb = search.encode()
    if len(sb) > 255:
        raise WorldError("search text too long")
    w = Writer()
    w.u32(inv_type).u32(page * 50).u32(item_class).u8(0).u8(level_max).u8(level_min).u32(quality).u32(subclass).u32(0)
    w.bits(0, 4).bit(exact).bit(usable).bits(0, 2).bits(len(sb), 8).bits(0, 2).flush().raw(sb)
    s.send("CMSG_AUCTION_LIST_ITEMS", w.bytes())
    await s._w.drain()
    _, data = await s._expect("SMSG_AUCTION_LIST_RESULT", timeout=15)
    r = Reader(data)
    count = r.u32()
    auctions = [_auction(r) for _ in range(count)]
    total, delay = r.u32(), r.u32()
    if r.left():
        raise WorldError(f"auction list: {r.left()} bytes left over (layout mismatch)")
    return {"page": page, "count": count, "total": total, "search_delay_ms": delay, "auctions": auctions}


async def place_bid(s: WorldSession, auction_id: int, price: int) -> dict:
    """CMSG_AUCTION_PLACE_BID; price = the auction's buyout buys it out."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    if auction_id <= 0 or price <= 0:
        raise WorldError("auction id and price must be positive")
    w = Writer().u32(auction_id).u64(price).bits(0, 8).flush()
    s.send("CMSG_AUCTION_PLACE_BID", w.bytes())
    await s._w.drain()
    _, data = await s._expect("SMSG_AUCTION_COMMAND_RESULT", timeout=15)
    return parse_command_result(data)


def parse_command_result(data: bytes) -> dict:
    r = Reader(data)
    r.bits(3)
    m = [0] * 8
    r.guid_mask(m, 1, 4, 0, 6, 3, 5, 2, 7)
    v = [0] * 8
    r.guid_bytes(m, v, 3, 0, 7, 1, 4, 6, 5, 2)
    err, action, aid, _bag = struct.unpack_from("<IIII", data, r.pos)
    return {"ok": err == 0, "result": RESULT.get(err, err), "action": ACTION.get(action, action), "auction": aid}


ITEM_HIGH = 0x400


def item_guid(low: int) -> int:
    return low | (ITEM_HIGH << 52)


async def sell_item(s: WorldSession, item_low_guid: int, count: int, bid: int, buyout: int = 0,
                    hours: int = 12) -> dict:
    """CMSG_AUCTION_SELL_ITEM for one stack (item low guid from the bags). hours: 12, 24 or 48."""
    if s.state != "in_world":
        raise WorldError("not in the world")
    if hours not in (12, 24, 48) or bid <= 0 or count <= 0 or (buyout and buyout < bid):
        raise WorldError("hours 12/24/48, bid > 0, count > 0, buyout 0 or >= bid")
    g = item_guid(item_low_guid)
    w = Writer().u64(buyout).u64(bid).u32(hours * 60)
    w.bit(0).bits(1, 5).bit(0)                    # auctioneer[3], item count, auctioneer[0]
    w.guid_mask(g, 4, 6, 2, 3, 5, 7, 1, 0)
    w.bits(0, 6)                                  # auctioneer 6, 2, 1, 4, 5, 7
    w.flush()
    w.guid_bytes(g, 3, 1)
    w.u32(count)
    w.guid_bytes(g, 6, 4, 5, 0, 2, 7)
    s.send("CMSG_AUCTION_SELL_ITEM", w.bytes())
    await s._w.drain()
    _, data = await s._expect("SMSG_AUCTION_COMMAND_RESULT", timeout=15)
    return parse_command_result(data)
