"""Checks a game account password against auth.account salt + verifier (SRP6, as the fork's
src/server/shared/Cryptography/Authentication/SRP6.cpp computes it):

    v = g ^ H(salt || H(UPPER(user) ":" UPPER(pass))) mod N    (SHA-1, little-endian numbers)

The password is only used to compute v and is never stored or logged.
"""
from __future__ import annotations

import hashlib
import hmac

G = 7
N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)


def normalize(s: str) -> str:
    """The core's normalizeString: upper-case Latin letters only (Utf8ToUpperOnlyLatin)."""
    return "".join(c.upper() if "a" <= c <= "z" or "à" <= c <= "þ" and c != "÷" else c for c in s)


def verifier(username: str, password: str, salt: bytes) -> bytes:
    h1 = hashlib.sha1(f"{normalize(username)}:{normalize(password)}".encode("utf-8")).digest()
    x = int.from_bytes(hashlib.sha1(salt + h1).digest(), "little")
    return pow(G, x, N).to_bytes(32, "little")


def check(username: str, password: str, salt: bytes, stored: bytes) -> bool:
    return hmac.compare_digest(verifier(username, password, bytes(salt)), bytes(stored))
