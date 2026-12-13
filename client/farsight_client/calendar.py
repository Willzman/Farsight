"""Calendar RSVP over the game protocol (CalendarHandler.cpp HandleCalendarEventRsvp). The server does not
check that the invite belongs to the sender; callers must (Farsight's backend checks it in the DB)."""
from __future__ import annotations

from .world import WorldError, WorldSession

STATUS = {"invited": 0, "accepted": 1, "declined": 2, "confirmed": 3, "out": 4, "standby": 5,
          "signed_up": 6, "not_signed_up": 7, "tentative": 8}
STATUS_NAMES = {v: k for k, v in STATUS.items()}
ERRORS = {5: "permissions", 6: "event invalid", 7: "not invited", 21: "event locked", 29: "no invite"}


async def rsvp(s: WorldSession, event_id: int, invite_id: int, status: str) -> dict:
    if s.state != "in_world":
        raise WorldError("not in the world")
    if status not in ("accepted", "declined", "tentative", "signed_up", "not_signed_up"):
        raise WorldError("status: accepted, declined, tentative, signed_up or not_signed_up")
    from .bits import Writer
    s.send("CMSG_CALENDAR_EVENT_RSVP", Writer().u64(event_id).u64(invite_id).u8(STATUS[status]).bytes())
    await s._w.drain()
    name, data = await s._expect("SMSG_CALENDAR_CLEAR_PENDING_ACTION", "SMSG_CALENDAR_COMMAND_RESULT", timeout=15)
    if name == "SMSG_CALENDAR_CLEAR_PENDING_ACTION":
        return {"ok": True, "event": event_id, "invite": invite_id, "status": status}
    err = data[2] if len(data) > 2 else -1
    return {"ok": False, "event": event_id, "invite": invite_id, "error": ERRORS.get(err, err)}
