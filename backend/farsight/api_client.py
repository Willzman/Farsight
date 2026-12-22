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


class OpenBody(BaseModel):
    account: str | None = None   # a DEV test player account for a remote session; none = service account
    kick: bool = False           # go ahead although the account is in game (the login kicks it)


class SearchBody(BaseModel):
    search: str = ""
    page: int = 0
    item_class: int | None = None
    subclass: int | None = None
    inv_type: int | None = None
    quality: int | None = None
    level_min: int = 0
    level_max: int = 0
    usable: bool = False
    exact: bool = False


class BidBody(BaseModel):
    auction: int
    price: int | None = None     # none = buyout
    confirm: str | None = None


class SellBody(BaseModel):
    item_guid: int
    count: int = 1
    bid: int
    buyout: int = 0
    hours: int = 12
    confirm: str | None = None


class TakeBody(BaseModel):
    mail: int
    money: int | None = None
    item_guid: int | None = None
    mailbox: int | None = None   # mailbox spawn the character stands at; none = remote (auction mail)


class ChatBody(BaseModel):
    channel: str = "say"
    text: str
    to: str | None = None


class MoveBody(BaseModel):
    x: float
    y: float
    z: float
    path: bool = True


class InteractBody(BaseModel):
    spawn: int | None = None
    entry: int | None = None
    approach: bool = False


class FaceBody(BaseModel):
    spawn: int | None = None
    o: float | None = None


class QuestBody(BaseModel):
    quest: int
    reward: int = 0


class GossipBody(BaseModel):
    index: int
    menu: int | None = None
    code: str = ""


class CharterBody(BaseModel):
    name: str = ""


class BattlegroundBody(BaseModel):
    type: int = 0


class EquipBody(BaseModel):
    slot: int = 0
    bag: int = 255
    to: int | None = None
    item: int | None = None     # equip this item id from wherever it is in the bags (bag/slot ignored)


class CastBody(BaseModel):
    spell: int
    target_spawn: int | None = None
    target_self: bool = False
    target_guid: int | None = None
    wait: float = 6.0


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

    def own(sid: int) -> int:
        """Admin routes reach only admin sessions (service account, DEV test accounts). A player's own
        remote session is theirs alone: admins may list it and close it, nothing else."""
        try:
            hc.owned(sid, 0)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        return sid

    @app.post("/api/client/sessions/{sid}/move")
    async def move(sid: int, body: MoveBody, actor: str = Depends(require_admin)):
        return await run(hc.move(own(sid), actor, body.x, body.y, body.z, body.path))

    @app.post("/api/client/sessions/{sid}/interact")
    async def interact(sid: int, body: InteractBody, actor: str = Depends(require_admin)):
        return await run(hc.interact(own(sid), actor, body.spawn, body.entry, body.approach))

    @app.post("/api/client/sessions/{sid}/face")
    async def face(sid: int, body: FaceBody, actor: str = Depends(require_admin)):
        return await run(hc.face(own(sid), actor, body.spawn, body.o))

    @app.post("/api/client/sessions/{sid}/quest/{action}")
    async def quest(sid: int, action: str, body: QuestBody, actor: str = Depends(require_admin)):
        return await run(hc.quest(own(sid), actor, action, body.quest, body.reward))

    @app.post("/api/client/sessions/{sid}/gossip")
    async def gossip(sid: int, body: GossipBody, actor: str = Depends(require_admin)):
        return await run(hc.gossip(own(sid), actor, body.index, body.menu, body.code))

    @app.post("/api/client/sessions/{sid}/charter/{action}")
    async def charter(sid: int, action: str, body: CharterBody, actor: str = Depends(require_admin)):
        return await run(hc.charter(own(sid), actor, action, body.name))

    @app.post("/api/client/sessions/{sid}/battleground/{action}")
    async def battleground(sid: int, action: str, body: BattlegroundBody, actor: str = Depends(require_admin)):
        return await run(hc.battleground(own(sid), actor, action, body.type))

    @app.post("/api/client/sessions/{sid}/cast")
    async def cast(sid: int, body: CastBody, actor: str = Depends(require_admin)):
        return await run(hc.cast(own(sid), actor, body.spell, body.target_spawn, body.target_self,
                                     wait=body.wait, target_guid=body.target_guid))

    @app.post("/api/client/sessions/{sid}/equip")
    async def equip(sid: int, body: EquipBody, actor: str = Depends(require_admin)):
        return await run(hc.equip(own(sid), actor, body.bag, body.slot, body.to, body.item))

    @app.get("/api/client/sessions/{sid}/bags")
    async def bags(sid: int, _: str = Depends(require_admin)):
        return await run(hc.bags(own(sid)))

    @app.get("/api/client/sessions")
    async def sessions(_: str = Depends(require_admin)):
        return {"t": now_ms(), "sessions": hc.list()}

    @app.post("/api/{realm}/client/sessions")
    async def open_session(realm: str, body: OpenBody | None = None, actor: str = Depends(require_admin)):
        body = body or OpenBody()
        return await run(hc.open(realm, actor, body.account, body.kick))

    @app.post("/api/client/sessions/{sid}/ah/search")
    async def ah_search(sid: int, body: SearchBody, _: str = Depends(require_admin)):
        f = {k: v for k, v in body.model_dump().items() if k not in ("search", "page") and v is not None}
        return await run(hc.ah_search(own(sid), body.search, max(0, body.page), **f))

    @app.post("/api/client/sessions/{sid}/ah/bid")
    async def ah_bid(sid: int, body: BidBody, actor: str = Depends(require_admin)):
        return await run(hc.ah_bid(own(sid), actor, body.auction, body.price, body.confirm))

    @app.post("/api/client/sessions/{sid}/ah/sell")
    async def ah_sell(sid: int, body: SellBody, actor: str = Depends(require_admin)):
        return await run(hc.ah_sell(own(sid), actor, body.item_guid, body.count, body.bid, body.buyout, body.hours,
                                    body.confirm))

    @app.get("/api/client/sessions/{sid}/mail")
    async def mail_list(sid: int, mailbox: int | None = None, _: str = Depends(require_admin)):
        return await run(hc.mail_list(own(sid), mailbox))

    @app.post("/api/client/sessions/{sid}/mail/take")
    async def mail_take(sid: int, body: TakeBody, actor: str = Depends(require_admin)):
        return await run(hc.mail_take(own(sid), actor, body.mail, body.money, body.item_guid, body.mailbox))

    @app.get("/api/client/sessions/{sid}/characters")
    async def characters(sid: int, _: str = Depends(require_admin)):
        return {"id": sid, "characters": await run(hc.characters(own(sid)))}

    @app.post("/api/client/sessions/{sid}/characters")
    async def create(sid: int, body: CreateBody, actor: str = Depends(require_admin)):
        return await run(hc.create(own(sid), actor, body.name, body.race, body.class_id, body.gender))

    @app.post("/api/client/sessions/{sid}/enter")
    async def enter(sid: int, body: EnterBody, actor: str = Depends(require_admin)):
        return await run(hc.enter(own(sid), actor, body.name))

    @app.post("/api/client/sessions/{sid}/chat")
    async def chat(sid: int, body: ChatBody, actor: str = Depends(require_admin)):
        return await run(hc.chat(own(sid), actor, body.channel, body.text, body.to))

    @app.post("/api/client/sessions/{sid}/logout")
    async def logout(sid: int, actor: str = Depends(require_admin)):
        return await run(hc.logout(own(sid), actor))

    @app.delete("/api/client/sessions/{sid}")
    async def close(sid: int, _: str = Depends(require_admin)):
        return await run(hc.close(sid))

    @app.get("/api/client/sessions/{sid}/events")
    async def events(sid: int, since: int = 0, kind: str | None = None, limit: int = 200,
                     _: str = Depends(require_admin)):
        return sync(hc.events, sid, since, kind, min(max(limit, 1), 500))

    @app.get("/api/client/sessions/{sid}/spells")
    async def spells(sid: int, _: str = Depends(require_admin)):
        return sync(hc.spells, sid, ctx.lookups.spell)

    @app.get("/api/client/sessions/{sid}/auras")
    async def auras(sid: int, spawn: int | None = None, _: str = Depends(require_admin)):
        return sync(hc.auras, sid, spawn, ctx.lookups.spell)

    @app.get("/api/client/sessions/{sid}/packets")
    async def packets(sid: int, _: str = Depends(require_admin)):
        return sync(hc.packets, sid)
