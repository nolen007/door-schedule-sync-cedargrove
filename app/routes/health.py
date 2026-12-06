"""Liveness and health endpoints (no login).

/livez   the process is up and the database answers. Use it for the
         container HEALTHCHECK: restarting the container can't fix a
         controller outage, so it must not depend on UniFi.
/healthz for monitoring. HTTP 503 with status "stale" when any managed
         door's unlock schedule hasn't been confirmed on the controller for
         longer than max(STALE_MINUTES (default 10), 3 x sync interval).
         That matters: while this app can't reach the controller, UniFi
         keeps repeating the last weekly grid it was given. Status
         "degraded" (HTTP 200) when a door's last check failed, or a
         calendar has been unreadable for so long that its events were
         removed from the schedule.

Only counts and timestamps are returned, never door or calendar names.
"""

import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import selectinload

from .. import db, schedule_ops
from ..db import SessionLocal
from ..models import Door, DoorCalendar, utcnow
from ..settings_store import get_settings
from ..sync_service import _active_links, calendar_fresh

router = APIRouter()

DEFAULT_STALE_MINUTES = 10


def _db_ok() -> str | None:
    try:
        with db.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return None


def stale_after(settings=None) -> timedelta:
    try:
        minutes = int(os.getenv("STALE_MINUTES", str(DEFAULT_STALE_MINUTES)))
    except ValueError:
        minutes = DEFAULT_STALE_MINUTES
    interval = (getattr(settings, "sync_interval_minutes", None) or 5) if settings is not None else 5
    return timedelta(minutes=max(2, minutes, 3 * interval))


def _iso(value) -> str | None:
    return value.isoformat() + "Z" if value else None


@router.get("/livez")
def livez():
    error = _db_ok()
    if error:
        return JSONResponse({"status": "error", "detail": "database unavailable"}, status_code=503)
    return {"status": "ok"}


@router.get("/healthz")
def healthz():
    if _db_ok():
        return JSONResponse({"status": "error", "detail": "database unavailable"}, status_code=503)
    settings = get_settings()
    if not settings.setup_complete:
        return {"status": "ok", "setup_complete": False}
    limit = stale_after(settings)
    now = utcnow()
    aware_now = datetime.now(timezone.utc)
    session = SessionLocal()
    try:
        doors = (session.query(Door)
                 .options(selectinload(Door.calendar_links).selectinload(DoorCalendar.calendar))
                 .filter(Door.managed.is_(True)).all())
        stale, oldest = 0, None
        for door in doors:
            ref = door.last_state_check_at or door.managed_at or door.created_at
            checked = door.last_state_check_at
            if checked is not None and (oldest is None or checked < oldest):
                oldest = checked
            if now - ref > limit:
                stale += 1
        failing = sum(1 for d in doors if d.last_sync_ok is False)
        calendar_stale = sum(1 for d in doors
                             if any(not calendar_fresh(link.calendar, settings, aware_now) for link in _active_links(d)))
    finally:
        session.close()
    body = {
        "status": "stale" if stale else ("degraded" if failing or calendar_stale else "ok"),
        "managed_doors": len(doors),
        "stale_doors": stale,
        "failing_doors": failing,
        "calendar_stale_doors": calendar_stale,
        "lookahead_hours": schedule_ops.lookahead_hours(),
        "stale_after_minutes": int(limit.total_seconds() // 60),
        "oldest_schedule_confirmed_at": _iso(oldest),
        "badge_access_changed_by_app": False,
    }
    return JSONResponse(body, status_code=503 if stale else 200)
