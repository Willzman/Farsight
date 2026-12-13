"""HTTP API (admin token only in Phase 2; logins and roles come in Phase 4)."""
from __future__ import annotations

import asyncio
import hmac
import time

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import __version__
from .names import QUEST_STATUS
from .store import now_ms
from .waiter import MAX_TIMEOUT_S, STATE_KEYS, Waiter, event_matches, state_matches

WAIT_RESERVED = {"timeout", "since"}


def create_app(ctx) -> FastAPI:
    """ctx: the running Farsight instance (cfg, store, feeds, names, hub, alerts, watcher)."""
    app = FastAPI(title="Farsight", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    def require_admin(request: Request) -> str:
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not token or not hmac.compare_digest(token.encode(), ctx.cfg.admin_token.encode()):
            raise HTTPException(401, "missing or wrong token")
        return "admin"

    def feed_for(realm: str):
        f = ctx.feeds.get(realm)
        if not f:
            raise HTTPException(404, f"unknown realm {realm!r}; use one of {sorted(ctx.feeds)}")
        return f

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse({"error": exc.detail, "status": exc.status_code}, exc.status_code, headers=headers)

    @app.get("/", response_class=PlainTextResponse)
    async def root():
        # Every page needs a login; the login page and web UI come in Phases 3-4.
        return PlainTextResponse("Farsight: sign-in required. The web UI comes in a later phase; "
                                 "the API needs a token.\n", status_code=401)

    @app.get("/api/health")
    async def health(_=Depends(require_admin)):
        return {"ok": True, "version": __version__, "t": now_ms()}

    @app.get("/api/status")
    async def status(_=Depends(require_admin)):
        realms = {}
        for key, f in ctx.feeds.items():
            unit = ctx.watcher.units.get(f.cfg.unit, {})
            h = f.health or {}
            snap = f.snapshot or {}
            players = snap.get("players", [])
            realms[key] = {
                **f.envelope(),
                "id": f.cfg.id, "name": f.cfg.name,
                "worldserver": {"unit": f.cfg.unit, "state": unit.get("ActiveState"), "sub": unit.get("SubState"),
                                "since": unit.get("ExecMainStartTimestamp"), "restarts": unit.get("NRestarts")},
                "feed": {"status": f.status, "error": f.error, "events_received": f.events_received,
                         "last_seq": f.last_seq},
                "module": None if not h else {
                    "active": h.get("active"), "disabled_reason": h.get("disabled_reason"), "level": h.get("level"),
                    "rev": h.get("rev"), "branch": h.get("branch"), "uptime_s": h.get("uptime"),
                    "interval_ms": h.get("interval_ms"), "radius": h.get("radius"),
                    "avg_ms_per_tick": (h.get("cost") or {}).get("avg_ms_per_tick"),
                    "budget_ms_per_tick": h.get("budget_ms_per_tick"),
                    "health_age_s": round(time.time() - f.health_rx, 1) if f.health_rx else None},
                "online": {"players": sum(1 for p in players if not p.get("bot")),
                           "bots": sum(1 for p in players if p.get("bot")),
                           "creatures_near": len(snap.get("creatures", []))},
            }
        auth = ctx.watcher.units.get(ctx.cfg.auth_unit, {})
        return {
            "version": __version__, "t": now_ms(), "realms": realms,
            "authserver": {"unit": ctx.cfg.auth_unit, "state": auth.get("ActiveState"), "sub": auth.get("SubState")},
            "alerts_open": len(ctx.store.alerts(False, 1000)),
            "mysql_names": {"ok": ctx.names.ok, "error": ctx.names.last_error},
            "disk": ctx.watcher.disk, "store": ctx.store.counts(),
            "retention_last": ctx.watcher.last_prune,
        }

    @app.get("/api/{realm}/players")
    async def players(realm: str, bots: int | None = None, _=Depends(require_admin)):
        f = feed_for(realm)
        ps = (f.snapshot or {}).get("players", [])
        if bots is not None:
            ps = [p for p in ps if bool(p.get("bot")) == bool(bots)]
        return {**f.envelope(), "count": len(ps), "players": [f.player_summary(p) for p in ps]}

    @app.get("/api/{realm}/snapshot")
    async def snapshot(realm: str, _=Depends(require_admin)):
        f = feed_for(realm)
        return {**f.envelope(), "snapshot": f.snapshot}

    @app.get("/api/{realm}/players/{name}")
    async def player(realm: str, name: str, events: int = 20, _=Depends(require_admin)):
        f = feed_for(realm)
        p = f.players_by_name.get(name.lower())
        recent = ctx.store.events(realm, name=name, limit=max(0, min(events, 200)))
        if p is None:
            off = await ctx.names.offline_character(f.cfg.characters_db, name)
            if off is None:
                raise HTTPException(404, f"no character {name!r} on {realm}")
            off["online"] = False
            return {**f.envelope(), "player": off, "recent_events": recent}
        full = dict(p)
        full.update(f.player_summary(p))
        full["online"] = True
        qids = {q[0] for q in p.get("quests", [])}
        titles = (await ctx.names.resolve(f.cfg.world_db, {"quest": qids}))["quest"] if qids else {}
        full["quests"] = [{"id": q[0], "status": QUEST_STATUS.get(q[1], q[1]), "title": titles.get(q[0])}
                          for q in p.get("quests", [])]
        return {**f.envelope(), "player": full, "recent_events": recent}

    @app.get("/api/{realm}/trail/{name}")
    async def trail(realm: str, name: str, minutes: float = 60, _=Depends(require_admin)):
        f = feed_for(realm)
        minutes = max(1.0, min(minutes, 7 * 24 * 60))
        pts = ctx.store.trail(realm, name, now_ms() - int(minutes * 60000))
        return {**f.envelope(), "name": name, "minutes": minutes, "count": len(pts),
                "points": [[p["t"], p["map"], p["zone"], round(p["x"], 1), round(p["y"], 1), round(p["z"], 1),
                            p["hp"], p["life"]] for p in pts],
                "fields": ["t", "map", "zone", "x", "y", "z", "hp_pct", "life"]}

    @app.get("/api/{realm}/events")
    async def events(realm: str, since: int = 0, type: str | None = None, char: str | None = None,
                     minutes: float | None = None, limit: int = 200, _=Depends(require_admin)):
        f = feed_for(realm)
        types = type.split(",") if type else None
        since_t = now_ms() - int(minutes * 60000) if minutes else None
        evs = ctx.store.events(realm, since=since, types=types, name=char, limit=max(1, min(limit, 2000)),
                               since_t=since_t)
        last = evs[-1]["id"] if evs else max(since, 0)
        return {**f.envelope(), "count": len(evs), "last_id": last, "events": evs}

    @app.get("/api/{realm}/wait")
    async def wait(realm: str, request: Request, timeout: float = 60, since: int | None = None,
                   _=Depends(require_admin)):
        f = feed_for(realm)
        q = {k: v for k, v in request.query_params.items() if k not in WAIT_RESERVED}
        char = q.pop("char", None) or q.pop("name", None)
        state = {k: v for k, v in q.items() if k in STATE_KEYS}
        evf = {k: v for k, v in q.items() if k not in STATE_KEYS}
        if state and evf:
            raise HTTPException(400, f"mix of state conditions {sorted(state)} and event filters {sorted(evf)}")
        if not state and "type" not in evf:
            raise HTTPException(400, "give an event type (type=kill) or a state condition "
                                     f"({', '.join(sorted(STATE_KEYS))}) with char=")
        if state and not char:
            raise HTTPException(400, "state conditions need char=<name>")
        if "near" in state:
            try:
                from .waiter import parse_near
                parse_near(state["near"])
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        timeout = max(0.0, min(timeout, MAX_TIMEOUT_S))
        if char and not state:
            evf["char"] = char
        started = now_ms()
        # check what already happened (no await between this and registering the waiter)
        if state:
            p = f.players_by_name.get(char.lower())
            if state_matches(p, state):
                return {**f.envelope(), "matched": True, "state": p, "waited_s": 0}
            w = Waiter(realm, "state", state, char=char)
        else:
            if since is not None:
                for ev in ctx.store.events(realm, since=since, limit=5000):
                    if event_matches(ev, evf):
                        return {**f.envelope(), "matched": True, "event": ev, "waited_s": 0}
            w = Waiter(realm, "event", evf)
        ctx.hub.add(w)
        try:
            res = await asyncio.wait_for(w.future, timeout)
        except asyncio.TimeoutError:
            last = f.players_by_name.get(char.lower()) if char else None
            res = {"matched": False, "timeout": True, "last_state": last,
                   "last_event_id": ctx.store.last_event_id()}
        finally:
            ctx.hub.remove(w)
        res["waited_s"] = round((now_ms() - started) / 1000, 1)
        return {**f.envelope(), **res}

    @app.get("/api/logs")
    async def logs(realm: str | None = None, minutes: float | None = None, since: int = 0,
                   level: str | None = None, source: str | None = None, q: str | None = None,
                   limit: int = 200, _=Depends(require_admin)):
        if realm and realm not in ctx.feeds and realm != "auth":
            raise HTTPException(404, f"unknown realm {realm!r}")
        since_t = now_ms() - int(minutes * 60000) if minutes else None
        levels = level.split(",") if level else None
        rows = ctx.store.logs(realm, since_t, since, levels, source, q, max(1, min(limit, 5000)))
        return {"count": len(rows), "last_id": rows[-1]["id"] if rows else since, "logs": rows}

    @app.get("/api/alerts")
    async def alerts(all: int = 0, limit: int = 100, _=Depends(require_admin)):
        rows = ctx.store.alerts(bool(all), max(1, min(limit, 1000)))
        return {"count": len(rows), "alerts": rows}

    @app.post("/api/alerts/{alert_id}/ack")
    async def ack(alert_id: int, actor=Depends(require_admin)):
        ok = ctx.store.ack_alert(alert_id)
        ctx.store.audit(actor, "alert_ack", {"id": alert_id, "changed": ok})
        return {"id": alert_id, "acked": ok}

    return app
