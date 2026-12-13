"""Classic WoW SRP6 (authserver "grunt" protocol), client side."""
from __future__ import annotations

import hashlib
import secrets

N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)
G = 7
K_MUL = 3


def sha1(*parts: bytes) -> bytes:
    h = hashlib.sha1()
    for p in parts:
        h.update(p)
    return h.digest()


def le(n: int, size: int) -> bytes:
    return n.to_bytes(size, "little")


def from_le(b: bytes) -> int:
    return int.from_bytes(b, "little")


def interleave(s: bytes) -> bytes:
    """SessionKey from S (32 bytes): SHA1 of even and odd bytes, interleaved (WoW's SHA1Interleave)."""
    # skip leading zero bytes in pairs, as the client does
    i = 0
    while i < len(s) and s[i] == 0:
        i += 1
    if i % 2:
        i += 1
    s = s[i:]
    e, o = sha1(s[0::2]), sha1(s[1::2])
    return bytes(b for pair in zip(e, o) for b in pair)


class SRP6Client:
    def __init__(self, username: str, password: str):
        self.user = username.upper().encode()
        self.pw = password.upper().encode()

    def proof(self, B: bytes, salt: bytes, n_bytes: bytes | None = None, g: int = G) -> tuple[bytes, bytes, bytes]:
        """Returns (A, M1, K)."""
        n = from_le(n_bytes) if n_bytes else N
        a = secrets.randbits(19 * 8) | 1
        A = le(pow(g, a, n), 32)
        Bi = from_le(B)
        if Bi % n == 0:
            raise ValueError("bad B from server")
        u = from_le(sha1(A, B))
        x = from_le(sha1(salt, sha1(self.user + b":" + self.pw)))
        S = pow((Bi - K_MUL * pow(g, x, n)) % n, a + u * x, n)
        K = interleave(le(S, 32))
        hn = sha1(le(n, 32))
        hg = sha1(bytes([g]))
        hxor = bytes(x ^ y for x, y in zip(hn, hg))
        M1 = sha1(hxor, sha1(self.user), salt, A, B, K)
        self.A, self.M1, self.K = A, M1, K
        return A, M1, K

    def check_server(self, M2: bytes) -> bool:
        return sha1(self.A, self.M1, self.K) == M2
