"""Phase 5 endpoints, admin only: commands (RA), the "why" explainer, DEV snapshots, test characters,
game events. The checks that matter (allowlist, DEV-only, database guards) live in commands.py and
devtools.py, so the CLI, the web page and anything else get the same answers."""
from __future__ import annotations

import asyncio

from fastapi import Depends, HTTPException, Request

from .devtools import DevError
from .headless import ClientError
from .store import now_ms


def register(app, ctx, require_admin) -> None:
    cmds, dev, why = ctx.commands, ctx.devtools, ctx.why

    def realm_ok(realm: str) -> str:
        if realm not in ctx.cfg.realms:
            raise HTTPException(404, f"unknown realm {realm!r}")
        return realm

    async def run(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except DevError as e:
            raise HTTPException(400, str(e)) from e

    async def body(request: Request) -> dict:
        try:
            b = await request.json()
        except ValueError:
            b = {}
        if not isinstance(b, dict):
            raise HTTPException(400, "JSON object body expected")
        return b

    def env(realm: str | None = None) -> dict:
        return {**({"realm": realm} if realm else {}), "t": now_ms()}

    # ---------------- commands ----------------
    @app.get("/api/{realm}/commands/allowed")
    async def allowed(realm: str, _: str = Depends(require_admin)):
        return {**env(realm), **cmds.allowed(realm_ok(realm))}

    @app.post("/api/{realm}/command")
    async def command(realm: str, request: Request, actor: str = Depends(require_admin)):
        b = await body(request)
        c = b.get("command")
        if not isinstance(c, str):
            raise HTTPException(400, "body: {\"command\": \"...\", \"confirm\": false}")
        res = await asyncio.to_thread(cmds.run, actor, realm_ok(realm), c, bool(b.get("confirm")), "api")
        return {**env(realm), **res}

    @app.get("/api/commands/log")
    async def command_log(realm: str | None = None, limit: int = 50, since: int = 0, _: str = Depends(require_admin)):
        rows = await asyncio.to_thread(ctx.store.audit_log, ["command"], since, limit, realm)
        return {**env(), "commands": [{"id": r["id"], "t": r["t"], "actor": r["actor"], **r["details"]} for r in rows]}

    @app.get("/api/audit")
    async def audit(action: str | None = None, limit: int = 100, since: int = 0, _: str = Depends(require_admin)):
        rows = await asyncio.to_thread(ctx.store.audit_log, action.split(",") if action else None, since, limit)
        return {**env(), "audit": rows}

    # ---------------- why ----------------
    @app.get("/api/{realm}/why/quest/{quest_id}")
    async def why_quest(realm: str, quest_id: int, char: str | None = None, _: str = Depends(require_admin)):
        return {**env(realm), **await run(why.quest, realm_ok(realm), quest_id, char)}

    @app.get("/api/{realm}/why/npc/{entry}")
    async def why_npc(realm: str, entry: int, _: str = Depends(require_admin)):
        res = await run(why.npc, realm_ok(realm), entry, None)
        if "error" in res:
            raise HTTPException(404, res["error"])
        return {**env(realm), **res}

    @app.get("/api/{realm}/why/spawn/{guid}")
    async def why_spawn(realm: str, guid: int, _: str = Depends(require_admin)):
        res = await run(why.npc, realm_ok(realm), None, guid)
        if "error" in res:
            raise HTTPException(404, res["error"])
        return {**env(realm), **res}

    @app.get("/api/{realm}/why/visible/{entry}")
    async def why_visible(realm: str, entry: int, char: str, guid: int | None = None, live: bool = False,
                          actor: str = Depends(require_admin)):
        """Which spawns of creature `entry` (or spawn `guid`) the character can see, and where each phase comes
        from. live=true runs .save and .gps as the character (Farsight's own characters, DEV), after the
        running test if any."""
        from .phasewhy import parse_gps
        realm = realm_ok(realm)
        lv = None
        if live:
            if realm != ctx.cfg.devtools_realm:
                raise HTTPException(400, "live checks run on DEV only")
            try:
                async with ctx.runner.lock:
                    await ctx.headless.gm(realm, actor, "save", 0, char)
                    g = await ctx.headless.gm(realm, actor, "gps", 0, char, wait=2.0)
            except ClientError as e:
                raise HTTPException(409, f"live: {e}") from e
            lv = parse_gps(g["output"])
            lv["output"] = g["output"]
        res = await run(ctx.phasewhy.visible, realm, char, None if guid else entry, guid, lv)
        if "error" in res:
            raise HTTPException(404, res["error"])
        if lv:
            res["gps"] = lv["output"]
        return {**env(realm), **res}

    # ---------------- single test characters: saved states (DEV, Farsight's own characters) ----------------
    from .charsaves import SaveError

    async def saves_call(coro):
        try:
            return await coro
        except SaveError as e:
            raise HTTPException(400, str(e)) from e
        except ClientError as e:
            raise HTTPException(409, str(e)) from e

    # ---------------- live creatures ----------------
    @app.get("/api/dev/units/{name}")
    async def units(name: str, entry: int | None = None, radius: float = 50, objects: bool = False,
                    _: str = Depends(require_admin)):
        """Live creatures around an online DEV character (mod-farsight /v1/units): in-map guid, entry,
        spawn, alive, hp, in combat, boss. `objects`: the game objects instead (chests, doors; hidden ones too)."""
        realm = ctx.cfg.devtools_realm
        p = ctx.feeds[realm].players_by_name.get(name.lower())
        if not p:
            raise HTTPException(404, f"{name} is not online on {realm}")
        try:
            return {**env(realm), "character": p["name"], **await ctx.headless.units(realm, int(p["guid"]), entry, radius, objects)}
        except ClientError as e:
            raise HTTPException(409, str(e)) from e

    # ---------------- spell audit ----------------
    from .spellaudit import AuditError

    @app.post("/api/dev/audit")
    async def audit_start(request: Request, actor: str = Depends(require_admin)):
        """Body: {"character": "Fsmage", "spells": [ids] (default: all its class damage/heal spells), "casts": 3,
        "spec": tab index 0-3, spec id or name (optional: set that spec first)}."""
        b = await request.json()
        if not b.get("character"):
            raise HTTPException(400, "character is required")
        try:
            return {**env(ctx.cfg.devtools_realm), **await ctx.audit.start(
                actor, ctx.cfg.devtools_realm, str(b["character"]), [int(x) for x in b.get("spells") or []] or None,
                int(b.get("casts", 3)), spec=b.get("spec"))}
        except (AuditError, PermissionError) as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/dev/audits")
    async def audits(limit: int = 30, _: str = Depends(require_admin)):
        return {**env(ctx.cfg.devtools_realm), "current": (ctx.audit.current or {}).get("id"),
                "queue": list(ctx.audit.queue), "audits": await asyncio.to_thread(ctx.audit.list, limit)}

    @app.get("/api/dev/audits/{aid}")
    async def audit_get(aid: int, flagged: bool = False, _: str = Depends(require_admin)):
        try:
            a = await asyncio.to_thread(ctx.audit.get, aid)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        if flagged:
            a["spells"] = [s for s in a["spells"] if s.get("flag")]
        return {**env(ctx.cfg.devtools_realm), **a}

    # ---------------- quest test generator ----------------
    from .questgen import GenError

    @app.get("/api/dev/questgen/{quest}")
    async def questgen_one(quest: int, save: bool = False, _: str = Depends(require_admin)):
        """The generated scenario for one quest; save=true stores it (runnable as qgen-<id>)."""
        try:
            sc = await asyncio.to_thread(ctx.questgen.generate, quest)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except GenError as e:
            raise HTTPException(422, str(e)) from e
        out = {**env(ctx.cfg.devtools_realm), "scenario": sc}
        if save:
            await asyncio.to_thread(ctx.questgen.save, sc)
            out["saved"] = sc["name"]
        return out

    @app.post("/api/dev/questgen/zone/{zone}")
    async def questgen_zone(zone: int, limit: int = 1000, _: str = Depends(require_admin)):
        """Generate and save a scenario for every quest of a zone (quest_template.ZoneOrSort)."""
        return {**env(ctx.cfg.devtools_realm), **await asyncio.to_thread(ctx.questgen.generate_zone, zone, limit)}

    @app.post("/api/dev/questgen/zones")
    async def questgen_zones(zones: str, limit: int = 1000, actor: str = Depends(require_admin)):
        """Regenerate several zones in the background (zones=5785,5805,...); survives a backend restart."""
        try:
            zl = [int(z) for z in zones.split(",") if z.strip()]
        except ValueError as e:
            raise HTTPException(400, "zones: comma-separated zone ids") from e
        if not zl:
            raise HTTPException(400, "no zones")
        try:
            return {**env(ctx.cfg.devtools_realm), "job": await ctx.questgen.start_job(zl, limit, actor)}
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/dev/questaudit")
    async def questaudit(zone: int | None = None, quest: int | None = None, verdict: str | None = None,
                         _: str = Depends(require_admin)):
        """Static quest audit: objectives nothing in the data can complete (no_source) or only unkillable
        spawns give (unkillable), for a zone, one quest, or every quest in the game."""
        out = await asyncio.to_thread(ctx.questaudit.audit, zone, quest)
        if verdict:
            out["findings"] = [f for f in out["findings"] if f["verdict"] == verdict]
        return {**env(ctx.cfg.devtools_realm), **out}

    @app.get("/api/dev/questaudit/phases")
    async def questaudit_phases(zone: int | None = None, quest: int | None = None, verdict: str | None = None,
                                _: str = Depends(require_admin)):
        """Phase audit: quest givers, enders and targets a player can't see (phase_unreachable,
        hidden_by_quest_phase)."""
        out = await asyncio.to_thread(ctx.phaseaudit.audit, zone, quest)
        if verdict:
            out["findings"] = [f for f in out["findings"] if f["verdict"] == verdict]
        return {**env(ctx.cfg.devtools_realm), **out}

    @app.get("/api/dev/gaps")
    async def gaps(only: str | None = None, ids: bool = False, save: bool = True, _: str = Depends(require_admin)):
        """Re-measure the SkyFire_548 gap issues (quests, scripts, loot, sai) on the DEV world DB: counts, split,
        change since the last run (stored), ids with ids=true. only: comma-separated gaps."""
        sel = [g.strip() for g in only.split(",") if g.strip()] if only else None
        if sel and any(g not in ("quests", "scripts", "loot", "sai") for g in sel):
            raise HTTPException(400, "only: quests, scripts, loot, sai")
        return {**env(ctx.cfg.devtools_realm), **await asyncio.to_thread(ctx.gaps.run, sel, ids, save)}

    # ---------------- playerbots quest tests (#17) ----------------
    @app.get("/api/{realm}/bots/tests")
    async def bot_tests(realm: str, since_id: int = 0, quest: int | None = None, limit: int = 50,
                        _: str = Depends(require_admin)):
        """playerbots_test_results rows, newest first (mod-playerbots, mod-tester-playerbots#4)."""
        from .botquest import BotQuestError
        try:
            rows = await asyncio.to_thread(ctx.botquests.results, realm_ok(realm), since_id, quest, limit)
        except BotQuestError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e
        return {**env(realm), "results": rows}

    @app.get("/api/{realm}/bots/testbots")
    async def bot_testbots(realm: str, _: str = Depends(require_admin)):
        return {**env(realm), "testbots": await asyncio.to_thread(ctx.botquests.test_bots, realm_ok(realm))}

    @app.post("/api/{realm}/bots/test")
    async def bot_test(realm: str, request: Request, actor: str = Depends(require_admin)):
        """{quests: [ids], bot | race (+ class), prep, timeout (1800 s each), keep}: runs them one after another in
        the background; GET /api/bots/test/{job} for the results."""
        from .botquest import BotQuestError
        b = await body(request)
        quests = [int(q) for q in (b.get("quests") or [])]
        opts = {k: b[k] for k in ("bot", "race", "cls", "prep", "keep", "level") if b.get(k) is not None}
        if b.get("class"):
            opts["cls"] = b["class"]
        opts["timeout"] = float(b.get("timeout") or 1800)
        try:
            job = await asyncio.to_thread(ctx.botquests.start, actor, realm_ok(realm), quests, **opts)
        except BotQuestError as e:
            raise HTTPException(400, str(e)) from e
        return {**env(realm), "job": job}

    @app.get("/api/bots/test/{job_id}")
    async def bot_test_job(job_id: int, _: str = Depends(require_admin)):
        try:
            return {**env(), "job": ctx.botquests.job(job_id)}
        except LookupError as e:
            raise HTTPException(404, str(e)) from e

    @app.get("/api/dev/gaps/history")
    async def gaps_history(gap: str | None = None, limit: int = 20, _: str = Depends(require_admin)):
        """Earlier `gaps` runs: counts and split per gap, newest first."""
        return {**env(ctx.cfg.devtools_realm), "runs": await asyncio.to_thread(ctx.gaps.history, gap, limit)}

    @app.get("/api/dev/questgen-job")
    async def questgen_job(full: bool = False, _: str = Depends(require_admin)):
        """The background regeneration: progress, per-zone counts (full=true: every quest's result)."""
        return {**env(ctx.cfg.devtools_realm),
                "job": ctx.questgen.job_results() if full else ctx.questgen.job()}

    @app.get("/api/dev/charsaves")
    async def charsaves(name: str | None = None, _: str = Depends(require_admin)):
        return {**env(ctx.cfg.devtools_realm), "saves": await asyncio.to_thread(ctx.charsaves.list, name)}

    @app.post("/api/dev/charsaves/{name}")
    async def charsave_save(name: str, request: Request, actor: str = Depends(require_admin)):
        b = await body(request)
        return {**env(ctx.cfg.devtools_realm), **await saves_call(
            ctx.charsaves.save(actor, ctx.cfg.devtools_realm, name, b.get("label", ""), str(b.get("note", ""))))}

    @app.post("/api/dev/charsaves/{name}/{label}/restore")
    async def charsave_restore(name: str, label: str, actor: str = Depends(require_admin)):
        if ctx.runner.lock.locked() and not (ctx.runner.current or {}).get("restoring"):
            raise HTTPException(409, "a test is running; try again when it's done")
        return {**env(ctx.cfg.devtools_realm), **await saves_call(
            ctx.charsaves.restore(actor, ctx.cfg.devtools_realm, name, label))}

    @app.delete("/api/dev/charsaves/{name}/{label}")
    async def charsave_delete(name: str, label: str, actor: str = Depends(require_admin)):
        try:
            return {**env(ctx.cfg.devtools_realm), **await asyncio.to_thread(ctx.charsaves.delete, actor, name, label)}
        except SaveError as e:
            raise HTTPException(404, str(e)) from e

    # ---------------- DEV snapshots ----------------
    @app.get("/api/{realm}/snapshots")
    async def snapshots(realm: str, _: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), "database": await run(dev.target_db), "snapshots": await run(dev.snapshots)}

    @app.post("/api/{realm}/snapshots")
    async def snapshot_save(realm: str, request: Request, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        b = await body(request)
        return {**env(realm), **await run(dev.save, actor, str(b.get("name", "")), str(b.get("note", "")))}

    @app.post("/api/{realm}/snapshots/{name}/restore")
    async def snapshot_restore(realm: str, name: str, request: Request, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        b = await body(request)
        return {**env(realm), **await run(dev.restore, actor, name, bool(b.get("confirm")))}

    @app.delete("/api/{realm}/snapshots/{name}")
    async def snapshot_delete(realm: str, name: str, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), **await run(dev.delete, actor, name)}

    # ---------------- test characters ----------------
    @app.get("/api/{realm}/gearset")
    async def gearset(realm: str, class_id: int, race: int, level: int = 90, ilvl: int = 463, spec: int | None = None,
                      _: str = Depends(require_admin)):
        return {**env(realm), **await run(dev.gear_set, realm_ok(realm), class_id, race, spec, level, ilvl)}

    @app.post("/api/{realm}/testchar")
    async def testchar(realm: str, request: Request, actor: str = Depends(require_admin)):
        b = await body(request)
        if not b.get("name"):
            raise HTTPException(400, "body: {\"name\", \"level\", \"ilvl\", \"spec\", \"gold\"}")

        def num(k, lo, hi):
            v = b.get(k)
            if v in (None, ""):
                return None
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
            if not lo <= v <= hi:
                raise HTTPException(400, f"{k} must be {lo}-{hi}")
            return v
        name = str(b["name"]).strip().capitalize()
        level, ilvl, spec, gold = num("level", 1, 90), num("ilvl", 1, 600), num("spec", 1, 1000), num("gold", 0, 100000) or 0
        race, cls, gender = num("race", 1, 30), num("class", 1, 11), num("gender", 0, 1) or 0
        await run(dev.dev_realm, realm)
        rows = await asyncio.to_thread(ctx.armory.q, ctx.cfg.realms[realm].characters_db,
                                       "SELECT c.race, c.class, c.level, a.username FROM characters c LEFT JOIN "
                                       + ctx.cfg.auth_db + ".account a ON a.id = c.account WHERE c.name = %s "
                                       "AND c.deleteDate IS NULL", (name,))
        own = set(ctx.headless._gm_files())
        if race or cls:
            if not (race and cls):
                raise HTTPException(400, "creating a character needs both race and class")
            if rows:
                raise HTTPException(409, f"{name} already exists; leave out race/class to prepare it")
        in_game = bool(race and cls) or (rows and (rows[0]["username"] or "").upper() in own and b.get("in_game", True))
        if not in_game:
            return {**env(realm), **await run(dev.testchar, actor, realm, name, level, ilvl, spec, gold)}
        # in-game path: Farsight's own GM accounts, through the headless client (create, level, add, equip, save)
        r_, c_, lvl0 = (race, cls, 1) if race else (rows[0]["race"], rows[0]["class"], rows[0]["level"])
        gear = await run(dev.gear_set, realm, c_, r_, spec, level or lvl0, ilvl) if ilvl else None
        items = [v["id"] for v in gear["items"].values() if v] if gear else []
        try:
            res = await ctx.headless.create_and_equip(realm, actor, name, race, cls, gender, level, items, gold)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ClientError as e:
            raise HTTPException(409, str(e)) from e
        return {**env(realm), "path": "in_game", "gear": gear, **res}

    # ---------------- time controls ----------------
    @app.get("/api/{realm}/game-events")
    async def game_events(realm: str, _: str = Depends(require_admin)):
        return {**env(realm), **await run(dev.events, realm_ok(realm))}

    @app.post("/api/{realm}/game-events/{event_id}/{action}")
    async def game_event(realm: str, event_id: int, action: str, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        if action not in ("start", "stop"):
            raise HTTPException(400, "start or stop")
        return {**env(realm), **await asyncio.to_thread(cmds.run, actor, realm, f"event {action} {event_id}", False, "time")}

    async def hc(coro):
        try:
            return await coro
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ClientError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/{realm}/reset/cooldowns/{name}")
    async def reset_cooldowns(realm: str, name: str, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), **await hc(ctx.headless.reset_cooldowns(realm, actor, name))}

    @app.post("/api/{realm}/reset/lockouts/{name}")
    async def reset_lockouts(realm: str, name: str, map: int | None = None, difficulty: int | None = None,
                             actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), **await hc(ctx.headless.unbind(realm, actor, name, map, difficulty))}

    @app.post("/api/{realm}/reset/respawn")
    async def reset_respawn(realm: str, map: int, x: float, y: float, z: float, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), **await hc(ctx.headless.respawn(realm, actor, map, x, y, z))}

    @app.post("/api/{realm}/revive/{name}")
    async def revive(realm: str, name: str, actor: str = Depends(require_admin)):
        await run(dev.dev_realm, realm)
        return {**env(realm), **await asyncio.to_thread(cmds.run, actor, realm, f"revive {name}", False, "time")}
