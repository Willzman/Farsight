"""Phase 8 endpoints, admin only: test runner, sweeps, build compare, coverage, known issues, combat log
capture and the player feedback view. DEV-only is enforced in runner.py and combat.py."""
from __future__ import annotations

import asyncio

from fastapi.responses import FileResponse
from fastapi import Depends, HTTPException, Request

from .combat import CombatError
from .headless import ClientError
from .store import now_ms


def register(app, ctx, require_admin) -> None:
    rn, iss, cb = ctx.runner, ctx.issues, ctx.combat

    def env(*dicts, **kw) -> dict:
        out = {"t": now_ms()}
        for d in dicts:
            out.update(d)
        out.update(kw)
        return out

    async def body(request: Request) -> dict:
        try:
            b = await request.json()
        except ValueError:
            b = {}
        if not isinstance(b, dict):
            raise HTTPException(400, "JSON object body expected")
        return b

    async def guard(coro):
        try:
            return await coro
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except (ValueError, ClientError, CombatError, RuntimeError) as e:
            raise HTTPException(400, str(e)) from e

    async def sync(fn, *a):
        async def inner():
            return fn(*a)
        return await guard(inner())

    # ---------------- scenarios and runs ----------------
    @app.get("/api/tests/scenarios")
    async def scenarios(_: str = Depends(require_admin)):
        return env(folder=str(rn.folder), scenarios=rn.scenarios())

    @app.get("/api/tests/scenarios/{name}")
    async def scenario(name: str, _: str = Depends(require_admin)):
        return env(await sync(rn.scenario, name))

    @app.post("/api/{realm}/tests/run")
    async def run(realm: str, request: Request, wait: bool = False, actor: str = Depends(require_admin)):
        """Body: {"scenario": "<name>"} for a saved one, or a whole scenario {"name", "steps", ...}."""
        b = await body(request)
        sc = await sync(rn.scenario, b["scenario"]) if isinstance(b.get("scenario"), str) else b
        res = await guard(rn.start(actor, realm, sc, wait=wait))
        return env({'realm': realm}, res)

    @app.get("/api/tests/runs")
    async def runs(scenario: str | None = None, status: str | None = None, sweep: int | None = None,
                   build: str | None = None, limit: int = 50, _: str = Depends(require_admin)):
        return env(current=rn.current, runs=rn.runs(scenario, status, sweep, build, limit))

    @app.get("/api/tests/runs/{rid}")
    async def run_show(rid: int, _: str = Depends(require_admin)):
        return env(await sync(rn.run, rid))

    # ---------------- sweeps ----------------
    @app.post("/api/{realm}/tests/sweep")
    async def sweep(realm: str, request: Request, actor: str = Depends(require_admin)):
        """Body: {"baseline": "<snapshot>" or null, "tags": [...], "scenarios": [names], "on_dev": bool}. Asked of DEV, the sweep runs on
        the sweep realm ([runner] sweep_realm) when there is one, unless on_dev: DEV is then only read. On DEV, a
        baseline restore restarts the DEV realm."""
        b = await body(request)
        baseline = b.get("baseline", ctx.cfg.sweep_baseline or None)
        if realm == ctx.cfg.devtools_realm and not b.get("on_dev") and ctx.cfg.test_realm(ctx.cfg.sweep_realm):
            realm = ctx.cfg.sweep_realm
        if baseline and not b.get("confirm") and realm == ctx.cfg.devtools_realm:
            return env(needs_confirm=True, message=f"the sweep restores DEV snapshot {baseline!r} first (every DEV "
                       "character is replaced and the DEV realm restarts"
                       + ("; DEV is put back as it was afterwards, with a second restart" if ctx.cfg.sweep_put_back else "")
                       + "); pass confirm=true, or baseline=null")
        tags = b.get("tags")
        names = b.get("scenarios")
        return env({'realm': realm}, await guard(rn.sweep(actor, realm, baseline, tags if isinstance(tags, list) else None,
                                                          names=[str(n) for n in names] if isinstance(names, list) else None)))

    @app.post("/api/{realm}/tests/sweeps/{sid}/resume")
    async def sweep_resume(realm: str, sid: int, actor: str = Depends(require_admin)):
        """Carry on an interrupted sweep with the tests it hasn't finished on the current build."""
        return env({'realm': realm}, await guard(rn.resume(sid)))

    @app.post("/api/{realm}/tests/build-check")
    async def build_check(realm: str, actor: str = Depends(require_admin)):
        """Test the current DEV build now: smoke scenarios + the scenarios of every open PR in the build."""
        return env({'realm': realm}, await guard(rn.build_check(actor, realm)))

    @app.get("/api/tests/prs/{number}")
    async def pr_report(number: int, _: str = Depends(require_admin)):
        return env(await rn.pr_report(number))

    @app.get("/api/tests/sweeps")
    async def sweeps(limit: int = 20, _: str = Depends(require_admin)):
        return env(schedule={"time": ctx.cfg.sweep_time or None, "baseline": ctx.cfg.sweep_baseline or None,
                             "tags": ctx.cfg.sweep_tags,
                             "realm": ctx.cfg.sweep_realm or ctx.cfg.devtools_realm}, sweeps=rn.sweeps(limit))

    @app.get("/api/tests/nightly")
    async def nightly_list(limit: int = 30, _: str = Depends(require_admin)):
        """Nightly reports (newest first): whether anything changed, and how much."""
        return env(audits=ctx.cfg.nightly_audits, reports=await sync(ctx.nightly.list, limit))

    @app.get("/api/tests/nightly/{sid}")
    async def nightly_show(sid: str, _: str = Depends(require_admin)):
        """One nightly report (sid "latest" for the newest): only what changed since the previous runs."""
        return env(await sync(ctx.nightly.get, None if sid == "latest" else int(sid)))

    @app.get("/api/tests/sweeps/{sid}")
    async def sweep_show(sid: int, _: str = Depends(require_admin)):
        return env(await sync(rn.sweep_report, sid))

    # ---------------- builds, compare, coverage ----------------
    @app.get("/api/tests/builds")
    async def builds(limit: int = 30, _: str = Depends(require_admin)):
        return env(builds=rn.builds(limit))

    @app.get("/api/tests/compare")
    async def compare(a: str, b: str, _: str = Depends(require_admin)):
        res = await guard(asyncio.to_thread(rn.compare, a, b))
        return env(res)

    @app.get("/api/tests/coverage")
    async def coverage(kind: str | None = None, _: str = Depends(require_admin)):
        return env(rn.coverage(kind))

    # ---------------- known issues ----------------
    @app.get("/api/tests/issues")
    async def issues(status: str | None = "open", _: str = Depends(require_admin)):
        return env(github=iss.github_status(), issues=iss.list(None if status == "all" else status))

    @app.get("/api/tests/issues/{iid}")
    async def issue(iid: int, _: str = Depends(require_admin)):
        return env(await sync(iss.get, iid))

    @app.post("/api/tests/issues/{iid}")
    async def issue_set(iid: int, request: Request, actor: str = Depends(require_admin)):
        b = await body(request)
        return env(await guard(iss.set_status(actor, iid, str(b.get("status", "")))))

    # ---------------- player feedback (read-only) ----------------
    @app.get("/api/feedback")
    async def feedback(days: int = 30, limit: int = 50, _: str = Depends(require_admin)):
        res = await guard(asyncio.to_thread(iss.feedback, max(1, min(days, 365)), max(1, min(limit, 500))))
        return env(res)

    @app.get("/api/feedback/screenshots/{aid}")
    async def feedback_screenshot(aid: int, _: str = Depends(require_admin)):
        p = await guard(asyncio.to_thread(iss.screenshot, aid))
        return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/feedback/crashes/{cid}")
    async def feedback_crash(cid: int, _: str = Depends(require_admin)):
        return env(await guard(asyncio.to_thread(iss.crash_log, cid)))

    # ---------------- combat log capture ----------------
    @app.post("/api/{realm}/combat/start")
    async def combat_start(realm: str, request: Request, actor: str = Depends(require_admin)):
        b = await body(request)
        chars = b.get("characters")
        if not isinstance(chars, list) or not chars:
            raise HTTPException(400, 'body: {"characters": ["Name", ...], "max_seconds": 900}')
        if rn.lock.locked():
            raise HTTPException(409, "a test is running; it may be using the capture")
        res = await guard(cb.start(realm, [str(c) for c in chars], None, b.get("max_seconds")))
        ctx.store.audit(actor, "combat_start", {"realm": realm, "characters": res["capturing"]})
        return env({'realm': realm}, res)

    @app.get("/api/{realm}/combat")
    async def combat_peek(realm: str, _: str = Depends(require_admin)):
        return env({'realm': realm}, await guard(cb.peek(realm)))

    @app.post("/api/{realm}/combat/stop")
    async def combat_stop(realm: str, _: str = Depends(require_admin)):
        return env({'realm': realm}, await guard(cb.stop(realm)))
