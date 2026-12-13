"""Authserver login (port 3724): logon challenge, proof, realm list. Returns the 40-byte session key the
worldserver then checks (it reads it from auth.account.sessionkey, written by the authserver)."""
from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass

from .srp import SRP6Client

BUILD = 18414
RESULTS = {0: "success", 3: "banned", 4: "unknown account", 5: "incorrect password", 6: "already online",
           7: "no time", 8: "db busy", 9: "version invalid", 12: "suspended", 16: "too many attempts (wait)",
           0x10: "locked", 0x11: "parental lock", 0x12: "region locked"}


class AuthError(Exception):
    pass


@dataclass
class Realm:
    id: int
    name: str
    address: str
    flags: int
    characters: int


async def _read(r: asyncio.StreamReader, n: int) -> bytes:
    try:
        return await r.readexactly(n)
    except asyncio.IncompleteReadError as e:
        raise AuthError("authserver closed the connection") from e


async def login(host: str, port: int, username: str, password: str, timeout: float = 15) -> tuple[bytes, list[Realm]]:
    """Returns (session key K, realms). The password is used only here, in memory."""
    r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        return await asyncio.wait_for(_login(r, w, username, password), timeout)
    finally:
        w.close()


async def _login(r, w, username: str, password: str):
    user = username.upper().encode()
    body = (b"WoW\0" + bytes([5, 4, 8]) + struct.pack("<H", BUILD) + b"68x\0" + b"niW\0"
            + b"SUne" + struct.pack("<II", 0, 0x0100007F) + bytes([len(user)]) + user)
    # gamename "WoW\0", version 5.4.8, build, platform "x86", os "Win", country "enUS" (all reversed
    # 4-byte tags, as the real client sends them)
    w.write(bytes([0x00, 0x08]) + struct.pack("<H", len(body)) + body)
    await w.drain()
    cmd, _unk, result = await _read(r, 3)
    if result != 0:
        raise AuthError(f"logon challenge refused: {RESULTS.get(result, result)}")
    B = await _read(r, 32)
    glen = (await _read(r, 1))[0]
    g = int.from_bytes(await _read(r, glen), "little")
    nlen = (await _read(r, 1))[0]
    n = await _read(r, nlen)
    salt = await _read(r, 32)
    await _read(r, 16)  # crc salt
    sec = (await _read(r, 1))[0]
    if sec & 0x01:
        await _read(r, 4 + 16)
    if sec & 0x02:
        await _read(r, 4 + 8)
    if sec & 0x04:
        await _read(r, 1)
    if sec:
        raise AuthError(f"account needs a PIN/matrix/token (security flags {sec}); not supported")
    srp = SRP6Client(username, password)
    A, M1, K = srp.proof(B, salt, n, g)
    w.write(bytes([0x01]) + A + M1 + bytes(20) + bytes([0, 0]))
    await w.drain()
    cmd, err = await _read(r, 2)
    if err != 0:
        # failure replies are short: cmd, error, then 2 bytes
        raise AuthError(f"logon proof refused: {RESULTS.get(err, err)}")
    M2 = await _read(r, 20)
    await _read(r, 4 + 4 + 2)
    if not srp.check_server(M2):
        raise AuthError("server proof mismatch")
    # realm list
    w.write(bytes([0x10]) + struct.pack("<I", 0))
    await w.drain()
    cmd = (await _read(r, 1))[0]
    size = struct.unpack("<H", await _read(r, 2))[0]
    data = await _read(r, size)
    _unused, count = struct.unpack_from("<IH", data, 0)
    pos, realms = 6, []
    for _ in range(count):
        _icon, _lock, flags = data[pos], data[pos + 1], data[pos + 2]
        pos += 3
        end = data.index(b"\0", pos)
        name = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        end = data.index(b"\0", pos)
        addr = data[pos:end].decode()
        pos = end + 1
        _pop, chars, _tz, rid = struct.unpack_from("<fBBB", data, pos)
        pos += 7
        if flags & 0x04:
            pos += 5
        realms.append(Realm(rid, name, addr, flags, chars))
    return K, realms
