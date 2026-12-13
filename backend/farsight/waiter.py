"""Wait-for-event: in-memory matchers fed by the live feed.

Two kinds of condition:
- event: `type` plus any other field filters (name/char, quest, entry, map, ...), matched against
  each new event (string compare, case-insensitive for names).
- state: a character plus one or more state conditions checked on every snapshot
  (hp_below, dead, alive, map, zone, area, level_at_least, in_combat, near=x,y[,z],r).
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field

MAX_TIMEOUT_S = 600
STATE_KEYS = {"hp_below", "hp_above", "power_below", "power_above", "dead", "alive", "map", "zone", "area",
              "level_at_least", "in_combat", "near", "online", "offline"}


def _eq(a, b) -> bool:
    if a is None:
        return False
    if isinstance(a, bool):
        return str(a).lower() == str(b).lower() or str(int(a)) == str(b)
    return str(a).lower() == str(b).lower()


def event_matches(ev: dict, filters: dict) -> bool:
    for k, v in filters.items():
        key = "name" if k == "char" else k
        if key == "type":
            if ev.get("type") not in str(v).split(","):
                return False
        elif not _eq(ev.get(key), v):
            return False
    return True


def parse_near(v: str) -> tuple[float, ...]:
    parts = [float(p) for p in str(v).split(",")]
    if len(parts) not in (3, 4):
        raise ValueError("near must be x,y,r or x,y,z,r")
    return tuple(parts)


def state_matches(p: dict | None, cond: dict) -> bool:
    if "offline" in cond:
        return p is None
    if p is None:
        return False
    for k, v in cond.items():
        if k == "online":
            continue
        if k == "hp_below":
            if not p.get("max_hp") or 100.0 * p["hp"] / p["max_hp"] >= float(v):
                return False
        elif k == "hp_above":
            if not p.get("max_hp") or 100.0 * p["hp"] / p["max_hp"] <= float(v):
                return False
        elif k == "power_below":
            if not p.get("max_power") or 100.0 * p["power"] / p["max_power"] >= float(v):
                return False
        elif k == "power_above":
            if not p.get("max_power") or 100.0 * p["power"] / p["max_power"] <= float(v):
                return False
        elif k == "dead":
            if p.get("life") == "alive":
                return False
        elif k == "alive":
            if p.get("life") != "alive":
                return False
        elif k in ("map", "zone", "area"):
            if str(p.get(k)) != str(v):
                return False
        elif k == "level_at_least":
            if int(p.get("level", 0)) < int(v):
                return False
        elif k == "in_combat":
            if bool(p.get("combat")) != (str(v).lower() in ("1", "true", "yes")):
                return False
        elif k == "near":
            n = parse_near(v)
            x, y, z = p["pos"][0], p["pos"][1], p["pos"][2]
            if len(n) == 3:
                d = math.hypot(x - n[0], y - n[1])
            else:
                d = math.dist((x, y, z), n[:3])
            if d > n[-1]:
                return False
    return True


@dataclass
class Waiter:
    realm: str
    kind: str  # "event" | "state"
    filters: dict
    char: str | None = None
    future: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class WaitHub:
    def __init__(self):
        self.waiters: list[Waiter] = []

    def add(self, w: Waiter) -> None:
        self.waiters.append(w)

    def remove(self, w: Waiter) -> None:
        if w in self.waiters:
            self.waiters.remove(w)

    def on_event(self, realm: str, ev: dict) -> None:
        for w in list(self.waiters):
            if w.realm == realm and w.kind == "event" and not w.future.done() and event_matches(ev, w.filters):
                w.future.set_result({"matched": True, "event": ev})

    def on_snapshot(self, realm: str, players_by_name: dict) -> None:
        for w in list(self.waiters):
            if w.realm == realm and w.kind == "state" and not w.future.done():
                p = players_by_name.get((w.char or "").lower())
                if state_matches(p, w.filters):
                    w.future.set_result({"matched": True, "state": p})
