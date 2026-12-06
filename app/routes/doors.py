from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool

from .. import door_service, google_accounts, locks, sync_service
from ..calendars.base import CalendarError
from ..db import SessionLocal
from ..models import Door, DoorCalendar, GoogleAccount
from ..planner import DOW_FIELDS
from ..schedule_format import format_windows, parse_grid, parse_windows
from ..settings_store import get_settings
from ..templating import render
from ..unifi_client import UnifiClient, UnifiError

router = APIRouter(prefix="/doors")


def _redirect(path: str, **params) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v)
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


def _load(db, door_id: int) -> Door | None:
    return (
        db.query(Door)
        .options(selectinload(Door.calendar_links).selectinload(DoorCalendar.calendar))
        .filter(Door.id == door_id)
        .first()
    )


@router.get("")
def list_doors(request: Request):
    db = SessionLocal()
    try:
        doors = (
            db.query(Door)
            .options(selectinload(Door.calendar_links).selectinload(DoorCalendar.calendar))
            .order_by(Door.managed.desc(), Door.unifi_name)
            .all()
        )
        return render(request, "doors.html", {
            "doors": doors,
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
        })
    finally:
        db.close()


@router.post("/discover")
def discover():
    db = SessionLocal()
    try:
        with UnifiClient.from_settings(get_settings()) as unifi:
            result = door_service.discover(db, unifi)
    except UnifiError as exc:
        return _redirect("/doors", error=f"Discovery failed: {exc}")
    finally:
        db.close()
    parts = [f"UniFi reports {result.total} door(s)."]
    if result.added:
        parts.append(f"New: {', '.join(result.added)}.")
    if result.renamed:
        parts.append(f"Renamed in UniFi: {', '.join(result.renamed)}.")
    if result.missing:
        parts.append(f"No longer in UniFi: {', '.join(result.missing)}.")
    return _redirect("/doors", msg=" ".join(parts))


@router.get("/{door_id}")
async def door_detail(door_id: int, request: Request):
    db = SessionLocal()
    try:
        door = _load(db, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        baseline = door.baseline or {}
        picker = await run_in_threadpool(_resource_picker, db, door)
        return render(request, "door_detail.html", {
            "door": door,
            "dow_fields": DOW_FIELDS,
            "baseline_text": {d: format_windows(baseline.get(d, [])) for d in DOW_FIELDS},
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
            **picker,
        })
    finally:
        db.close()


def _resource_picker(db, door) -> dict:
    """Workspace resources and this door's current Google mappings for the picker."""
    accounts = db.query(GoogleAccount).order_by(GoogleAccount.name).all()
    google_links = [link for link in door.calendar_links if link.calendar and link.calendar.type == "google_sa"]
    ics_links = [link for link in door.calendar_links if not link.calendar or link.calendar.type != "google_sa"]
    account = None
    if google_links:
        aid = (google_links[0].calendar.config or {}).get("account_id")
        account = db.get(GoogleAccount, aid) if aid else None
    if account is None and len(accounts) == 1:
        account = accounts[0]
    resources, resource_error = [], None
    if account is not None:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(get_settings().timezone or "UTC")
            resources = google_accounts.provider_for(account, tz).list_resources()
        except CalendarError as exc:
            resource_error = str(exc)
    suggested_email = _suggest_resource(door, resources) if resources and not google_links else None
    current_ids = {(link.calendar.config or {}).get("calendar_id") for link in google_links}
    return {
        "accounts": accounts,
        "google_account": account,
        "resources": resources,
        "resource_error": resource_error,
        "google_links": google_links,
        "ics_links": ics_links,
        "suggested_email": suggested_email,
        "current_resource_ids": current_ids,
    }


def _suggest_resource(door, resources) -> str | None:
    class _Door:
        def __init__(self, r):
            self.id = r["email"]
            self.display_name = r.get("name") or r["email"]
            self.unifi_name = self.display_name
    return google_accounts.suggest_door(door.display_name, [_Door(r) for r in resources]) or (
        google_accounts.suggest_door(door.unifi_name, [_Door(r) for r in resources])
    )


@router.post("/{door_id}/calendar-resource")
async def set_calendar_resource(door_id: int, request: Request):
    form = await request.form()
    return await run_in_threadpool(_set_calendar_resource, door_id, form)


def _set_calendar_resource(door_id: int, form):
    calendar_id = (form.get("calendar_id") or form.get("resource_pick") or "").strip()
    name = (form.get("resource_name") or "").strip()
    if not name:
        name = (form.get("resource_pick_name") or "").strip()
    with locks.door_lock(door_id), SessionLocal() as db:
        door = _load(db, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        account = None
        raw_id = (form.get("account_id") or "").strip()
        if raw_id.isdigit():
            account = db.get(GoogleAccount, int(raw_id))
        if account is None:
            account = db.query(GoogleAccount).order_by(GoogleAccount.id).first()
        if account is None:
            return _redirect(f"/doors/{door_id}", error="Upload a Google service account key first (Calendars > Google).")
        # If they picked from the dropdown, prefer the resource's display name.
        if form.get("resource_pick") and not (form.get("calendar_id") or "").strip():
            calendar_id = form.get("resource_pick")
        try:
            source, created = google_accounts.set_door_resource(db, door, account, calendar_id, name)
            db.commit()
        except ValueError as exc:
            db.rollback()
            return _redirect(f"/doors/{door_id}", error=str(exc))
        managed = door.managed
        label = source.name
    if managed:
        sync_service.run_in_background("calendar-change", [door_id])
    verb = "added" if created else "set"
    return _redirect(f"/doors/{door_id}", msg=f"Calendar resource {verb}: {label}.")


@router.post("/{door_id}/calendar-resource/remove")
def remove_calendar_resource(door_id: int, source_id: int = Form(...)):
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        removed = google_accounts.unlink_door_calendar(db, door_id, source_id)
        db.commit()
        managed = door.managed
    if removed and managed:
        sync_service.run_in_background("calendar-change", [door_id])
    return _redirect(f"/doors/{door_id}", msg="Calendar resource removed." if removed else "That calendar was not mapped to this door.")


@router.post("/{door_id}/settings")
def door_settings(door_id: int, alias: str = Form(""), lead_minutes: int = Form(0), lag_minutes: int = Form(0)):
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        if not (0 <= lead_minutes <= 240 and 0 <= lag_minutes <= 240):
            return _redirect(f"/doors/{door_id}", error="Lead and lag must be between 0 and 240 minutes.")
        alias = alias.strip()
        door.alias = alias if alias and alias != door.unifi_name else None
        door.lead_minutes, door.lag_minutes = lead_minutes, lag_minutes
        db.commit()
        managed = door.managed
    if managed:
        sync_service.run_in_background("door-settings", [door_id])
    return _redirect(f"/doors/{door_id}", msg="Saved.")


@router.post("/{door_id}/baseline")
async def door_baseline(door_id: int, request: Request):
    form = await request.form()
    # The per-door lock can be held by a slow controller call; don't block the event loop on it.
    return await run_in_threadpool(_save_baseline, door_id, form)


def _save_baseline(door_id: int, form):
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        try:
            door.baseline = {d: parse_windows(form.get(d) or "") for d in DOW_FIELDS}
        except ValueError as exc:
            return _redirect(f"/doors/{door_id}", error=str(exc))
        db.commit()
        managed = door.managed
    if managed:
        sync_service.run_in_background("baseline", [door_id])
    return _redirect(f"/doors/{door_id}", msg="Baseline hours saved.")


@router.get("/{door_id}/import-baseline")
def import_baseline_form(door_id: int, request: Request):
    db = SessionLocal()
    try:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        schedules, error = [], None
        try:
            with UnifiClient.from_settings(get_settings()) as unifi:
                schedules = unifi.list_schedules()
        except UnifiError as exc:
            error = str(exc)
        return render(request, "door_import.html", {"door": door, "schedules": schedules, "error": error})
    finally:
        db.close()


@router.post("/{door_id}/import-baseline")
def import_baseline(door_id: int, schedule_id: str = Form("")):
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        try:
            with UnifiClient.from_settings(get_settings()) as unifi:
                detail = unifi.get_schedule(schedule_id)
            door.baseline = parse_grid(detail.get("weekly"))
        except (UnifiError, ValueError) as exc:
            return _redirect(f"/doors/{door_id}", error=f"Import failed: {exc}")
        db.commit()
        managed = door.managed
    if managed:
        sync_service.run_in_background("baseline", [door_id])
    return _redirect(f"/doors/{door_id}", msg=f"Imported baseline hours from '{detail.get('name', schedule_id)}'.")


@router.get("/{door_id}/manage")
def manage_form(door_id: int, request: Request):
    db = SessionLocal()
    try:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        choices, error = [], request.query_params.get("error")
        try:
            with UnifiClient.from_settings(get_settings()) as unifi:
                choices = door_service.schedule_choices(db, unifi, door)
        except UnifiError as exc:
            error = f"Could not read schedules from UniFi Access: {exc}"
        return render(request, "door_manage.html", {
            "door": door, "choices": choices, "error": error, "selected": door.unlock_schedule_id or "",
            "new_name": door_service.default_new_name(door),
        })
    finally:
        db.close()


@router.post("/{door_id}/manage")
def manage(door_id: int, schedule_id: str = Form(""), copy_hours: str = Form("")):
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        try:
            with UnifiClient.from_settings(get_settings()) as unifi:
                notes = door_service.manage(db, unifi, door, schedule_id, copy_hours=bool(copy_hours))
        except UnifiError as exc:
            db.rollback()
            return _redirect(f"/doors/{door_id}/manage", error=f"Could not manage {door.display_name}: {exc}")
        name, sched = door.display_name, door.unlock_schedule_name
    sync_service.reconcile(trigger="manage", only_door_ids=[door_id])
    return _redirect(f"/doors/{door_id}", msg=" ".join([
        f"{name} is now managed with the unlock schedule '{sched}'.", *notes,
        f"Remember to make '{sched}' this door's Unlock Schedule in UniFi Access."]))


def _release_action(door_id: int, action, force: bool, done: str, back: str):
    """Shared by unmanage and delete: set the unlock schedule back to its
    original hours first; refuse (with the force option explained) if that
    fails."""
    with locks.door_lock(door_id), SessionLocal() as db:
        door = db.get(Door, door_id)
        if not door:
            return RedirectResponse("/doors", status_code=303)
        name = door.display_name
        try:
            if force or not door_service.needs_unifi_to_release(door):
                notes = action(db, None, door, force=force)
            else:
                with UnifiClient.from_settings(get_settings()) as unifi:
                    notes = action(db, unifi, door)
        except UnifiError as exc:
            db.rollback()
            return _redirect(back, error=(
                f"{name}: could not set the door's unlock schedule back to its original hours ({exc}). Try again "
                "when the controller is reachable, or use the 'force' option on the door's page (the schedule "
                "then keeps the hours this app last wrote)."))
    return _redirect("/doors", msg=" ".join([f"{name} {done}.", *notes]))


@router.post("/{door_id}/unmanage")
def unmanage(door_id: int, force: str = Form("")):
    return _release_action(door_id, door_service.unmanage, bool(force), "is no longer managed",
                           f"/doors/{door_id}")


@router.post("/{door_id}/sync")
def sync_door(door_id: int):
    sync_service.reconcile(trigger="manual", only_door_ids=[door_id])
    return _redirect(f"/doors/{door_id}", msg="Checked; see the result below.")


@router.post("/{door_id}/clear-attention")
def clear_attention(door_id: int):
    db = SessionLocal()
    try:
        door = db.get(Door, door_id)
        if door:
            door.attention = None
            db.commit()
    finally:
        db.close()
    return _redirect(f"/doors/{door_id}")


@router.post("/{door_id}/delete")
def delete_door(door_id: int, force: str = Form("")):
    return _release_action(door_id, door_service.delete, bool(force), "was removed from this app",
                           f"/doors/{door_id}")


@router.get("/{door_id}/preview")
def preview(door_id: int, request: Request):
    door, plan, errors = sync_service.preview(door_id)
    if door is None:
        return RedirectResponse("/doors", status_code=303)
    return render(request, "door_preview.html", {
        "door": door, "plan": plan, "errors": errors, "dow_fields": DOW_FIELDS,
    })
