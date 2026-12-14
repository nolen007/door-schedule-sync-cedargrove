"""Internal JSON API (/internal/v1) for other programs.

Mounted only when INTERNAL_API_KEY is set. Every request carries that key in
the X-Internal-Api-Key header; there is no session or CSRF token. There is
deliberately no lock or unlock request: the only changes it makes are adding
and cancelling ad-hoc windows, through the same pipeline as the Ad-hoc page.

Dates and times are local to the configured time zone; the database stores
UTC without an offset.
"""

import hmac
from datetime import datetime, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

from .. import config, sync_service
from ..db import SessionLocal
from ..models import AdHocWindow, Door, utcnow
from ..planner import DOW_FIELDS
from ..settings_store import get_settings
from .adhoc import ACTIVE_STATUSES, add_window, cancel_window, parse_window

KEY_HEADER = "x-internal-api-key"
MAX_TEXT = 200
MAX_ID = 2**63 - 1  # larger numbers overflow SQLite
WEEK = DOW_FIELDS[1:] + DOW_FIELDS[:1]  # monday..sunday


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def _key_matches(request: Request) -> bool:
    expected = config.internal_api_key()
    sent = request.headers.get(KEY_HEADER)
    if not expected or not sent:
        return False
    # Starlette decodes headers as latin-1; this gets the raw bytes back.
    return hmac.compare_digest(sent.encode("latin-1"), expected.encode())


class _InternalRoute(APIRoute):
    """Checks the key before anything in the request is parsed, and keeps
    errors in JSON (the app's HTTPException handler answers in plain text)."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request):
            if not _key_matches(request):
                return _error(401, "Missing or invalid X-Internal-Api-Key")
            try:
                return await handler(request)
            except RequestValidationError as exc:
                return _error(422, "; ".join(
                    ".".join(str(part) for part in e["loc"]) + ": " + e["msg"] for e in exc.errors()
                ))
            except HTTPException as exc:  # e.g. a body that can't be decoded
                return _error(exc.status_code, str(exc.detail))

        return guarded


router = APIRouter(prefix="/internal/v1", route_class=_InternalRoute)

RowId = Annotated[int, Path(ge=-MAX_ID, le=MAX_ID)]


class NewWindow(BaseModel):
    door_id: int = Field(ge=-MAX_ID, le=MAX_ID)
    date: str
    start_time: str
    end_time: str
    label: str | None = None
    created_by: str | None = None


def _timezone() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone or "UTC")


def _utc_iso(instant: datetime | None) -> str | None:
    return instant.isoformat() + "Z" if instant else None


def _clean(value: str | None) -> str | None:
    return (value or "").strip()[:MAX_TEXT] or None


def _window_json(window: AdHocWindow, tz: ZoneInfo) -> dict:
    start, end = (t.replace(tzinfo=timezone.utc).astimezone(tz) for t in (window.start_time, window.end_time))
    return {
        "id": window.id,
        "door_id": window.door_id,
        "date": start.date().isoformat(),
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "label": window.label,
        "status": window.status,
        "created_by": window.created_by,
        "created_at": _utc_iso(window.created_at),
    }


@router.get("/doors")
def list_doors():
    with SessionLocal() as db:
        doors = db.query(Door).filter(Door.managed.is_(True)).order_by(Door.id).all()
        # calendar_ids: the Google calendars (usually Workspace resources) whose
        # events drive each door, so a booking tool can tick a door by booking
        # its resource. Only enabled Google sources with no title filter: a
        # filtered link reacts to some events only, so booking its calendar
        # would not reliably unlock the door.
        return JSONResponse([
            {"id": d.id, "unifi_door_id": d.unifi_door_id, "name": d.display_name, "unifi_name": d.unifi_name,
             "calendar_ids": [
                 link.calendar.config["calendar_id"].strip() for link in d.calendar_links
                 if link.calendar.enabled and link.calendar.type == "google_sa" and not (link.filter_text or "").strip()
                 and isinstance((link.calendar.config or {}).get("calendar_id"), str)
             ]}
            for d in doors
        ])


@router.get("/doors/{door_id}/schedule")
def door_schedule(door_id: RowId):
    with SessionLocal() as db:
        door = db.get(Door, door_id)
        if door is None or not door.managed:
            return _error(404, "Door not found")
        baseline = door.baseline or {}
        return JSONResponse({
            "door_id": door.id,
            "unifi_door_id": door.unifi_door_id,
            "name": door.display_name,
            "baseline": {day: baseline.get(day) or [] for day in WEEK},
            "last_pushed_week": door.last_pushed_week,
            "last_sync_ok": door.last_sync_ok,
            "last_verified_push_at": _utc_iso(door.last_verified_push_at),
        })


@router.get("/adhoc")
def list_windows():
    tz = _timezone()
    with SessionLocal() as db:
        windows = (
            db.query(AdHocWindow)
            .filter(AdHocWindow.status.in_(ACTIVE_STATUSES), AdHocWindow.end_time >= utcnow())
            .order_by(AdHocWindow.start_time, AdHocWindow.id)
            .all()
        )
        return JSONResponse([_window_json(w, tz) for w in windows])


@router.post("/adhoc")
def create_window(body: NewWindow):
    tz = _timezone()
    with SessionLocal() as db:
        door = db.get(Door, body.door_id)
        if door is None:
            return _error(404, "Door not found")
        if not door.managed:
            return _error(409, "Door is not managed by this app")
        try:
            start, end = parse_window(body.date, body.start_time, body.end_time, tz)
        except ValueError as exc:
            return _error(422, str(exc))
        except OverflowError:  # at the very first or last date Python can express
            return _error(422, "That date is out of range.")
        window = add_window(db, door.id, start, end, _clean(body.label), _clean(body.created_by))
        # Taken before the door check, which may move the window on to "applied".
        created = _window_json(window, tz)
    sync_service.check_in_background("adhoc", [created["door_id"]])
    return JSONResponse(created, status_code=201)


@router.post("/adhoc/{window_id}/cancel")
def cancel(window_id: RowId):
    tz = _timezone()
    with SessionLocal() as db:
        window = db.get(AdHocWindow, window_id)
        if window is None:
            return _error(404, "Window not found")
        changed = cancel_window(db, window)
        result = _window_json(window, tz)
    if changed:
        sync_service.check_in_background("adhoc-cancel", [result["door_id"]])
    return JSONResponse(result)
