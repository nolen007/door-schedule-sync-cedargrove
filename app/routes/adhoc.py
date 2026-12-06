from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import update
from sqlalchemy.orm import Session, selectinload

from .. import sync_service
from ..db import SessionLocal
from ..models import AdHocStatus, AdHocWindow, Door
from ..settings_store import get_settings
from ..templating import render

router = APIRouter(prefix="/adhoc")

MAX_HOURS = 7 * 24
ACTIVE_STATUSES = (AdHocStatus.pending.value, AdHocStatus.applied.value)


def parse_window(date: str, start_time: str, end_time: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """date YYYY-MM-DD, times HH:MM (24h). An end time before the
    start time means the next day (e.g. 22:00-01:00)."""
    try:
        start = datetime.strptime(f"{date} {start_time}", "%Y-%m-%d %H:%M")
        end = datetime.strptime(f"{date} {end_time}", "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError("Enter a date and start/end times.") from None
    if end == start:
        raise ValueError("Start and end times must differ.")
    if end < start:
        end += timedelta(days=1)
    if end - start > timedelta(hours=MAX_HOURS):
        raise ValueError("An ad-hoc window can be at most 7 days long.")
    def resolve(local):
        candidates = {local.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
        valid = {instant for instant in candidates if instant.astimezone(tz).replace(tzinfo=None) == local}
        if not valid:
            raise ValueError("A time falls in the spring-forward gap. Choose a time outside the gap.")
        if len(valid) > 1:
            raise ValueError("A time falls in the repeated fall-back hour. Choose an unambiguous time.")
        return valid.pop().replace(tzinfo=None)

    return resolve(start), resolve(end)


def add_window(db: Session, door_id: int, start: datetime, end: datetime, label: str | None,
               created_by: str | None) -> AdHocWindow:
    """Save a new window (times are UTC-naive). The caller then has the door checked."""
    window = AdHocWindow(door_id=door_id, start_time=start, end_time=end, label=label, created_by=created_by,
                         status=AdHocStatus.pending.value)
    db.add(window)
    db.commit()
    return window


def cancel_window(db: Session, window: AdHocWindow) -> bool:
    """Cancel a pending or applied window; False if it was already over.
    After True, the caller has the door checked."""
    # Checked in the UPDATE itself: the loaded status may be out of date.
    result = db.execute(
        update(AdHocWindow)
        .where(AdHocWindow.id == window.id, AdHocWindow.status.in_(ACTIVE_STATUSES))
        .values(status=AdHocStatus.cancelled.value)
    )
    db.commit()
    db.refresh(window)
    return result.rowcount == 1


@router.get("")
def list_adhoc(request: Request):
    tz = ZoneInfo(get_settings().timezone or "UTC")
    db = SessionLocal()
    try:
        doors = db.query(Door).filter(Door.managed.is_(True)).order_by(Door.unifi_name).all()
        windows = (
            db.query(AdHocWindow)
            .options(selectinload(AdHocWindow.door))
            .order_by(AdHocWindow.start_time.desc())
            .limit(100)
            .all()
        )
        return render(request, "adhoc.html", {"doors": doors, "windows": windows,
                                              "local_time": lambda instant: instant.replace(tzinfo=timezone.utc).astimezone(tz),
                                              "error": request.query_params.get("error")})
    finally:
        db.close()


@router.post("")
def create_adhoc(
    request: Request,
    door_id: int = Form(...),
    date: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    label: str = Form(""),
):
    try:
        start, end = parse_window(date, start_time, end_time, ZoneInfo(get_settings().timezone or "UTC"))
    except ValueError as exc:
        return RedirectResponse(f"/adhoc?error={quote(str(exc))}", status_code=303)
    db = SessionLocal()
    try:
        if db.get(Door, door_id) is None:
            return RedirectResponse("/adhoc", status_code=303)
        user = request.state.user
        add_window(db, door_id, start, end, label.strip() or None, user.username if user else None)
    finally:
        db.close()
    sync_service.check_in_background("adhoc", [door_id])
    return RedirectResponse("/adhoc", status_code=303)


@router.post("/{window_id}/cancel")
def cancel_adhoc(window_id: int):
    db = SessionLocal()
    try:
        window = db.get(AdHocWindow, window_id)
        if window is None or not cancel_window(db, window):
            return RedirectResponse("/adhoc", status_code=303)
        door_id = window.door_id
    finally:
        db.close()
    # Check the door right away: if this window was holding it unlocked, the
    # unlock is ended now (unless something else still wants it unlocked).
    sync_service.check_in_background("adhoc-cancel", [door_id])
    return RedirectResponse("/adhoc", status_code=303)
