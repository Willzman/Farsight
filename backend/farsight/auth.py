"""Sign-in and roles.

- admin: a GM account (gmlevel > 0 on any realm in auth.account_access), or the admin token (agent/CLI).
- player: any other real game account. Bot accounts (configured prefixes: RNDBOT, AHBOT) can't sign in.

Passwords are checked against auth.account salt + verifier (srp6.py) and never stored. The session
cookie is `<role>.<account id>.<issued>.<expiry>.<hmac>`; the HMAC key comes from the admin token, so
changing the token signs everyone out. Game-account sessions slide: idle for IDLE_DAYS ends them, and
none lasts longer than SESSION_DAYS.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque
from dataclasses import dataclass

from . import srp6

COOKIE = "farsight_session"
SESSION_DAYS = 30
IDLE_DAYS = 7


@dataclass(frozen=True)
class Who:
    role: str              # "admin" or "player"
    account: int = 0       # game account id; 0 = admin token
    issued: int = 0
    expires: int = 0

    @property
    def admin(self) -> bool:
        return self.role == "admin"

    @property
    def actor(self) -> str:
        return f"{self.role}:{self.account}" if self.account else "admin:token"

    def realms(self, all_realms) -> list[str]:
        return sorted(all_realms) if self.admin else [r for r in all_realms if r == "stable"]


class Sessions:
    def __init__(self, admin_token: str):
        self.admin_token = admin_token
        self.key = hashlib.sha256(b"farsight-session\0" + admin_token.encode()).digest()
        self._fails: dict[str, deque] = {}

    def _sig(self, payload: str) -> str:
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    def issue(self, role: str = "admin", account: int = 0, issued: int | None = None) -> str:
        now = int(time.time())
        issued = issued or now
        limit = issued + SESSION_DAYS * 86400
        exp = limit if not account else min(limit, now + IDLE_DAYS * 86400)
        payload = f"{role}.{account}.{issued}.{exp}"
        return f"{payload}.{self._sig(payload)}"

    def check(self, cookie: str | None) -> Who | None:
        if not cookie or cookie.count(".") != 4:
            return None
        role, acct, issued, exp, sig = cookie.split(".")
        if not hmac.compare_digest(sig, self._sig(f"{role}.{acct}.{issued}.{exp}")):
            return None
        if role not in ("admin", "player") or not (acct.isdigit() and issued.isdigit() and exp.isdigit()):
            return None
        if int(exp) < time.time():
            return None
        return Who(role, int(acct), int(issued), int(exp))

    def refresh(self, who: Who) -> str | None:
        """New cookie for a game-account session that's been idle over an hour, else None."""
        if not who.account or who.expires - time.time() > IDLE_DAYS * 86400 - 3600:
            return None
        if time.time() > who.issued + SESSION_DAYS * 86400:
            return None
        return self.issue(who.role, who.account, who.issued)

    def check_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token.encode(), self.admin_token.encode())

    def too_many_failures(self, key: str) -> bool:
        q = self._fails.get(key)
        now = time.time()
        while q and now - q[0] > 300:
            q.popleft()
        return bool(q) and len(q) >= 10

    def failed(self, key: str) -> None:
        self._fails.setdefault(key, deque()).append(time.time())


def account_login(names, auth_db: str, bot_prefixes: list[str], username: str, password: str,
                  service_accounts: list[str] = ()) -> tuple[Who | None, str]:
    """Blocking (run in a thread). Returns (who, reason). Reasons are for the audit log only; the page
    says the same thing for every failure."""
    user = srp6.normalize(username.strip())
    if not user or not password or len(user) > 32 or len(password) > 128:
        return None, "empty"
    if any(user.startswith(p.upper()) for p in bot_prefixes):
        return None, "bot_account"
    if user in {s.upper() for s in service_accounts}:  # Farsight's own RA account never signs in to the site
        return None, "service_account"
    rows = names.query(auth_db, "SELECT id, username, salt, verifier, locked FROM account WHERE username = %s",
                       (user,))
    if not rows:
        srp6.verifier(user, password, b"\0" * 32)  # same work either way
        return None, "no_account"
    a = rows[0]
    if not srp6.check(a["username"], password, a["salt"], a["verifier"]):
        return None, "bad_password"
    if a["locked"]:
        return None, "locked"
    ban = names.query(auth_db, "SELECT 1 FROM account_banned WHERE id = %s AND active = 1 AND "
                               "(unbandate > UNIX_TIMESTAMP() OR unbandate = bandate) LIMIT 1", (a["id"],))
    if ban:
        return None, "banned"
    gm = names.query(auth_db, "SELECT MAX(gmlevel) AS g FROM account_access WHERE id = %s", (a["id"],))
    level = (gm[0]["g"] or 0) if gm else 0
    return Who("admin" if level > 0 else "player", a["id"]), "ok"
