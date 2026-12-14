"""HTTP API. Roles (auth.py): admin sees everything; player sees the Armory pages for STABLE only."""
from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from . import __version__
from .names import QUEST_STATUS
from .store import now_ms
from .auth import COOKIE, SESSION_DAYS, Who, account_login
from .waiter import MAX_TIMEOUT_S, STATE_KEYS, Waiter, event_matches, state_matches

WAIT_RESERVED = {"timeout", "since"}


def create_app(ctx) -> FastAPI:
    """ctx: the running Farsight instance (cfg, store, feeds, names, hub, alerts, watcher)."""
    app = FastAPI(title="Farsight", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=2048)
    web_dir = Path(ctx.cfg.web_dir)
    tiles_dir = Path(ctx.cfg.tiles_dir)

    def who_of(headers, cookies) -> Who | None:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and ctx.sessions.check_token(auth[7:].strip()):
            return Who("admin")
        return ctx.sessions.check(cookies.get(COOKIE))

    def role_of(headers, cookies) -> str | None:
        w = who_of(headers, cookies)
        return w.role if w else None

    def require_admin(request: Request) -> str:
        w = who_of(request.headers, request.cookies)
        if not w:
            raise HTTPException(401, "sign-in required (session cookie or bearer token)")
        if not w.admin:
            raise HTTPException(403, "admins only")
        return w.actor

    def require_user(request: Request) -> Who:
        w = who_of(request.headers, request.cookies)
        if not w:
            raise HTTPException(401, "sign-in required (session cookie or bearer token)")
        return w

    @app.middleware("http")
    async def slide_session(request: Request, call_next):
        resp = await call_next(request)
        w = ctx.sessions.check(request.cookies.get(COOKIE))
        if w:
            new = ctx.sessions.refresh(w)
            if new:
                resp.set_cookie(COOKIE, new, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict", path="/")
        return resp

    def feed_for(realm: str):
        f = ctx.feeds.get(realm)
        if not f:
            raise HTTPException(404, f"unknown realm {realm!r}; use one of {sorted(ctx.feeds)}")
        return f

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse({"error": exc.detail, "status": exc.status_code}, exc.status_code, headers=headers)

    # ---------------- pages ----------------
    def signed_in(request: Request) -> bool:
        return role_of(request.headers, request.cookies) == "admin"

    def safe_next(nxt: str | None) -> str:
        return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"

    @app.get("/")
    async def root(request: Request):
        r = role_of(request.headers, request.cookies)
        return RedirectResponse({"admin": "/map", "player": "/armory"}.get(r, "/login"), 303)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str | None = None, error: int = 0):
        html = (web_dir / "login.html").read_text(encoding="utf-8")
        html = html.replace("{{next}}", urllib.parse.quote(safe_next(next), safe="/?=&"))
        html = html.replace("{{error}}", "Wrong account name or password, or too many tries." if error else "")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.post("/login")
    async def login(request: Request):
        form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace")[:4096])
        token = (form.get("token") or [""])[0].strip()
        user = (form.get("username") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        nxt = safe_next((form.get("next") or [None])[0])
        ip = request.client.host if request.client else "?"
        who, reason = None, "throttled"
        if not ctx.sessions.too_many_failures(ip) and not (user and ctx.sessions.too_many_failures("u:" + user.upper())):
            if token:
                who, reason = (Who("admin"), "ok") if ctx.sessions.check_token(token) else (None, "bad_token")
            elif user:
                try:
                    who, reason = await asyncio.to_thread(account_login, ctx.names, ctx.cfg.auth_db,
                                                          ctx.cfg.bot_prefixes, user, password,
                                                          ctx.cfg.service_accounts)
                except Exception as e:  # noqa: BLE001  (MySQL down)
                    who, reason = None, f"error: {e}"
            else:
                reason = "empty"
        password = ""
        if not who:
            ctx.sessions.failed(ip)
            if user:
                ctx.sessions.failed("u:" + user.upper())
            await asyncio.sleep(1.0)
            ctx.store.audit(ip, "login_failed", {"user": user[:32], "reason": reason})
            return RedirectResponse(f"/login?error=1&next={urllib.parse.quote(nxt)}", 303)
        ctx.store.audit(ip, "login", {"role": who.role, "account": who.account, "user": user[:32] or "token"})
        if nxt == "/":
            nxt = "/map" if who.admin else "/armory"
        elif not who.admin and not nxt.startswith("/armory"):  # players never land on /map or /console
            nxt = "/armory"
        resp = RedirectResponse(nxt, 303)
        resp.set_cookie(COOKIE, ctx.sessions.issue(who.role, who.account), max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="strict", path="/")
        return resp

    @app.post("/logout")
    async def logout():
        resp = RedirectResponse("/login", 303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/armory", response_class=HTMLResponse)
    async def armory_page(request: Request):
        if not role_of(request.headers, request.cookies):
            return RedirectResponse("/login?next=/armory", 303)
        return FileResponse(web_dir / "armory.html", headers={"Cache-Control": "no-cache"})

    @app.get("/map", response_class=HTMLResponse)
    async def map_page(request: Request):
        if role_of(request.headers, request.cookies) == "player":
            return RedirectResponse("/armory", 303)
        if not signed_in(request):
            return RedirectResponse("/login?next=" + urllib.parse.quote(str(request.url.path) + (
                "?" + request.url.query if request.url.query else "")), 303)
        return FileResponse(web_dir / "map.html", headers={"Cache-Control": "no-cache"})

    @app.get("/console", response_class=HTMLResponse)
    async def console_page(request: Request):
        role = role_of(request.headers, request.cookies)
        if role == "player":
            return RedirectResponse("/armory", 303)
        if not role:
            return RedirectResponse("/login?next=/console", 303)
        return FileResponse(web_dir / "console.html", headers={"Cache-Control": "no-cache"})

    # The site icon, for bookmarks, tabs and home screens. Public (the sign-in page shows it too), but only
    # these files: nothing else under web/ is reachable without a login.
    icons = {"farsight.svg": "image/svg+xml", "favicon.ico": "image/x-icon", "favicon-32.png": "image/png",
             "apple-touch-icon.png": "image/png", "icon-192.png": "image/png", "icon-512.png": "image/png",
             "manifest.webmanifest": "application/manifest+json"}

    @app.get("/site-icon/{name}")
    async def icon(name: str):
        if name not in icons:
            raise HTTPException(404, "not found")
        return FileResponse(web_dir / "icons" / name, media_type=icons[name], headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/favicon.ico")
    async def favicon():
        return await icon("favicon.ico")

    @app.get("/apple-touch-icon.png")
    async def apple_touch_icon():
        return await icon("apple-touch-icon.png")

    @app.get("/static/{path:path}")
    async def static(path: str, _=Depends(require_user)):
        f = (web_dir / path).resolve()
        if web_dir.resolve() not in f.parents or not f.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(f, headers={"Cache-Control": "private, no-cache"})

    tile_re = re.compile(r"^\d+_\d+\.webp$")
    wm_re = re.compile(r"^(zone|floor)_\d+(_\d+)?\.webp$")

    @app.get("/tiles/worldmap/{name}")
    async def worldmap_pic(name: str, _=Depends(require_admin)):
        f = tiles_dir / "worldmap" / name
        if not wm_re.match(name) or not f.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(f, media_type="image/webp", headers={"Cache-Control": "private, max-age=604800"})

    @app.get("/tiles/{map_id}/{z}/{name}")
    async def tile(map_id: int, z: int, name: str, _=Depends(require_admin)):
        if not tile_re.match(name):
            raise HTTPException(404, "not found")
        f = tiles_dir / str(map_id) / str(z) / name
        if not f.is_file():
            return Response(status_code=204, headers={"Cache-Control": "private, max-age=86400"})
        return FileResponse(f, media_type="image/webp", headers={"Cache-Control": "private, max-age=604800"})

    # ---------------- maps ----------------
    def manifest() -> dict:
        f = tiles_dir / "manifest.json"
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"maps": {}}

    @app.get("/api/maps")
    async def maps(_=Depends(require_admin)):
        man = manifest()
        out = []
        wm: dict[int, list] = {}
        for w in man.get("worldmap", []):
            wm.setdefault(w["map"], []).append({**w, "url": f"/tiles/worldmap/{w['file']}",
                                                "area_name": ctx.game.area_name(w["area"])})
        ids = {int(k) for k in man.get("maps", {})} | set(wm)
        for mid in ids:
            t = man.get("maps", {}).get(str(mid), {})
            m = ctx.game.maps.get(mid, {})
            out.append({"id": mid, "name": m.get("name") or t.get("dir") or str(mid), "type": m.get("type"),
                        "tiles": t, "worldmap": wm.get(mid, []),
                        "zones": [{k: z[k] for k in ("zone", "name", "y_left", "y_right", "x_top",
                                                     "x_bottom")} for z in ctx.game.zones(mid)]})
        out.sort(key=lambda m: (m["type"] != "world", -(m["tiles"].get("count") or 0)))
        return {"build": man.get("build"), "tile_size": 256, "native_zoom": 6, "count": len(out), "maps": out}

    spawn_cache: dict[tuple, tuple[float, list]] = {}

    @app.get("/api/{realm}/spawns")
    async def spawns(realm: str, map: int, _=Depends(require_admin)):
        f = feed_for(realm)
        key = (realm, map)
        hit = spawn_cache.get(key)
        if not hit or time.time() - hit[0] > 600:
            rows = await asyncio.to_thread(
                ctx.names.query, f.cfg.world_db,
                "SELECT c.guid, c.id, c.position_x, c.position_y, c.position_z, t.name "
                "FROM creature c LEFT JOIN creature_template t ON t.entry = c.id WHERE c.map = %s", (map,))
            hit = (time.time(), [[r["guid"], r["id"], round(r["position_x"], 1), round(r["position_y"], 1),
                                  round(r["position_z"], 1), r["name"]] for r in rows])
            spawn_cache[key] = hit
        return {**f.envelope(), "map": map, "count": len(hit[1]),
                "fields": ["guid", "entry", "x", "y", "z", "name"], "spawns": hit[1]}

    @app.get("/api/{realm}/render")
    async def render_png(realm: str, char: str | None = None, map: int | None = None, x: float | None = None,
                         y: float | None = None, radius: float = 150, size: int = 768, trail_minutes: float = 10,
                         _=Depends(require_admin)):
        from .render import render
        f = feed_for(realm)
        snap = f.snapshot or {}
        p = f.players_by_name.get(char.lower()) if char else None
        if char and not p:
            raise HTTPException(404, f"{char!r} is not online on {realm}")
        if p:
            map, x, y = p["map"], p["pos"][0], p["pos"][1]
        if map is None or x is None or y is None:
            raise HTTPException(400, "give char=<name>, or map, x and y")
        players = [dict(f.player_summary(q), pos=q["pos"]) for q in snap.get("players", []) if q["map"] == map]
        view = await f.view_snapshot(map)
        trail = None
        if char:
            pts = ctx.store.trail(realm, char, now_ms() - int(max(0.0, trail_minutes) * 60000))
            trail = [[q["t"], q["map"], q["zone"], q["x"], q["y"]] for q in pts if q["map"] == map]
        title = f"{realm} {ctx.game.map_name(map) or map}" + (f" - {p['name']}" if p else f" ({x:.0f}, {y:.0f})")
        floors = [w for w in manifest().get("worldmap", []) if w["map"] == map and w["kind"] == "floor"]
        png = await asyncio.to_thread(render, tiles_dir, map, x, y, radius, size, players, view["creatures"],
                                      trail, char, title, floors,
                                      ctx.game.maps.get(map, {}).get("type") in ("dungeon", "raid", "scenario"))
        return Response(png, media_type="image/png", headers={"Cache-Control": "no-store",
                        "X-Farsight-Data-Age": str(f.data_age_s())})

    @app.websocket("/api/{realm}/stream")
    async def stream(ws: WebSocket, realm: str):
        if role_of(ws.headers, ws.cookies) != "admin":
            await ws.close(code=4401)
            return
        origin = ws.headers.get("origin")
        if origin and urllib.parse.urlparse(origin).netloc != ws.headers.get("host"):
            await ws.close(code=4403)  # cookie-based socket from another site
            return
        f = ctx.feeds.get(realm)
        if not f:
            await ws.close(code=4404)
            return
        try:
            map_filter = int(ws.query_params["map"]) if "map" in ws.query_params else None
        except ValueError:
            map_filter = None
        await ws.accept()
        q = f.subscribe(map_filter)

        async def reader():
            while True:
                msg = json.loads(await ws.receive_text())
                if "map" in msg:
                    f.subscribers.get(q, {})["map"] = None if msg["map"] is None else int(msg["map"])
                    await ws.send_json(await f.view_snapshot(f.subscribers[q]["map"]))

        rtask = asyncio.create_task(reader())
        try:
            await ws.send_json(await f.view_snapshot(map_filter))
            await ws.send_json({"kind": "events", "realm": realm,
                                "events": [f.event_view(e) for e in ctx.store.events(realm, limit=50)]})
            while not rtask.done():
                try:
                    msg = await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    msg = {"kind": "ping", **f.envelope()}
                await ws.send_json(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            f.unsubscribe(q)
            rtask.cancel()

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
                "streams": len(f.subscribers),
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

    from .api_armory import register
    register(app, ctx, require_user, require_admin)
    from .api_dev import register as register_dev
    register_dev(app, ctx, require_admin)
    from .api_data import register as register_data
    register_data(app, ctx, require_admin)
    from .api_client import register as register_client
    register_client(app, ctx, require_admin)
    from .api_tests import register as register_tests
    register_tests(app, ctx, require_admin)
    from .api_remote import register as register_remote
    register_remote(app, ctx, require_user)
    return app
