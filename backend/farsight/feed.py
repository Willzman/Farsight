"""One consumer per realm for the mod-farsight feed (WebSocket + catch-up over HTTP)."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time

import httpx
import websockets

from .alerts import Alerts
from .config import RealmConfig
from .names import CLASSES, RACES, Names
from .store import Store, now_ms
from .waiter import WaitHub

log = logging.getLogger("farsight.feed")

STALE_AFTER_S = 5.0
TRAIL_MOVE_YD = 1.0
TRAIL_IDLE_MS = 10_000
BOOT_TOLERANCE_MS = 30_000


class RealmFeed:
    def __init__(self, cfg: RealmConfig, store: Store, names: Names, hub: WaitHub, alerts: Alerts):
        self.cfg = cfg
        self.key = cfg.key
        self.store = store
        self.names = names
        self.hub = hub
        self.alerts = alerts
        self.status = "off" if not cfg.feed_token else "connecting"
        self.error: str | None = None if cfg.feed_token else "no feed token configured"
        self.snapshot: dict | None = None
        self.snapshot_rx: float | None = None  # time.time() when received
        self.players_by_name: dict[str, dict] = {}
        self.health: dict | None = None
        self.health_rx: float | None = None
        saved = store.get_meta(f"feed.{self.key}", {}) or {}
        self.boot: int | None = saved.get("boot")
        self.last_seq: int = int(saved.get("last_seq", 0))
        self._trail_last: dict[int, tuple] = {}
        self.events_received = 0
        self.connected_since: float | None = None
        self.game = None  # GameData (names from DBC), set by main
        self.subscribers: dict[asyncio.Queue, dict] = {}  # browser streams -> {"map": id or None}

    # ---------- browser streams ----------
    def subscribe(self, map_filter: int | None = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self.subscribers[q] = {"map": map_filter}
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.pop(q, None)

    def _push(self, q: asyncio.Queue, msg: dict) -> None:
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:  # a slow client loses old messages, never blocks the feed
            try:
                q.get_nowait()
                q.put_nowait(msg)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    async def view_snapshot(self, map_filter: int | None) -> dict:
        """Compact snapshot for the map page (names resolved)."""
        snap = self.snapshot or {}
        creatures = [c for c in snap.get("creatures", []) if map_filter is None or c["map"] == map_filter]
        names = {}
        entries = {c["entry"] for c in creatures}
        if entries:
            try:
                names = (await self.names.resolve(self.cfg.world_db, {"creature": entries}))["creature"]
            except Exception:  # noqa: BLE001
                names = {}
        players = [self.player_view(p) for p in snap.get("players", [])
                   if map_filter is None or p["map"] == map_filter]
        return {"kind": "snapshot", **self.envelope(), "t": snap.get("t"), "seq": snap.get("seq"),
                "map": map_filter, "players": players,
                "creature_fields": ["guid", "entry", "name", "x", "y", "z", "hp_pct", "alive", "combat", "target"],
                "creatures": [[c["guid"], c["entry"], names.get(c["entry"]), round(c["pos"][0], 1),
                               round(c["pos"][1], 1), round(c["pos"][2], 1), c.get("hp_pct"), c.get("alive"),
                               c.get("combat"), c.get("target")] for c in creatures]}

    async def _broadcast_snapshot(self) -> None:
        cache: dict = {}
        for q, opts in list(self.subscribers.items()):
            m = opts.get("map")
            if m not in cache:
                cache[m] = await self.view_snapshot(m)
            self._push(q, cache[m])

    # ---------- public state ----------
    def data_age_s(self) -> float | None:
        return None if self.snapshot_rx is None else round(time.time() - self.snapshot_rx, 1)

    def stale(self) -> bool:
        age = self.data_age_s()
        return self.status != "live" or age is None or age > STALE_AFTER_S

    def envelope(self) -> dict:
        return {"realm": self.key, "data_age_s": self.data_age_s(), "stale": self.stale()}

    # ---------- HTTP helpers ----------
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.cfg.feed_token}"}

    async def fetch_health(self) -> dict | None:
        if not self.cfg.feed_token:
            return None
        try:
            async with httpx.AsyncClient(timeout=3.0) as c:
                r = await c.get(self.cfg.feed_url + "/v1/health", headers=self._headers())
                r.raise_for_status()
                self.health = r.json()
                self.health_rx = time.time()
                return self.health
        except Exception as e:  # noqa: BLE001
            self.error = f"health: {e!s}"[:200]
            return None

    def _save_cursor(self) -> None:
        self.store.set_meta(f"feed.{self.key}", {"boot": self.boot, "last_seq": self.last_seq})

    def backend_event(self, etype: str, **fields) -> dict:
        ev = {"t": now_ms(), "realm": self.cfg.id, "type": etype, "source": "backend", **fields}
        ev = self.store.add_event(self.key, ev)
        self.hub.on_event(self.key, ev)
        self._fan_out_event(ev)
        return ev

    async def _catch_up(self, client: httpx.AsyncClient) -> None:
        h = (await client.get(self.cfg.feed_url + "/v1/health", headers=self._headers())).json()
        self.health, self.health_rx = h, time.time()
        boot = int(h["t"]) - int(h["uptime"]) * 1000
        if self.boot is None or abs(boot - self.boot) > BOOT_TOLERANCE_MS:
            if self.boot is not None:
                log.info("[%s] worldserver restarted (new boot)", self.key)
            self.boot, self.last_seq = boot, 0
            self._trail_last.clear()
            self._save_cursor()
            self.backend_event("realm_up", rev=h.get("rev"), branch=h.get("branch"))
        while True:
            r = await client.get(self.cfg.feed_url + "/v1/events", headers=self._headers(),
                                 params={"since": self.last_seq, "limit": 5000})
            r.raise_for_status()
            d = r.json()
            if d.get("gap") and self.last_seq:
                self.backend_event("feed_gap", first_seq=d.get("first_seq"), after_seq=self.last_seq)
                self.alerts.raise_("feed_gap", self.key, "info",
                                   "some events were lost while the backend was disconnected",
                                   {"after_seq": self.last_seq, "first_seq": d.get("first_seq")}, cooldown_s=3600)
            for ev in d.get("events", []):
                await self.on_event(ev)
            if not d.get("more"):
                break

    # ---------- main loop ----------
    async def run(self) -> None:
        if not self.cfg.feed_token:
            return
        ws_url = self.cfg.feed_url.replace("http://", "ws://", 1) + "/v1/stream"
        backoff = 1.0
        while True:
            try:
                self.status = "connecting"
                async with websockets.connect(ws_url, additional_headers=self._headers(), max_size=32 * 2**20,
                                              open_timeout=5, ping_interval=20, ping_timeout=20) as ws:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await self._catch_up(client)
                    self.status, self.error = "live", None
                    self.connected_since = time.time()
                    backoff = 1.0
                    log.info("[%s] feed live", self.key)
                    async for msg in ws:
                        d = json.loads(msg)
                        kind = d.get("kind")
                        if kind == "snapshot":
                            self.on_snapshot(d)
                        elif kind == "event":
                            await self.on_event(d)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.error = f"{type(e).__name__}: {e!s}"[:200]
                if self.status == "live":
                    log.warning("[%s] feed lost: %s", self.key, self.error)
            self.status = "down"
            self.connected_since = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def on_event(self, ev: dict) -> None:
        seq = ev.get("seq")
        if seq is not None:
            if seq <= self.last_seq:
                return
            self.last_seq = int(seq)
        ev.pop("v", None)
        ev.pop("kind", None)
        try:
            ev = await self.names.enrich_event(self.cfg.world_db, ev)
        except Exception as e:  # noqa: BLE001
            log.warning("enrich failed: %s", e)
        self.store.add_event(self.key, ev, self.boot)
        self._save_cursor()
        self.events_received += 1
        self.hub.on_event(self.key, ev)
        self._fan_out_event(ev)

    def _fan_out_event(self, ev: dict) -> None:
        for q in list(self.subscribers):
            self._push(q, {"kind": "event", "realm": self.key, "event": self.event_view(ev)})

    def event_view(self, ev: dict) -> dict:
        ev = dict(ev)
        if self.game:
            if "map" in ev:
                ev["map_name"] = self.game.map_name(ev["map"])
            if "zone" in ev:
                ev["zone_name"] = self.game.area_name(ev["zone"])
        return ev

    def on_snapshot(self, snap: dict) -> None:
        self.snapshot = snap
        self.snapshot_rx = time.time()
        self.players_by_name = {p["name"].lower(): p for p in snap.get("players", [])}
        t = int(snap.get("t") or now_ms())
        rows = []
        seen = set()
        for p in snap.get("players", []):
            g = p["guid"]
            seen.add(g)
            x, y, z = p["pos"][0], p["pos"][1], p["pos"][2]
            last = self._trail_last.get(g)
            if (last is None or last[1] != p["map"] or t - last[0] >= TRAIL_IDLE_MS
                    or math.dist((x, y, z), last[2:5]) > TRAIL_MOVE_YD):
                hp = round(100.0 * p["hp"] / p["max_hp"], 1) if p.get("max_hp") else None
                rows.append((self.key, g, p["name"], t, p["map"], p["zone"], x, y, z, hp, p.get("life")))
                self._trail_last[g] = (t, p["map"], x, y, z)
        for g in list(self._trail_last):
            if g not in seen:
                del self._trail_last[g]
        self.store.add_trail_points(rows)
        self.hub.on_snapshot(self.key, self.players_by_name)
        if self.subscribers:
            asyncio.get_running_loop().create_task(self._broadcast_snapshot())

    # ---------- views ----------
    def player_summary(self, p: dict) -> dict:
        g = self.game
        return {
            "name": p["name"], "guid": p["guid"], "level": p["level"],
            "race": RACES.get(p["race"], p["race"]), "class": CLASSES.get(p["class"], p["class"]),
            "bot": p.get("bot", False), "tester_bot": p.get("tester_bot", False), "gm": p.get("gm", False),
            "map": p["map"], "zone": p["zone"], "area": p.get("area"),
            "map_name": g.map_name(p["map"]) if g else None,
            "zone_name": g.area_name(p["zone"]) if g else None,
            "area_name": g.area_name(p.get("area")) if g else None,
            "pos": [round(v, 1) for v in p["pos"][:3]],
            "hp_pct": round(100.0 * p["hp"] / p["max_hp"], 1) if p.get("max_hp") else None,
            "life": p.get("life"), "combat": p.get("combat"),
        }

    def player_view(self, p: dict) -> dict:
        v = self.player_summary(p)
        v.update({"o": round(p["pos"][3], 2), "target": p.get("target"), "spell": p.get("spell"),
                  "power_type": p.get("power_type"),
                  "power_pct": round(100.0 * p["power"] / p["max_power"], 1) if p.get("max_power") else None,
                  "group": p.get("group"), "vehicle": p.get("vehicle"), "taxi": p.get("taxi"),
                  "instance": p.get("instance"), "ai": p.get("ai")})
        return v
