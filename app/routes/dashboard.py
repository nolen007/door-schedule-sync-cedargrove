from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import sync_service
from ..db import SessionLocal
from ..models import CalendarSource, Door, SyncLog
from ..planner import DOW_FIELDS, dow_of
from ..settings_store import get_settings
from ..templating import render
from ..unifi_client import UnifiClient, UnifiError

router = APIRouter()


def _day_label(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    return d.strftime("%A")


def next_window(week: dict | None, now: datetime, tz: ZoneInfo) -> dict | None:
    """Soonest unlock window (slot) in the weekly overview over the next 7 days."""
    if not week:
        return None
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        for slot in sorted(week.get(dow_of(day), []), key=lambda s: s["start_time"]):
            sh, sm, ss = (int(x) for x in slot["start_time"].split(":"))
            eh, em, es = (int(x) for x in slot["end_time"].split(":"))
            start = datetime.combine(day, time(sh, sm, ss), tzinfo=tz)
            end = datetime.combine(day, time(eh, em, es), tzinfo=tz)
            if end <= now:
                continue
            return {
                "active": start <= now,
                "day_label": _day_label(day, now.date()),
                "start_label": start.strftime("%H:%M"),
                "end_label": end.strftime("%H:%M") if slot["end_time"] != "23:59:59" else "midnight",
            }
    return None


@router.get("/")
def dashboard(request: Request):
    s = get_settings()
    tz = ZoneInfo(s.timezone)
    now = datetime.now(tz)
    today_dow = DOW_FIELDS[now.isoweekday() % 7]
    db = SessionLocal()
    try:
        doors = db.query(Door).filter(Door.managed.is_(True)).order_by(Door.unifi_name).all()
        logs = db.query(SyncLog).order_by(SyncLog.ran_at.desc()).limit(10).all()
        sources = db.query(CalendarSource).order_by(CalendarSource.name).all()
        unmanaged = db.query(Door).filter(Door.managed.is_(False)).count()

        # Live lock state is best-effort; the page must render without it.
        live: dict[str, dict] = {}
        live_error = None
        if doors:
            try:
                with UnifiClient.from_settings(s, timeout=5.0) as unifi:
                    live = {d.get("id"): d for d in unifi.list_doors()}
            except UnifiError as exc:
                live_error = str(exc)

        statuses = []
        by_slot: dict[tuple[str, str], list[str]] = {}
        for door in doors:
            week = door.last_pushed_week or {}
            for slot in week.get(today_dow, []):
                by_slot.setdefault((slot["start_time"], slot["end_time"]), []).append(door.display_name)
            statuses.append({
                "door": door,
                "lock_status": (live.get(door.unifi_door_id) or {}).get("door_lock_relay_status"),
                "next_window": next_window(week, now, tz),
            })
        today_windows = [
            {"start": a[:5], "end": "24:00" if b == "23:59:59" else b[:5], "doors": sorted(n)}
            for (a, b), n in sorted(by_slot.items())
        ]
        return render(request, "dashboard.html", {
            "statuses": statuses,
            "today_label": today_dow.capitalize(),
            "today_windows": today_windows,
            "logs": logs,
            "sources": sources,
            "live_error": live_error,
            "unmanaged": unmanaged,
            "welcome": request.query_params.get("welcome") == "1",
            "synced": request.query_params.get("synced") == "1",
        })
    finally:
        db.close()


@router.post("/sync-now")
def sync_now():
    sync_service.reconcile(trigger="manual")
    return RedirectResponse("/?synced=1", status_code=303)
