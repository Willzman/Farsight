"""Phase 7c endpoints for players: remote features on their own account (Auction House, auction mail,
guild chat, calendar RSVP) and auction notifications.

Rules (enforced in headless.py and here):
- A player reaches only their own account's session; admins reach any session.
- Players: the Stable realm only (the listed DEV test accounts may also use DEV, for testing).
- The game password is sent once per remote login, used for that login and dropped. Never stored or logged.
- Logging in kicks the account if it is in game: refused unless kick=true (the page asks first).
- Spending gold takes a confirm token; actions are rate limited and audited.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import Depends, HTTPException
from pydantic import BaseModel

from .auth import Who
from .headless import ClientError, ah_notifications
from .store import now_ms


class LoginBody(BaseModel):
    password: str
    character: str
    kick: bool = False


class SearchBody(BaseModel):
    search: str = ""
    page: int = 0
    item_class: int | None = None
    quality: int | None = None
    usable: bool = False


class BidBody(BaseModel):
    auction: int
    price: int | None = None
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


class GuildBody(BaseModel):
    text: str
    officer: bool = False


class RsvpBody(BaseModel):
    invite: int
    status: str


def register(app, ctx, require_user) -> None:
    hc = ctx.headless

    async def run(coro):
        try:
            return await coro
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ClientError as e:
            raise HTTPException(409, str(e)) from e

    def mine(sid: int, who: Who) -> int:
        """Everyone, admins included, reaches only the session of their own account here."""
        try:
            hc.owned(sid, who.account)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        return sid

    def actor(who: Who) -> str:
        return f"player:{who.account}"

    async def player_realm(who: Who, realm: str) -> str:
        """Players: Stable (who.realms), plus DEV for the listed DEV test accounts. Anything else is 404,
        the same as a realm that does not exist."""
        if realm in ctx.cfg.realms and (realm in who.realms(ctx.cfg.realms) or (
                who.account and realm == ctx.cfg.devtools_realm and await asyncio.to_thread(_is_test, who.account))):
            return realm
        raise HTTPException(404, f"unknown realm {realm!r}")

    @app.get("/api/{realm}/remote")
    async def status(realm: str, who: Who = Depends(require_user)):
        await player_realm(who, realm)
        sf = ctx.cfg.remote_secret_files.get(realm)
        return {"realm": realm, "t": now_ms(), "enabled": bool(sf and os.path.isfile(sf)),
                "session": hc.player_session(who.account) if who.account else None,
                "warning": "Logging in here logs your account out of the game if you are playing."}

    @app.post("/api/{realm}/remote/login")
    async def login(realm: str, body: LoginBody, who: Who = Depends(require_user)):
        if not who.account:
            raise HTTPException(409, "sign in with your game account (the admin token has none)")
        await player_realm(who, realm)
        pw = body.password
        body.password = ""
        try:
            return await run(hc.open_player(realm, who.account, pw, body.character, body.kick))
        finally:
            pw = ""  # noqa: F841

    @app.get("/api/{realm}/me/notifications")
    async def notifications(realm: str, days: int = 14, who: Who = Depends(require_user)):
        await player_realm(who, realm)
        if not who.account:
            raise HTTPException(409, "sign in with your game account")
        rows = await asyncio.to_thread(ah_notifications, ctx.names, ctx.cfg, realm, who.account, min(max(days, 1), 30))
        live = []
        s = hc.player_session(who.account)
        if s:
            live = [e for e in hc.events(s["id"])["events"]
                    if e["kind"] in ("ah_won", "ah_outbid", "ah_sold", "new_mail", "disconnected")]
        return {"realm": realm, "t": now_ms(), "auction_mail": rows, "live": live}

    def _is_test(account_id: int) -> bool:
        rows = ctx.names.query(ctx.cfg.auth_db, "SELECT username FROM account WHERE id = %s", (account_id,))
        return bool(rows) and rows[0]["username"].upper() in ctx.cfg.remote_dev_accounts

    @app.get("/api/remote/{sid}")
    async def session(sid: int, since: int = 0, who: Who = Depends(require_user)):
        mine(sid, who)
        info = next((x for x in hc.list() if x["id"] == sid), None)
        return {**(info or {}), **hc.events(sid, since)}

    @app.post("/api/remote/{sid}/logout")
    async def logout(sid: int, who: Who = Depends(require_user)):
        return await run(hc.close(mine(sid, who)))

    @app.post("/api/remote/{sid}/ah/search")
    async def ah_search(sid: int, body: SearchBody, who: Who = Depends(require_user)):
        f = {k: v for k, v in body.model_dump().items() if k not in ("search", "page") and v is not None}
        return await run(hc.ah_search(mine(sid, who), body.search, max(0, body.page), **f))

    @app.post("/api/remote/{sid}/ah/bid")
    async def ah_bid(sid: int, body: BidBody, who: Who = Depends(require_user)):
        return await run(hc.ah_bid(mine(sid, who), actor(who), body.auction, body.price, body.confirm))

    @app.post("/api/remote/{sid}/ah/sell")
    async def ah_sell(sid: int, body: SellBody, who: Who = Depends(require_user)):
        return await run(hc.ah_sell(mine(sid, who), actor(who), body.item_guid, body.count, body.bid,
                                    body.buyout, body.hours, body.confirm))

    @app.get("/api/remote/{sid}/bags")
    async def bags(sid: int, who: Who = Depends(require_user)):
        return await run(hc.bags(mine(sid, who)))

    @app.get("/api/remote/{sid}/mail")
    async def mail(sid: int, who: Who = Depends(require_user)):
        return await run(hc.mail_list(mine(sid, who)))

    @app.post("/api/remote/{sid}/mail/take")
    async def take(sid: int, body: TakeBody, who: Who = Depends(require_user)):
        return await run(hc.mail_take(mine(sid, who), actor(who), body.mail, body.money, body.item_guid))

    @app.post("/api/remote/{sid}/guild")
    async def guild(sid: int, body: GuildBody, who: Who = Depends(require_user)):
        return await run(hc.guild_chat(mine(sid, who), actor(who), body.text, body.officer))

    @app.get("/api/remote/{sid}/calendar")
    async def cal(sid: int, who: Who = Depends(require_user)):
        return await run(hc.calendar_list(mine(sid, who)))

    @app.post("/api/remote/{sid}/calendar/rsvp")
    async def rsvp(sid: int, body: RsvpBody, who: Who = Depends(require_user)):
        return await run(hc.calendar_rsvp(mine(sid, who), actor(who), body.invite, body.status))
