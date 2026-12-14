"""Armory, guild, Auction House, calendar, talents and realm status endpoints (Phase 4).

Players (non-GM game accounts) may only ask for the STABLE realm: any other realm answers 404, the
same as a realm that doesn't exist, so they can't even learn what's there. Admins see every realm.
"""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from fastapi import Depends, HTTPException
from fastapi.responses import FileResponse

from .armory import NotFound
from . import pawn
from .auth import Who
from .store import now_ms

ICON_RE = re.compile(r"^[a-z0-9_\-]{1,80}$")


def register(app, ctx, require_user, require_admin) -> None:
    armory = ctx.armory
    icons_dir = Path(ctx.cfg.tiles_dir).parent / "icons"

    def realm_for(who: Who, realm: str) -> str:
        if realm not in ctx.cfg.realms or realm not in who.realms(ctx.cfg.realms):
            raise HTTPException(404, f"unknown realm {realm!r}")
        return realm

    async def run(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except NotFound as e:
            raise HTTPException(404, str(e)) from e

    def envelope(realm: str) -> dict:
        return {"realm": realm, "source": "db", "t": now_ms()}

    @app.get("/icons/{name}.webp")
    async def icon(name: str, _=Depends(require_user)):
        f = icons_dir / f"{name.lower()}.webp"
        if not ICON_RE.match(name.lower()) or not f.is_file():
            f = icons_dir / "inv_misc_questionmark.webp"
            if not f.is_file():
                raise HTTPException(404, "no icon")
        return FileResponse(f, media_type="image/webp", headers={"Cache-Control": "private, max-age=2592000"})

    @app.get("/api/me")
    async def me(who: Who = Depends(require_user)):
        realms = who.realms(ctx.cfg.realms)
        chars = {}
        if who.account:
            for r in realms:
                chars[r] = await run(armory.own_characters, r, who.account)
        return {"role": who.role, "account": who.account, "realms": realms,
                "can_see_map": who.admin, "characters": chars,
                "session_expires": who.expires or None}

    @app.get("/api/realms")
    async def realms(who: Who = Depends(require_user)):
        out = []
        for key in who.realms(ctx.cfg.realms):
            r = ctx.cfg.realms[key]
            f = ctx.feeds.get(key)
            unit = ctx.watcher.units.get(r.unit, {})
            counts = await run(armory.realm_counts, key)
            item = {"key": key, "id": r.id, "name": r.name,
                    "online": unit.get("ActiveState") == "active" if unit else None,
                    "state": unit.get("ActiveState"), **counts}
            if not who.admin:  # players: no bot numbers, no internals
                item.pop("online_bots", None)
            else:
                item["feed"] = f.status if f else None
            out.append(item)
        return {"t": now_ms(), "realms": out}

    # ---------------- characters ----------------
    @app.get("/api/{realm}/characters")
    async def characters(realm: str, q: str = "", limit: int = 50, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        if len(q.strip()) < 2:
            raise HTTPException(400, "give at least 2 letters: q=<name>")
        rows = await run(armory.search, realm, q.strip(), limit)
        if not who.admin:
            for r in rows:
                r.pop("account", None)
        return {**envelope(realm), "count": len(rows), "characters": rows}

    @app.get("/api/{realm}/character/{name}")
    async def character(realm: str, name: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        c = await run(armory.character, realm, name, who.account, who.admin)
        if who.admin and realm in ctx.feeds:
            p = ctx.feeds[realm].players_by_name.get(name.lower())
            if p:
                c["live"] = {"hp_pct": p.get("hp_pct"), "map": p.get("map"), "zone": p.get("zone"),
                             "level": p.get("level")}
        c.pop("account", None) if not who.admin else None
        return {**envelope(realm), "character": c}

    # ---------------- Phase 9: 3D character viewer ----------------
    models_dir = Path(ctx.cfg.models_dir)

    @app.get("/api/{realm}/character/{name}/model")
    async def character_model(realm: str, name: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        c = await run(armory._char, realm, name)
        try:
            rec = await asyncio.to_thread(ctx.appearance.for_character, ctx.cfg.realms[realm], c["name"])
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(503, f"client data missing on the server: {e.filename}") from e
        return {**envelope(realm), **rec}

    @app.get("/api/models/file/{path:path}")
    async def model_file(path: str, _: Who = Depends(require_user)):
        root = models_dir.resolve()
        f = (models_dir / path).resolve()
        if root not in f.parents or f.suffix not in (".json", ".bin", ".png") or not f.is_file():
            raise HTTPException(404, "not converted")
        media = {".json": "application/json", ".bin": "application/octet-stream", ".png": "image/png"}[f.suffix]
        return FileResponse(f, media_type=media, headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/models/needed")
    async def models_needed(_: Who = Depends(require_admin)):
        return {"t": now_ms(), **await asyncio.to_thread(ctx.appearance.needed, ctx.cfg.realms)}

    @app.get("/api/{realm}/character/{name}/statistics")
    async def statistics_(realm: str, name: str, who: Who = Depends(require_user)):
        realm_for(who, realm)
        return {**envelope(realm), **await run(armory.statistics, realm, name)}

    @app.get("/api/{realm}/character/{name}/achievements")
    async def achievements(realm: str, name: str, incomplete: int = 0, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        return {**envelope(realm), **await run(armory.achievements, realm, name, bool(incomplete))}

    @app.get("/api/{realm}/character/{name}/collections")
    async def collections(realm: str, name: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        return {**envelope(realm), **await run(armory.collections, realm, name)}

    @app.get("/api/{realm}/character/{name}/progression")
    async def progression(realm: str, name: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        return {**envelope(realm), **await run(armory.progression, realm, name)}

    @app.get("/api/{realm}/character/{name}/activity")
    async def activity(realm: str, name: str, limit: int = 50, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        evs = ctx.store.events(realm, name=name, types=["loot", "level", "levelup", "boss_kill"], limit=500) \
            if who.admin else []
        return {**envelope(realm), **await run(armory.activity, realm, name, evs, max(1, min(limit, 200)))}

    # ---------------- guilds ----------------
    @app.get("/api/{realm}/guilds")
    async def guilds(realm: str, q: str = "", who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        rows = await run(armory.guild_search, realm, q.strip())
        return {**envelope(realm), "count": len(rows), "guilds": rows}

    @app.get("/api/{realm}/guild/{name}")
    async def guild(realm: str, name: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        g = await run(armory.guild, realm, name)
        if not who.admin:
            for m in g["roster"]:
                m.pop("account", None)
        return {**envelope(realm), "guild": g}

    # ---------------- items ----------------
    @app.get("/api/{realm}/items")
    async def items(realm: str, ids: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        try:
            id_list = [int(x) for x in ids.split(",") if x.strip()][:200]
        except ValueError as e:
            raise HTTPException(400, "ids=<id>,<id>,...") from e
        res = await run(armory.items, realm, id_list)
        return {**envelope(realm), "items": {str(k): v for k, v in res.items()}}

    # ---------------- Auction House ----------------
    @app.get("/api/{realm}/ah")
    async def ah(realm: str, q: str = "", house: str | None = None, quality: int | None = None,
                 item_class: int | None = None, subclass: int | None = None, min_level: int | None = None,
                 max_level: int | None = None, item: int | None = None, sort: str = "unit", limit: int = 50,
                 offset: int = 0, dir: str = "asc", usable_class: int | None = None, usable_level: int | None = None,
                 compare: str | None = None, spec: int | None = None, weights: str | None = None,
                 upgrades_only: int = 0, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        if house and house not in ("alliance", "horde", "neutral"):
            raise HTTPException(400, "house is alliance, horde or neutral")
        pctx, pinfo = None, None
        if compare:
            gear, pinfo = await pawn_setup(who, compare, spec, weights)
            pctx = (gear, pinfo["weights"], pinfo["class_id"])
        res = await run(armory.ah_search, realm, q, house, quality, item_class, subclass, min_level, max_level,
                        item, sort, limit, max(0, offset), dir == "desc", usable_class, usable_level, pctx,
                        bool(upgrades_only))
        return {**envelope(realm), "cache_s": 60, **({"pawn": pinfo} if pinfo else {}), **res}

    char_cache: dict = {}

    async def pawn_setup(who: Who, compare: str, spec: int | None, weights: str | None):
        """compare = '<realm>/<character>': that character's gear by slot and the weights to use."""
        crealm, _, cname = compare.partition("/")
        if not cname:
            raise HTTPException(400, "compare is <realm>/<character>")
        crealm = realm_for(who, crealm)
        key = (crealm, cname.lower(), who.account, who.admin)
        hit = char_cache.get(key)
        if not hit or time.time() - hit[0] > 60:
            hit = (time.time(), await run(armory.character, crealm, cname, who.account, who.admin))
            char_cache[key] = hit
            if len(char_cache) > 200:
                char_cache.clear()
        c = hit[1]
        sid, w = pawn.weights_for(spec or (c.get("spec") or {}).get("id"), c.get("class_id"))
        if weights:
            try:
                w = pawn.parse_weights(weights)
            except ValueError as e:
                raise HTTPException(400, str(e))
        gear = {g["slot"]: g["item"] for g in c.get("gear") or [] if g.get("item")}
        return gear, {"character": c["name"], "realm": crealm, "class_id": c.get("class_id"), "spec": sid,
                      "custom_weights": bool(weights), "weights": w,
                      "equipped": {s: pawn.score(it, w) for s, it in gear.items()}}

    @app.get("/api/pawn")
    async def pawn_weights(who: Who = Depends(require_user)):
        return {"stats": pawn.KEYS, "specs": {str(k): v for k, v in pawn.WEIGHTS.items()},
                "class_default_spec": pawn.CLASS_DEFAULT}

    @app.get("/api/{realm}/items/pawn")
    async def items_pawn(realm: str, ids: str, compare: str, spec: int | None = None, weights: str | None = None,
                         who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        try:
            idl = [int(x) for x in ids.split(",") if x.strip()][:200]
        except ValueError:
            raise HTTPException(400, "ids are numbers")
        gear, info = await pawn_setup(who, compare, spec, weights)
        items = await run(armory.items, realm, idl)
        return {**envelope(realm), "pawn": info,
                "items": {str(i): pawn.compare(items.get(i) or {}, gear, info["weights"], info["class_id"])
                          if armory.usable(items.get(i) or {}, info["class_id"]) else None for i in idl}}

    @app.get("/api/{realm}/ah/history/{item}")
    async def ah_history(realm: str, item: int, days: float = 14, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        rows = ctx.store.ah_history(realm, item, now_ms() - int(max(0.1, min(days, 90)) * 86400000))
        info = (await run(armory.items, realm, [item])).get(item)
        return {**envelope(realm), "item": info, "fields": ["t", "house", "listed", "min_buyout", "median_buyout"],
                "count": len(rows), "history": [[r["t"], r["house"], r["listed"], r["min_buyout"], r["median_buyout"]]
                                                for r in rows]}

    @app.get("/api/item-classes")
    async def item_classes(who: Who = Depends(require_user)):
        lk = await asyncio.to_thread(ctx.lookups.ensure)
        subs: dict[int, list] = {}
        for (c, s), name in sorted(lk.item_subclasses.items()):
            if name:
                subs.setdefault(c, []).append({"id": s, "name": name})
        return {"classes": [{"id": c, "name": n, "subclasses": subs.get(c, [])}
                            for c, n in sorted(lk.item_classes.items()) if n]}

    # ---------------- calendar ----------------
    @app.get("/api/{realm}/calendar")
    async def calendar(realm: str, who: Who = Depends(require_user)):
        realm = realm_for(who, realm)
        return {**envelope(realm), **await run(armory.calendar, realm, who.account, who.admin)}

    # ---------------- talent calculator data ----------------
    @app.get("/api/talents")
    async def talents(who: Who = Depends(require_user)):
        lk = await asyncio.to_thread(ctx.lookups.ensure)
        return {"classes": [{"id": cid, "name": name} for cid, name in sorted(lk.classes.items())]}

    glyph_cache: dict = {}

    @app.get("/api/talents/{class_id}")
    async def class_talents(class_id: int, who: Who = Depends(require_user)):
        lk = await asyncio.to_thread(ctx.lookups.ensure)
        if class_id not in lk.classes:
            raise HTTPException(404, "unknown class")
        if "by_class" not in glyph_cache:
            realm = who.realms(ctx.cfg.realms)[0]
            rows = await asyncio.to_thread(armory.q, ctx.cfg.realms[realm].world_db,
                                           "SELECT subclass, spellid_1, spellid_2, spellid_3 FROM item_template "
                                           "WHERE class = 16")
            spell_to_glyph = {s: g for g, s in lk.glyph_spell.items()}
            by_class: dict[int, set] = {}
            for r in rows:
                # glyph items: spell 1 is the generic "learn" (483), spell 2 teaches the glyph
                g = next((spell_to_glyph[s] for s in (r["spellid_2"], r["spellid_1"], r["spellid_3"])
                          if s in spell_to_glyph), None)
                if g:
                    by_class.setdefault(lk.glyph_class(g) or r["subclass"], set()).add(g)
            glyph_cache["by_class"] = by_class
            glyph_cache["t"] = time.time()
        glyphs = [lk.glyph(g) for g in sorted(glyph_cache["by_class"].get(class_id, ()))]
        glyphs = sorted((g for g in glyphs if g and g["name"]), key=lambda g: (g["type"], g["name"]))
        return {"class": {"id": class_id, "name": lk.classes[class_id]},
                "specs": lk.class_specs(class_id), "talents": lk.class_talents(class_id), "glyphs": glyphs}
