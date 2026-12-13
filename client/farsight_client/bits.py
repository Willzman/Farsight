"""Byte/bit buffers matching SkyFire's ByteBuffer (5.4.8): bits are packed MSB first; writing any byte
value flushes the pending bit byte. Packed GUIDs: a mask bit per byte (byte != 0) and, for each set
byte, the byte XOR 1 ("byte sequence")."""
from __future__ import annotations

import struct


class Writer:
    def __init__(self):
        self.buf = bytearray()
        self._bitpos = 8
        self._cur = 0

    def flush(self) -> "Writer":
        if self._bitpos != 8:
            self.buf.append(self._cur)
            self._cur, self._bitpos = 0, 8
        return self

    def bit(self, v) -> "Writer":
        self._bitpos -= 1
        if v:
            self._cur |= 1 << self._bitpos
        if self._bitpos == 0:
            self.buf.append(self._cur)
            self._cur, self._bitpos = 0, 8
        return self

    def bits(self, value: int, n: int) -> "Writer":
        for i in range(n - 1, -1, -1):
            self.bit((value >> i) & 1)
        return self

    def raw(self, b: bytes) -> "Writer":
        self.flush()
        self.buf += b
        return self

    def pack(self, fmt: str, *v) -> "Writer":
        return self.raw(struct.pack("<" + fmt, *v))

    def u8(self, v): return self.pack("B", v)
    def u16(self, v): return self.pack("H", v)
    def u32(self, v): return self.pack("I", v)
    def u64(self, v): return self.pack("Q", v)
    def f32(self, v): return self.pack("f", v)

    def guid_mask(self, guid: int, *order) -> "Writer":
        for i in order:
            self.bit((guid >> (8 * i)) & 0xFF)
        return self

    def guid_bytes(self, guid: int, *order) -> "Writer":
        for i in order:
            b = (guid >> (8 * i)) & 0xFF
            if b:
                self.u8(b ^ 1)
        return self

    def bytes(self) -> bytes:
        self.flush()
        return bytes(self.buf)


class Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.pos = 0
        self._bitpos = 8
        self._cur = 0

    def left(self) -> int:
        return len(self.d) - self.pos

    def _reset_bits(self):
        self._bitpos = 8

    def bit(self) -> int:
        self._bitpos += 1
        if self._bitpos > 7:
            self._bitpos = 0
            self._cur = self.d[self.pos]
            self.pos += 1
        return (self._cur >> (7 - self._bitpos)) & 1

    def bits(self, n: int) -> int:
        v = 0
        for i in range(n - 1, -1, -1):
            if self.bit():
                v |= 1 << i
        return v

    def raw(self, n: int) -> bytes:
        # the server always flushes bits before bytes, so a byte read starts a new bit byte afterwards
        self._reset_bits()
        if self.pos + n > len(self.d):
            raise ValueError(f"packet too short: need {n} at {self.pos}, have {len(self.d)}")
        b = self.d[self.pos:self.pos + n]
        self.pos += n
        return b

    def unpack(self, fmt: str):
        fmt = "<" + fmt
        return struct.unpack(fmt, self.raw(struct.calcsize(fmt)))

    def u8(self): return self.unpack("B")[0]
    def u16(self): return self.unpack("H")[0]
    def u32(self): return self.unpack("I")[0]
    def i32(self): return self.unpack("i")[0]
    def u64(self): return self.unpack("Q")[0]
    def f32(self): return self.unpack("f")[0]

    def string(self, n: int) -> str:
        return self.raw(n).decode("utf-8", "replace")

    def cstring(self) -> str:
        self._reset_bits()
        end = self.d.index(b"\0", self.pos)
        s = self.d[self.pos:end].decode("utf-8", "replace")
        self.pos = end + 1
        return s

    def guid_mask(self, mask: list, *order):
        for i in order:
            mask[i] = self.bit()

    def guid_bytes(self, mask: list, val: list, *order):
        for i in order:
            if mask[i]:
                val[i] = self.u8() ^ 1

    @staticmethod
    def guid(val: list) -> int:
        return sum(b << (8 * i) for i, b in enumerate(val))
