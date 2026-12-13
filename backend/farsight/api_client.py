"""Phase 7a endpoints, admin only: headless client sessions on the DEV realm (see headless.py)."""
from __future__ import annotations

from fastapi import Depends, HTTPException
from pydantic import BaseModel

from .headless import ClientError
from .store import now_ms


class CreateBody(BaseModel):
    name: str
    race: int
    class_id: int
    gender: int = 0


class EnterBody(BaseModel):
    name: str


class ChatBody(BaseModel):
    channel: str = "say"
    text: str
    to: str | None = None


def register(app, ctx, require_admin) -> None:
    hc = ctx.headless

    async def run(coro):
        try:
            return await coro
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ClientError as e:
            raise HTTPException(409, str(e)) from e

    def sync(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e

    @app.get("/api/client/sessions")
    async def sessions(_: str = Depends(require_admin)):
        return {"t": now_ms(), "sessions": hc.list()}

    @app.post("/api/{realm}/client/sessions")
    async def open_session(realm: str, actor: str = Depends(require_admin)):
        return await run(hc.open(realm, actor))

    @app.get("/api/client/sessions/{sid}/characters")
    async def characters(sid: int, _: str = Depends(require_admin)):
        return {"id": sid, "characters": await run(hc.characters(sid))}

    @app.post("/api/client/sessions/{sid}/characters")
    async def create(sid: int, body: CreateBody, actor: str = Depends(require_admin)):
        return await run(hc.create(sid, actor, body.name, body.race, body.class_id, body.gender))

    @app.post("/api/client/sessions/{sid}/enter")
    async def enter(sid: int, body: EnterBody, actor: str = Depends(require_admin)):
        return await run(hc.enter(sid, actor, body.name))

    @app.post("/api/client/sessions/{sid}/chat")
    async def chat(sid: int, body: ChatBody, actor: str = Depends(require_admin)):
        return await run(hc.chat(sid, actor, body.channel, body.text, body.to))

    @app.post("/api/client/sessions/{sid}/logout")
    async def logout(sid: int, actor: str = Depends(require_admin)):
        return await run(hc.logout(sid, actor))

    @app.delete("/api/client/sessions/{sid}")
    async def close(sid: int, _: str = Depends(require_admin)):
        return await run(hc.close(sid))

    @app.get("/api/client/sessions/{sid}/events")
    async def events(sid: int, since: int = 0, kind: str | None = None, limit: int = 200,
                     _: str = Depends(require_admin)):
        return sync(hc.events, sid, since, kind, min(max(limit, 1), 500))

    @app.get("/api/client/sessions/{sid}/packets")
    async def packets(sid: int, _: str = Depends(require_admin)):
        return sync(hc.packets, sid)
