"""Sign-in for the web pages (Phase 3: the admin token; Phase 4 adds game accounts).

A session cookie holds `<role>.<expiry>.<hmac>`; the HMAC key is derived from the admin token, so
changing the token signs everyone out. The CLI and the agent keep using the bearer token.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque

COOKIE = "farsight_session"
SESSION_DAYS = 30


class Sessions:
    def __init__(self, admin_token: str):
        self.admin_token = admin_token
        self.key = hashlib.sha256(b"farsight-session\0" + admin_token.encode()).digest()
        self._fails: dict[str, deque] = {}

    def _sig(self, payload: str) -> str:
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    def issue(self, role: str = "admin") -> str:
        payload = f"{role}.{int(time.time()) + SESSION_DAYS * 86400}"
        return f"{payload}.{self._sig(payload)}"

    def check(self, cookie: str | None) -> str | None:
        """Role for a valid, unexpired cookie, else None."""
        if not cookie or cookie.count(".") != 2:
            return None
        role, exp, sig = cookie.split(".")
        if not hmac.compare_digest(sig, self._sig(f"{role}.{exp}")):
            return None
        if not exp.isdigit() or int(exp) < time.time():
            return None
        return role

    def check_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token.encode(), self.admin_token.encode())

    def too_many_failures(self, ip: str) -> bool:
        q = self._fails.get(ip)
        now = time.time()
        while q and now - q[0] > 300:
            q.popleft()
        return bool(q) and len(q) >= 10

    def failed(self, ip: str) -> None:
        self._fails.setdefault(ip, deque()).append(time.time())
