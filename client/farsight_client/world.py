"""Worldserver session for 5.4.8 (18414): connection handshake, header encryption, character list,
character create, enter world, keepalive, chat, logout. Packet layouts follow the SkyFire fork's
handlers (cited per function); nothing is written to any database: everything goes through the game
protocol, so the server applies its normal rules.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import struct
import time
from dataclasses import dataclass, field

from .bits import Reader, Writer
from .opcodes import CMSG, SMSG, SMSG_NAMES

log = logging.getLogger("farsight.client")

BUILD = 18414
SERVER_ENCRYPTION_KEY = bytes([0x08, 0xF1, 0x95, 0x9F, 0x47, 0xE5, 0xD2, 0xDB, 0xA1, 0x3D, 0x77, 0x8F, 0x3F, 0x3E, 0xE7, 0x00])
SERVER_DECRYPTION_KEY = bytes([0x40, 0xAA, 0xD3, 0x92, 0x26, 0x71, 0x43, 0x47, 0x3A, 0x31, 0x08, 0xA6, 0xE7, 0xDC, 0x98, 0x2A])
AUTH_CODES = {12: "ok", 13: "failed", 14: "reject", 15: "bad server proof", 16: "unavailable", 17: "system error",
              18: "billing error", 19: "billing expired", 20: "version mismatch", 21: "unknown account",
              22: "incorrect password", 23: "session expired", 24: "server shutting down", 25: "already logging in",
              26: "login server not found", 27: "wait queue", 28: "banned", 29: "already online", 30: "no time",
              31: "db busy", 32: "suspended", 33: "parental control", 34: "locked enforced"}
CHAR_CREATE_CODES = {47: "success", 48: "error", 49: "failed", 50: "name in use", 51: "disabled",
                     52: "pvp teams violation", 53: "server limit", 54: "account limit", 55: "server queue",
                     56: "only existing", 57: "expansion", 58: "expansion class", 59: "level requirement",
                     60: "unique class limit", 61: "character in guild", 62: "restricted race/class",
                     63: "character choose race", 64: "character arena leader", 65: "character deleted",
                     66: "character swap faction", 67: "character race only", 68: "character gold limit",
                     69: "force login"}
LOGIN_FAILED = {80: "failed", 81: "no world", 82: "duplicate character", 83: "no instances", 84: "disabled",
                85: "no character", 86: "locked for transfer", 87: "locked by billing", 88: "locked by mobile AH"}
CHAT_TYPES = {0: "system", 1: "say", 2: "party", 3: "raid", 4: "guild", 5: "officer", 6: "yell", 7: "whisper",
              9: "whisper_inform", 10: "emote", 11: "text_emote", 12: "monster_say", 14: "monster_yell",
              15: "monster_whisper", 16: "monster_emote", 17: "channel", 23: "afk", 24: "dnd",
              0x2C: "raid_warning", 0x2E: "raid_leader", 0x30: "party_leader",
              0x42: "instance", 0x43: "instance_leader"}
SEND_CHAT = {"say": "CMSG_MESSAGECHAT_SAY", "yell": "CMSG_MESSAGECHAT_YELL", "guild": "CMSG_MESSAGECHAT_GUILD",
             "officer": "CMSG_MESSAGECHAT_OFFICER", "party": "CMSG_MESSAGECHAT_PARTY",
             "instance": "CMSG_MESSAGECHAT_INSTANCE"}


class WorldError(Exception):
    pass


class ARC4:
    def __init__(self, key: bytes):
        s = list(range(256))
        j = 0
        for i in range(256):
            j = (j + s[i] + key[i % len(key)]) & 0xFF
            s[i], s[j] = s[j], s[i]
        self.s, self.i, self.j = s, 0, 0
        self.process(bytes(1024))  # ARC4-drop1024

    def process(self, data: bytes) -> bytes:
        s, i, j = self.s, self.i, self.j
        out = bytearray(len(data))
        for n, b in enumerate(data):
            i = (i + 1) & 0xFF
            j = (j + s[i]) & 0xFF
            s[i], s[j] = s[j], s[i]
            out[n] = b ^ s[(s[i] + s[j]) & 0xFF]
        self.i, self.j = i, j
        return bytes(out)


@dataclass
class Character:
    guid: int
    name: str
    level: int
    race: int
    class_id: int
    gender: int
    map: int
    zone: int
    x: float
    y: float
    z: float
    guild_guid: int = 0
    first_login: bool = False
    flags: int = 0

    def out(self) -> dict:
        return {"guid": self.guid & 0xFFFFFFFF, "full_guid": self.guid, "name": self.name, "level": self.level,
                "race": self.race, "class": self.class_id, "gender": self.gender, "map": self.map, "zone": self.zone,
                "x": round(self.x, 2), "y": round(self.y, 2), "z": round(self.z, 2),
                "in_guild": bool(self.guild_guid), "first_login": self.first_login, "flags": self.flags}


@dataclass
class Event:
    t: float
    kind: str
    data: dict = field(default_factory=dict)

    def out(self) -> dict:
        return {"t": int(self.t * 1000), "kind": self.kind, **self.data}


class WorldSession:
    """One game connection. Usage: await s.connect(); chars = await s.enum_characters();
    await s.enter_world(guid); await s.say("hi"); await s.logout(); await s.close()."""

    def __init__(self, host: str, port: int, account: str, session_key: bytes, realm_id: int,
                 on_event=None, max_events: int = 500, remote_secret: bytes | None = None):
        self.host, self.port = host, port
        self.account = account.upper()
        self.K = session_key
        self.realm_id = realm_id
        self.on_event = on_event
        # mod-farsight-remote: HMAC-SHA1(secret, auth digest || account) in the auth packet's unused bytes
        self._remote_secret = remote_secret
        self._r: asyncio.StreamReader | None = None
        self._w: asyncio.StreamWriter | None = None
        self._enc: ARC4 | None = None
        self._dec: ARC4 | None = None
        self._waiters: dict[int, list[asyncio.Future]] = {}
        self._reader_task: asyncio.Task | None = None
        self._ping_task: asyncio.Task | None = None
        self.started = time.monotonic()
        self.events: list[Event] = []
        self.events_trimmed = 0     # events dropped from the front of the list (it is capped)
        self.max_events = max_events
        self.counts: dict[str, int] = {}
        self.unknown_opcodes: dict[int, int] = {}
        self.parse_errors: dict = {}             # opcode -> (count, last error): handler bugs, not server ones
        # ids seen in incoming packets, per kind (spell, item, map) -> {id: [count, first opcode]}, for
        # checking against the client's own data files (the backend does that: the client has no DBCs)
        self.seen_ids: dict[str, dict[int, list]] = {"spell": {}, "item": {}, "map": {}}
        self.state = "new"
        self.character: Character | None = None
        self.position: dict | None = None
        self.error: str | None = None
        self.closed = asyncio.Event()
        self._ping_serial = 0
        self.last_rx = time.time()
        # buffs/debuffs on units we can see (SMSG_AURA_UPDATE): {unit guid: {slot: aura}}, aura["t"] =
        # monotonic time it was received (remaining = ms - elapsed)
        self.auras: dict[int, dict[int, dict]] = {}
        # spells other units were seen casting (SMSG_SPELL_GO): {(creature entry, spell): count}
        self.unit_casts: dict[tuple[int, int], int] = {}

    # ------------------------------------------------------------------ plumbing
    def _seen(self, kind: str, opcode: str, *ids: int) -> None:
        d = self.seen_ids[kind]
        for i in ids:
            if not i:
                continue
            if i in d:
                d[i][0] += 1
            elif len(d) < 20000:
                d[i] = [1, opcode]

    @property
    def event_count(self) -> int:
        """Events seen since the session started (keeps counting when old ones are trimmed)."""
        return self.events_trimmed + len(self.events)

    def events_since(self, count: int) -> list[Event]:
        """Events that came after event_count was `count` (use instead of len(events) / events[n:],
        which break once the capped list is full)."""
        return self.events[max(0, count - self.events_trimmed):]

    def _event(self, kind: str, **data) -> None:
        ev = Event(time.time(), kind, data)
        self.events.append(ev)
        if len(self.events) > self.max_events:
            drop = len(self.events) - self.max_events
            del self.events[:drop]
            self.events_trimmed += drop
        if self.on_event:
            try:
                self.on_event(self, ev)
            except Exception:  # noqa: BLE001
                log.exception("event callback failed")

    async def _read_exact(self, n: int) -> bytes:
        try:
            return await self._r.readexactly(n)
        except (asyncio.IncompleteReadError, ConnectionError) as e:
            raise WorldError("worldserver closed the connection") from e

    async def _read_packet(self) -> tuple[int, bytes]:
        if self._dec is None:
            size, op = struct.unpack("<HH", await self._read_exact(4))
            return op, await self._read_exact(size - 2)
        v = struct.unpack("<I", self._dec.process(await self._read_exact(4)))[0]
        size, op = v >> 13, v & 0x1FFF
        return op, await self._read_exact(size)

    def send(self, opcode: str | int, payload: bytes = b"") -> None:
        op = CMSG[opcode] if isinstance(opcode, str) else opcode
        if self._enc is None:
            hdr = struct.pack("<HI", len(payload) + 4, op)
        else:
            if len(payload) > 10236:
                raise WorldError("packet too large")
            hdr = self._enc.process(struct.pack("<I", (len(payload) << 13) | (op & 0x1FFF)))
        self._w.write(hdr + payload)

    async def _expect(self, *names: str, timeout: float = 20) -> tuple[str, bytes]:
        fut = asyncio.get_running_loop().create_future()
        ops = [SMSG[n] for n in names]
        for op in ops:
            self._waiters.setdefault(op, []).append(fut)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as e:
            raise WorldError(f"timed out waiting for {' / '.join(names)}") from e
        finally:
            for op in ops:
                lst = self._waiters.get(op, [])
                if fut in lst:
                    lst.remove(fut)

    async def _reader(self) -> None:
        try:
            while True:
                op, data = await self._read_packet()
                self.last_rx = time.time()
                name = SMSG_NAMES.get(op)
                if name:
                    self.counts[name] = self.counts.get(name, 0) + 1
                else:
                    self.unknown_opcodes[op] = self.unknown_opcodes.get(op, 0) + 1
                for fut in self._waiters.pop(op, []):
                    if not fut.done():
                        fut.set_result((name, data))
                try:
                    self._dispatch(name, data)
                except Exception as e:  # noqa: BLE001  (a parse error must not kill the session)
                    self._event("parse_error", opcode=name or op, error=str(e))
                    # kept apart from the capped event list: `farsight client packets` shows them
                    n, _ = self.parse_errors.get(name or op, (0, ""))
                    self.parse_errors[name or op] = (n + 1, f"{type(e).__name__}: {e}")
        except WorldError as e:
            if self.state not in ("closing", "closed"):
                self.error = str(e)
                self._event("disconnected", reason=str(e))
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            self._event("disconnected", reason=self.error)
            log.exception("reader failed")
        finally:
            self.state = "closed"
            self.closed.set()
            for lst in self._waiters.values():
                for fut in lst:
                    if not fut.done():
                        fut.set_exception(WorldError(self.error or "connection closed"))

    def _dispatch_new_world(self, data: bytes) -> None:
        if not self.character:
            return
        x, m, y, z, o = struct.unpack_from("<fIfff", data)
        self.send("MSG_MOVE_WORLDPORT_ACK", b"")
        self.position.update(map=m, x=round(x, 2), y=round(y, 2), z=round(z, 2), o=round(o, 3))
        self._event("teleported", map=m, x=round(x, 2), y=round(y, 2), z=round(z, 2), far=True)

    def _dispatch(self, name: str | None, data: bytes) -> None:
        if name == "SMSG_TIME_SYNC_REQUEST":
            counter = struct.unpack_from("<I", data)[0]
            ticks = int((time.monotonic() - self.started) * 1000) & 0xFFFFFFFF
            self.send("CMSG_TIME_SYNC_RESPONSE", struct.pack("<II", counter, ticks))
        elif name == "SMSG_MESSAGECHAT":
            self._event("chat", **parse_chat(data))
        elif name == "SMSG_PLAYED_TIME":
            # the answer to CMSG_REQUEST_PLAYED_TIME: actions.gm uses it as a barrier (the server handles a
            # session's chat and this request in order, so a command's output has all arrived before it)
            self._event("played_time")
        elif name == "SMSG_ATTACKSWING_ERROR":
            # Player::SendAttackSwingError: 2 bits
            err = Reader(data).bits(2)
            self._event("attack_error", error=("not_in_range", "bad_facing", "dead_target", "cant_attack")[err])
        elif name == "SMSG_ATTACKSTOP":
            # the server stopped the character's auto attack (invalid target, evade, out of reach ...)
            self._event("attack_stop")
        elif name == "SMSG_SEND_KNOWN_SPELLS":
            # Player::SendInitialSpells: bit, 22-bit count, then u32 spell ids
            r = Reader(data)
            r.bit()
            n = r.bits(22)
            self.known_spells = {r.u32() for _ in range(n)}
            self._seen("spell", name, *self.known_spells)
        elif name == "SMSG_LEARNED_SPELL":
            r = Reader(data)
            n = r.bits(22)
            r.bit()
            ids = [r.u32() for _ in range(n)]
            self.known_spells = getattr(self, "known_spells", set()) | set(ids)
            self._seen("spell", name, *ids)
            self._event("learned_spell", spells=ids)
        elif name == "SMSG_REMOVED_SPELL":
            # Player::removeSpell: 22-bit count, then u32 spell ids (a spec or talent reset)
            r = Reader(data)
            n = r.bits(22)
            ids = [r.u32() for _ in range(n)]
            self.known_spells = getattr(self, "known_spells", set()) - set(ids)
            self._event("removed_spell", spells=ids)
        elif name == "SMSG_ITEM_PUSH_RESULT":
            from .actions import parse_item_push
            ip = parse_item_push(data)
            self._seen("item", name, ip["item"])
            self._event("item_push", **ip)
        elif name == "SMSG_NEW_WORLD" and data:
            self._seen("map", name, struct.unpack_from("<fI", data)[1])
            self._dispatch_new_world(data)
        elif name == "SMSG_AUCTION_BIDDER_NOTIFICATION":
            # AuctionHouseHandler.cpp SendAuctionBidderNotification: won (bidder = us) or outbid (= new bidder)
            r = Reader(data)
            m, v = [0] * 8, [0] * 8
            r.guid_mask(m, 5, 4, 7, 6, 0, 1, 2, 3)
            r.guid_bytes(m, v, 7, 3)
            item = r.u32()
            r.guid_bytes(m, v, 1, 2)
            r.u32()  # house
            r.guid_bytes(m, v, 0)
            r.u32()
            r.guid_bytes(m, v, 5, 4, 6)
            r.u32()
            aid = r.u32()
            me = self.character.guid if self.character else -1
            self._seen("item", name, item)
            self._event("ah_won" if Reader.guid(v) == me else "ah_outbid", auction=aid, item=item)
        elif name == "SMSG_AUCTION_OWNER_NOTIFICATION":
            _z, aid, item, _z2, delay, bid = struct.unpack_from("<IIIIfQ", data)
            self._seen("item", name, item)
            self._event("ah_sold", auction=aid, item=item, price=bid, mail_delay_s=int(delay))
        elif name == "SMSG_MOVE_TELEPORT" and self.character:
            from .actions import read_movement, teleport_ack
            mv = read_movement("SMSG_MOVE_TELEPORT", data)
            teleport_ack(self, mv.get("counter", 0))
            self.position.update(x=round(mv["x"], 2), y=round(mv["y"], 2), z=round(mv["z"], 2),
                                 o=round(mv.get("o", 0.0), 3))
            self._event("teleported", **{k: self.position[k] for k in ("map", "x", "y", "z")})
        elif name == "SMSG_CLIENT_CONTROL_UPDATE" and data:
            # Player::SetClientControl: mask 2,7, allowMove, mask 0,3,6,5,1,4, bytes 1,5,7,4,2,6,3,0. The
            # character now moves this unit (a vehicle it drives), or itself again
            r = Reader(data)
            m, v = [0] * 8, [0] * 8
            r.guid_mask(m, 2, 7)
            allow = r.bit()
            r.guid_mask(m, 0, 3, 6, 5, 1, 4)
            r.guid_bytes(m, v, 1, 5, 7, 4, 2, 6, 3, 0)
            g = Reader.guid(v)
            me = self.character.guid if self.character else 0
            if allow:
                self.mover = None if g == me else g
            elif g == getattr(self, "mover", None):
                self.mover = None
            self._event("control", guid=g, allow=bool(allow), vehicle=g != me)
        elif name == "SMSG_INVENTORY_CHANGE_FAILURE" and data:
            from .actions import parse_equip_error
            self._event("equip_error", **parse_equip_error(data))
        elif name == "SMSG_CAST_FAILED":
            from .actions import parse_cast_failed
            cf = parse_cast_failed(data)
            self._seen("spell", name, cf["spell"])
            self._event("cast_failed", **cf)
        elif name == "SMSG_SPELL_GO" and self.character:
            from .actions import parse_spell_go
            try:
                go = parse_spell_go(data)
            except (ValueError, IndexError) as e:
                self._spell_go_errors = getattr(self, "_spell_go_errors", 0) + 1
                if self._spell_go_errors <= 3:
                    log.warning("SMSG_SPELL_GO parse: %s", e)
                return
            if go["caster"] >> 52 == 0xF13 or go["caster"] >> 52 == 0xF15:      # a creature or a vehicle
                k = ((go["caster"] >> 32) & 0xFFFFF, go["spell"])
                if k in self.unit_casts or len(self.unit_casts) < 5000:
                    self.unit_casts[k] = self.unit_casts.get(k, 0) + 1
            if go["caster"] == self.character.guid and go["cast_count"]:
                self._seen("spell", name, go["spell"])
                self._event("spell_go", spell=go["spell"], cast_count=go["cast_count"], hits=go["hits"],
                            misses=go["misses"])
        elif name == "SMSG_AURA_UPDATE" and self.character:
            from .auras import parse_aura_update
            try:
                up = parse_aura_update(data)
            except (ValueError, IndexError) as e:
                self._aura_errors = getattr(self, "_aura_errors", 0) + 1
                if self._aura_errors <= 3:
                    log.warning("SMSG_AURA_UPDATE parse: %s", e)
                return
            self._apply_auras(up)
        elif name == "SMSG_LOOT_RESPONSE" and data:
            from .actions import parse_loot
            self._event("loot", **parse_loot(data))
        elif name == "SMSG_RECEIVED_MAIL":
            self._event("new_mail")
        elif name == "SMSG_LOGOUT_COMPLETE":
            self._event("logged_out")
            self.state = "char_select"

    def _apply_auras(self, up: dict) -> None:
        unit = up["target"]
        slots = {} if up["all"] else self.auras.setdefault(unit, {})
        me = self.character.guid
        now = time.monotonic()
        for a in up["auras"]:
            old = slots.get(a["slot"])
            if a["remove"]:
                slots.pop(a["slot"], None)
                if old and (unit == me or old.get("caster") == me):
                    self._event("aura_removed", unit=unit, spell=old["spell"], caster=old.get("caster"))
                continue
            a = {k: v for k, v in a.items() if k != "remove"}
            a.setdefault("caster", unit)            # no caster guid: the unit cast it on itself
            a["t"] = now
            slots[a["slot"]] = a
            self._seen("spell", "SMSG_AURA_UPDATE", a["spell"])
            if (unit == me or a["caster"] == me) and (not old or old["spell"] != a["spell"]):
                self._event("aura_applied", unit=unit, spell=a["spell"], caster=a["caster"], stacks=a["stacks"],
                            ms=a.get("ms"))
        if up["all"]:
            self.auras[unit] = slots
        if len(self.auras) > 2000:
            for g in list(self.auras)[:500]:
                if g != me:
                    del self.auras[g]

    def auras_on(self, unit: int) -> list[dict]:
        """Auras on a unit as last seen, with the time left now (ms) for timed ones."""
        now = time.monotonic()
        out = []
        for slot, a in sorted((self.auras.get(unit) or {}).items()):
            x = {k: v for k, v in a.items() if k != "t"}
            if "ms" in a:
                x["left_ms"] = max(0, int(a["ms"] - (now - a["t"]) * 1000))
            x["mine"] = a.get("caster") == (self.character.guid if self.character else None)
            out.append(x)
        return out

    async def _pinger(self) -> None:
        # the server counts pings closer than 27 s apart as "over speed" and kicks after a few
        while True:
            await asyncio.sleep(30)
            self._ping_serial += 1
            self.send("CMSG_PING", struct.pack("<II", 50, self._ping_serial))
            await self._w.drain()

    # ------------------------------------------------------------------ steps
    async def connect(self, timeout: float = 20) -> dict:
        self.state = "connecting"
        self._r, self._w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), timeout)
        op, data = await asyncio.wait_for(self._read_packet(), timeout)
        if op != 0x4F57 or not data.startswith(b"RLD OF WARCRAFT CONNECTION - SERVER TO CLIENT"):
            raise WorldError(f"unexpected greeting (opcode 0x{op:04X})")
        greet = b"WORLD OF WARCRAFT CONNECTION - CLIENT TO SERVER\0"
        self._w.write(struct.pack("<H", len(greet)) + greet)
        await self._w.drain()
        op, data = await asyncio.wait_for(self._read_packet(), timeout)
        if op != SMSG["SMSG_AUTH_CHALLENGE"]:
            raise WorldError(f"expected SMSG_AUTH_CHALLENGE, got 0x{op:04X}")
        server_seed = data[2 + 32 + 1: 2 + 32 + 1 + 4]  # u16 0, 32 bytes seeds, u8 1, u32 seed
        client_seed = os.urandom(4)
        d = hashlib.sha1(self.account.encode() + bytes(4) + client_seed + server_seed + self.K).digest()
        mac = (hmac.new(self._remote_secret, d + self.account.encode(), hashlib.sha1).digest()
               if self._remote_secret else bytes(20))
        self._remote_secret = None
        w = Writer()
        w.raw(mac[:8])
        w.raw(bytes([d[18], d[14], d[3], d[4], d[0]]))
        w.u32(self.realm_id)
        w.raw(bytes([d[11]])).raw(client_seed).raw(bytes([d[19]]))
        w.u8(0).u8(0)
        w.raw(bytes([d[2], d[9], d[12]]))
        w.raw(mac[8:20])
        w.raw(bytes([d[16], d[5], d[6], d[8]]))
        w.u16(BUILD)
        w.raw(bytes([d[17], d[7], d[13], d[15], d[1], d[10]]))
        w.u32(0)  # addon data size: none
        w.bit(0).bits(len(self.account), 11).flush().raw(self.account.encode())
        self.send("CMSG_AUTH_SESSION", w.bytes())
        await self._w.drain()
        # from here every header is encrypted
        self._enc = ARC4(hmac.new(SERVER_DECRYPTION_KEY, self.K, hashlib.sha1).digest())
        self._dec = ARC4(hmac.new(SERVER_ENCRYPTION_KEY, self.K, hashlib.sha1).digest())
        self._reader_task = asyncio.create_task(self._reader())
        name, data = await self._expect("SMSG_AUTH_RESPONSE", timeout=timeout)
        ok = data[0] >> 7
        code = data[-1]
        if not ok:
            if code == 27:
                raise WorldError("in the login queue (server full)")
            raise WorldError(f"world login refused: {AUTH_CODES.get(code, code)}")
        self.state = "char_select"
        self._ping_task = asyncio.create_task(self._pinger())
        self._event("connected", realm=self.realm_id)
        return {"ok": True, "code": AUTH_CODES.get(code, code)}

    async def enum_characters(self) -> list[Character]:
        self.send("CMSG_ENUM_CHARACTERS")
        await self._w.drain()
        _, data = await self._expect("SMSG_ENUM_CHARACTERS_RESULT")
        return parse_enum(data)

    async def create_character(self, name: str, race: int, class_id: int, gender: int = 0, skin: int = 0,
                               face: int = 0, hair_style: int = 0, hair_color: int = 0, facial_hair: int = 0,
                               outfit: int = 0) -> str:
        # HandleCharCreateOpcode: outfit, hairStyle, class, skin, face, race, facialHair, gender, hairColor,
        # then bits(6) name length, bit (has template), name
        w = Writer()
        w.u8(outfit).u8(hair_style).u8(class_id).u8(skin).u8(face).u8(race).u8(facial_hair).u8(gender).u8(hair_color)
        nb = name.encode()
        w.bits(len(nb), 6).bit(0).flush().raw(nb)
        self.send("CMSG_CHAR_CREATE", w.bytes())
        await self._w.drain()
        _, data = await self._expect("SMSG_CHAR_CREATE")
        code = data[0]
        self._event("char_create", name=name, result=CHAR_CREATE_CODES.get(code, code))
        return CHAR_CREATE_CODES.get(code, str(code))

    async def enter_world(self, char: Character, timeout: float = 40) -> dict:
        # ReadPlayerLoginRequest: float, mask 1,4,7,3,2,6,5,0, bytes 5,1,0,6,2,4,7,3
        w = Writer()
        w.f32(1000.0)
        w.guid_mask(char.guid, 1, 4, 7, 3, 2, 6, 5, 0).flush()
        w.guid_bytes(char.guid, 5, 1, 0, 6, 2, 4, 7, 3)
        self.state = "logging_in"
        self.send("CMSG_PLAYER_LOGIN", w.bytes())
        await self._w.drain()
        name, data = await self._expect("SMSG_LOGIN_VERIFY_WORLD", "SMSG_CHARACTER_LOGIN_FAILED", timeout=timeout)
        if name == "SMSG_CHARACTER_LOGIN_FAILED":
            self.state = "char_select"
            raise WorldError(f"character login failed: {LOGIN_FAILED.get(data[0], data[0])}")
        x, o, y, m, z = _verify_world(data)
        self._seen("map", "SMSG_LOGIN_VERIFY_WORLD", m)
        self.character = char
        self.position = {"map": m, "x": round(x, 2), "y": round(y, 2), "z": round(z, 2), "o": round(o, 3)}
        self.state = "in_world"
        self.send("CMSG_LOADING_SCREEN_NOTIFY", Writer().u32(m).bit(0).bytes())
        await self._w.drain()
        self._event("entered_world", name=char.name, **self.position)
        return {"name": char.name, **self.position}

    async def party_invite(self, name: str) -> None:
        """CMSG_GROUP_INVITE (5.4.8 layout from SkyFire's HandleGroupInviteOpcode): same-realm invite by name."""
        if self.state != "in_world":
            raise WorldError("not in the world")
        nb = name.encode()
        if not 0 < len(nb) < 48:
            raise WorldError("bad name")
        w = Writer().u32(0).u8(0).u32(0)
        w.bit(0).bits(0, 9).bit(0).bits(len(nb), 9)       # guid[7], realm length, guid[3], name length
        w.bits(0, 6)                                         # guid 2,5,4,0,1,6 (no cross-realm guid)
        w.flush().raw(nb)                                    # realm name empty, then the member name
        self.send("CMSG_GROUP_INVITE", w.bytes())
        await self._w.drain()

    async def party_leave(self) -> None:
        """CMSG_GROUP_DISBAND: leave the group (as leader with 2 members, this disbands it)."""
        self.send("CMSG_GROUP_DISBAND", b"")
        await self._w.drain()

    async def chat(self, channel: str, text: str, to: str | None = None) -> None:
        tb = text.encode()
        if not 0 < len(tb) <= 255:
            raise WorldError("chat text must be 1-255 bytes")
        if self.state != "in_world":
            raise WorldError("not in the world")
        w = Writer().u32(0)  # LANG_UNIVERSAL: no skill needed
        if channel == "whisper":
            if not to:
                raise WorldError("whisper needs a target name")
            rb = to.encode()
            w.bits(len(tb), 8).bits(len(rb), 9).flush().raw(tb).raw(rb)
            self.send("CMSG_MESSAGECHAT_WHISPER", w.bytes())
        else:
            op = SEND_CHAT.get(channel)
            if not op:
                raise WorldError(f"unknown chat channel {channel!r}")
            w.bits(len(tb), 8).flush().raw(tb)
            self.send(op, w.bytes())
        await self._w.drain()
        self._event("chat_sent", channel=channel, text=text, **({"to": to} if to else {}))

    async def logout(self, timeout: float = 30) -> dict:
        if self.state != "in_world":
            return {"logged_out": False, "state": self.state}
        self.send("CMSG_LOGOUT_REQUEST")
        await self._w.drain()
        name, data = await self._expect("SMSG_LOGOUT_RESPONSE", timeout=10)
        reason = struct.unpack_from("<I", data)[0]
        if reason:
            raise WorldError(f"logout refused (reason {reason}, e.g. in combat or falling)")
        await self._expect("SMSG_LOGOUT_COMPLETE", timeout=timeout)
        self.state = "char_select"
        return {"logged_out": True}

    async def close(self) -> None:
        if self.state == "closed":
            return
        self.state = "closing"
        for t in (self._ping_task,):
            if t:
                t.cancel()
        if self._w:
            self._w.close()
            try:
                await asyncio.wait_for(self._w.wait_closed(), 5)
            except Exception:  # noqa: BLE001
                pass
        if self._reader_task:
            try:
                await asyncio.wait_for(self.closed.wait(), 5)
            except asyncio.TimeoutError:
                self._reader_task.cancel()
        self.state = "closed"

    def status(self) -> dict:
        return {"state": self.state, "account": self.account, "realm": self.realm_id,
                "character": self.character.name if self.character else None, "position": self.position,
                "error": self.error, "uptime_s": round(time.monotonic() - self.started),
                "last_packet_s": round(time.time() - self.last_rx, 1),
                "packets": sum(self.counts.values()), "unknown_opcodes": len(self.unknown_opcodes)}


def _verify_world(data: bytes):
    # SMSG_LOGIN_VERIFY_WORLD: x, orientation, y, map, z
    x, o, y, m, z = struct.unpack_from("<fffIf", data)
    return x, o, y, m, z


def parse_enum(data: bytes) -> list[Character]:
    """SMSG_ENUM_CHARACTERS_RESULT (WorldSession::HandleCharEnum + Player::BuildEnumData)."""
    r = Reader(data)
    restrictions = r.bits(21)
    count = r.bits(16)
    if restrictions:
        raise WorldError("faction change restrictions in the character list are not supported")
    heads = []
    for _ in range(count):
        g, gg = [0] * 8, [0] * 8
        gg[4] = r.bit(); g[0] = r.bit(); gg[3] = r.bit(); g[3] = r.bit(); g[7] = r.bit()
        boosted = r.bit(); first = r.bit()
        g[6] = r.bit(); gg[6] = r.bit()
        nlen = r.bits(6)
        g[1] = r.bit(); gg[1] = r.bit(); gg[0] = r.bit(); g[4] = r.bit(); gg[7] = r.bit()
        g[2] = r.bit(); g[5] = r.bit(); gg[2] = r.bit(); gg[5] = r.bit()
        heads.append((g, gg, nlen, first, boosted))
    r.bit()  # success
    out = []
    for g, gg, nlen, first, _boosted in heads:
        gv, ggv = [0] * 8, [0] * 8
        r.u32()
        r.guid_bytes(g, gv, 1)
        r.u8()  # slot
        r.u8()  # hair style
        r.guid_bytes(gg, ggv, 2, 0, 6)
        name = r.string(nlen)
        r.guid_bytes(gg, ggv, 3)
        x = r.f32()
        r.u32()
        r.u8()  # face
        cls = r.u8()
        r.guid_bytes(gg, ggv, 5)
        r.raw(23 * 9)  # equipment: enchant aura u32, inventory type u8, display u32 per slot
        r.u32()  # customization flags
        r.guid_bytes(g, gv, 3, 5)
        r.u32()  # pet family
        r.guid_bytes(gg, ggv, 4)
        m = r.u32()
        race = r.u8()
        r.u8()  # skin
        r.guid_bytes(gg, ggv, 1)
        level = r.u8()
        r.guid_bytes(g, gv, 0, 2)
        r.u8()  # hair color
        gender = r.u8()
        r.u8()  # facial hair
        r.u32()  # pet level
        r.guid_bytes(g, gv, 4, 7)
        y = r.f32()
        r.u32(); r.u32()  # pet display, unk
        r.guid_bytes(g, gv, 6)
        flags = r.u32()
        zone = r.u32()
        r.guid_bytes(gg, ggv, 7)
        z = r.f32()
        out.append(Character(Reader.guid(gv), name, level, race, cls, gender, m, zone, x, y, z,
                             Reader.guid(ggv), bool(first), flags))
    if r.left():
        raise WorldError(f"character list: {r.left()} bytes left over (layout mismatch)")
    return out


def parse_chat(data: bytes) -> dict:
    """SMSG_MESSAGECHAT (ChatHandler::BuildChatPacket in the fork's Chat.cpp)."""
    r = Reader(data)
    has_sender_name = not r.bit()
    r.bit()  # hide in chat log
    sender_len = r.bits(11) if has_sender_name else 0
    r.bit()
    has_channel = not r.bit()
    r.bit()
    r.bit()  # fake time
    has_tag = not r.bit()
    r.bit()  # realm id
    grp = [0] * 8
    r.guid_mask(grp, 0, 1, 5, 4, 3, 2, 6, 7)
    tag = r.bits(9) if has_tag else 0
    r.bit()
    rcv = [0] * 8
    r.guid_mask(rcv, 7, 6, 1, 4, 0, 2, 3, 5)
    r.bit()
    has_lang = not r.bit()
    has_prefix = not r.bit()
    snd = [0] * 8
    r.guid_mask(snd, 0, 3, 7, 2, 1, 5, 4, 6)
    has_ach = not r.bit()
    has_msg = not r.bit()
    chan_len = r.bits(7) if has_channel else 0
    msg_len = r.bits(12) if has_msg else 0
    has_rcv_name = not r.bit()
    prefix_len = r.bits(5) if has_prefix else 0
    r.bit()
    rcv_len = r.bits(11) if has_rcv_name else 0
    r.bit()
    gld = [0] * 8
    r.guid_mask(gld, 2, 5, 7, 4, 0, 1, 3, 6)
    gv = [0] * 8
    r.guid_bytes(gld, gv, 4, 5, 7, 3, 2, 6, 0, 1)
    channel = r.string(chan_len) if has_channel else None
    prefix = r.string(prefix_len) if has_prefix else None
    sv = [0] * 8
    r.guid_bytes(snd, sv, 4, 7, 1, 5, 0, 6, 2, 3)
    ctype = r.u8()
    ach = r.u32() if has_ach else None
    grv = [0] * 8
    r.guid_bytes(grp, grv, 1, 3, 4, 6, 0, 2, 5, 7)
    rv = [0] * 8
    r.guid_bytes(rcv, rv, 2, 5, 3, 6, 7, 4, 1, 0)
    lang = r.u8() if has_lang else 0
    msg = r.string(msg_len) if has_msg else ""
    rcv_name = r.string(rcv_len) if has_rcv_name else None
    sender_name = r.string(sender_len) if has_sender_name else None
    out = {"type": CHAT_TYPES.get(ctype, ctype), "text": msg, "sender_guid": Reader.guid(sv) & 0xFFFFFFFF,
           "sender_full_guid": Reader.guid(sv), "lang": lang}
    if sender_name:
        out["sender"] = sender_name
    if channel:
        out["channel"] = channel
    if rcv_name:
        out["receiver"] = rcv_name
    if any(rv):
        # monster chat: the unit the line is said to (the client fills $n/$c/$r in from it)
        out["receiver_guid"] = Reader.guid(rv) & 0xFFFFFFFF
    if ach:
        out["achievement"] = ach
    if prefix:
        out["addon_prefix"] = prefix
    if tag:
        out["tag"] = tag
    return out
