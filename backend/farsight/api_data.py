"""Phase 6 endpoints, admin only: client-data cross-checks, duplicate/stacked spawns, spawn density.
All read-only (world DB through the SELECT-only user, client files from the server's extractor output)."""
from __future__ import annotations

import asyncio

from fastapi import Depends, HTTPException

from .store import now_ms


def register(app, ctx, require_admin) -> None:
    dc = ctx.datachecks

    def realm_ok(realm: str) -> str:
        if realm not in ctx.cfg.realms:
            raise HTTPException(404, f"unknown realm {realm!r}")
        return realm

    def kind_ok(kind: str) -> str:
        if kind not in ("creature", "gameobject"):
            raise HTTPException(400, "kind: creature or gameobject")
        return kind

    async def run(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/clientdata")
    async def clientdata(_: str = Depends(require_admin)):
        return {"t": now_ms(), **(await run(ctx.clientdata.summary))}

    @app.post("/api/{realm}/datacheck/run")
    async def datacheck_run(realm: str, samples: int = 20, actor: str = Depends(require_admin)):
        rep = await run(dc.run, realm_ok(realm), actor)
        ctx.store.audit(actor, "datacheck", {"realm": realm, "totals": rep["totals"], "seconds": rep["seconds"]})
        return _trim(rep, samples)

    @app.get("/api/{realm}/datacheck")
    async def datacheck(realm: str, check: str | None = None, samples: int = 20, _: str = Depends(require_admin)):
        rep = await run(dc.last, realm_ok(realm))
        if not rep:
            raise HTTPException(404, "no data check has run on this realm yet (POST .../datacheck/run)")
        if check:
            c = next((c for c in rep["checks"] if c["id"] == check), None)
            if not c:
                raise HTTPException(404, f"no check {check!r}")
            return {"realm": realm, "t": rep["t"], **c}
        return _trim(rep, samples)

    @app.get("/api/{realm}/datacheck/spell-bonus")
    async def datacheck_spell_bonus(realm: str, group: str | None = None, spell: int | None = None,
                                    _: str = Depends(require_admin)):
        return await run(dc.spell_bonus, realm_ok(realm), group, spell)

    @app.get("/api/{realm}/datacheck/history")
    async def datacheck_history(realm: str, _: str = Depends(require_admin)):
        return {"realm": realm, "t": now_ms(), "runs": await run(dc.history, realm_ok(realm))}

    @app.get("/api/{realm}/spawns/stacked")
    async def stacked(realm: str, kind: str = "creature", map: int | None = None, radius: float = 1.0,
                      stack_radius: float = 0.3, limit: int = 200, _: str = Depends(require_admin)):
        radius = max(0.05, min(radius, 10.0))
        stack_radius = max(0.0, min(stack_radius, radius))
        return {"t": now_ms(), **(await run(dc.stacked, realm_ok(realm), kind_ok(kind), map, radius, stack_radius,
                                             max(1, min(limit, 5000))))}

    @app.get("/api/{realm}/density")
    async def density(realm: str, zone: str | None = None, map: int | None = None, cell: float = 50.0,
                      kind: str = "creature", factor: float = 4.0, min_flag: int = 20, top: int = 30,
                      grid: str = "all", _: str = Depends(require_admin)):
        if grid not in ("all", "flagged", "none"):
            raise HTTPException(400, "grid: all, flagged or none")
        return {"t": now_ms(), **(await run(dc.density, realm_ok(realm), zone, map, cell, kind_ok(kind), factor,
                                             max(2, min_flag), max(1, min(top, 500)), grid))}

    @app.get("/api/{realm}/density/hotspots")
    async def hotspots(realm: str, kind: str = "creature", cell: float = 50.0, min_count: int = 40,
                       limit: int = 100, _: str = Depends(require_admin)):
        cell = max(10.0, min(cell, 1000.0))
        return {"t": now_ms(), **(await run(dc.hotspots, realm_ok(realm), kind_ok(kind), cell, max(2, min_count),
                                             max(1, min(limit, 2000))))}


def _trim(rep: dict, samples: int) -> dict:
    samples = max(0, min(samples, 200))
    return {**rep, "checks": [{**c, "samples": c.get("samples", [])[:samples]} for c in rep["checks"]]}
