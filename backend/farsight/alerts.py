"""Admin alerts: realm down, crash, module disabled/unreachable, disk low, feed gaps.

Rate-limited: while an alert of the same kind+realm is open, a repeat only bumps its count and
last time. A resolved alert of the same kind is not raised again within `cooldown_s`.
"""
from __future__ import annotations

import logging

from .store import Store, now_ms

log = logging.getLogger("farsight.alerts")

SEVERITY = ("info", "warning", "critical")


class Alerts:
    def __init__(self, store: Store):
        self.store = store

    def raise_(self, kind: str, realm: str | None, severity: str, message: str, details=None,
               cooldown_s: int = 600) -> int | None:
        open_ = self.store.open_alert(kind, realm)
        if open_:
            self.store.bump_alert(open_["id"], message, details)
            return open_["id"]
        last = self.store.last_alert(kind, realm)
        if last and last["resolved_t"] and now_ms() - last["last_t"] < cooldown_s * 1000 and kind != "crash":
            # flapping: reopen the last one instead of spamming new rows
            self.store.db.execute("UPDATE alerts SET resolved_t=NULL WHERE id=?", (last["id"],))
            self.store.bump_alert(last["id"], message, details)
            return last["id"]
        aid = self.store.insert_alert(kind, realm, severity, message, details)
        log.warning("ALERT %s [%s] %s: %s", severity, realm or "-", kind, message)
        return aid

    def resolve(self, kind: str, realm: str | None) -> None:
        open_ = self.store.open_alert(kind, realm)
        if open_:
            self.store.resolve_alert(open_["id"])
            log.info("resolved %s [%s]", kind, realm or "-")

    def is_open(self, kind: str, realm: str | None) -> bool:
        return self.store.open_alert(kind, realm) is not None
