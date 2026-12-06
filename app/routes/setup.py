"""First-run setup wizard.

1. Admin account (needs the one-time setup code printed to the log)
2. UniFi controller URL + token, test, trust certificate
3. Timezone + sync interval
4. Discover doors, choose which to manage
5. First calendar (optional)
"""

import hmac
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import text

from .. import bootstrap, crypto, door_service, locks, scheduler, sync_service
from ..calendars import build_provider
from ..calendars.ics import IcsProvider
from ..db import SessionLocal
from ..models import CalendarSource, Door, GoogleAccount, User
from ..planner import horizon
from ..security import check_new_password, client_ip, hash_password, login_session
from ..settings_store import get_settings, is_valid_timezone, timezone_choices, update_settings
from ..templating import render
from ..unifi_client import UnifiClient, UnifiError
from . import forms, google, unifi_connect

router = APIRouter(prefix="/setup")


def _user_count() -> int:
    db = SessionLocal()
    try:
        return db.query(User).count()
    finally:
        db.close()


def _guard(request: Request, need_unifi: bool = False):
    """Steps after the first need the admin to be logged in."""
    if _user_count() == 0:
        return RedirectResponse("/setup/admin", status_code=303)
    if request.state.user is None:
        return RedirectResponse("/login?next=/setup", status_code=303)
    if need_unifi and not get_settings().unifi_base_url:
        return RedirectResponse("/setup/unifi", status_code=303)
    return None


@router.get("")
def setup_home(request: Request):
    guard = _guard(request)
    if guard:
        return guard
    if not get_settings().unifi_base_url:
        return RedirectResponse("/setup/unifi", status_code=303)
    return RedirectResponse(request.session.get("setup_next", "/setup/time"), status_code=303)


# --- 1. admin -------------------------------------------------------------


@router.get("/admin")
def admin_form(request: Request):
    if _user_count() > 0:
        return RedirectResponse("/setup", status_code=303)
    return render(request, "setup_admin.html", {"step": 1, "error": None, "username": "admin"})


@router.post("/admin")
def admin_create(
    request: Request,
    setup_code: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    password_confirm: str = Form(""),
):
    if _user_count() > 0:
        return RedirectResponse("/setup", status_code=303)
    limiter = request.app.state.setup_limiter
    key = f"setup:{client_ip(request)}"

    def fail(msg: str, status: int = 400):
        return render(request, "setup_admin.html", {"step": 1, "error": msg, "username": username},
                      status_code=status)

    if limiter.retry_after(key):
        return fail("Too many wrong setup codes. Wait 15 minutes, or restart the app for a new code.", 429)
    expected = bootstrap.state.setup_code or ""
    if not setup_code.isascii() or not expected or not hmac.compare_digest(bootstrap.normalize_setup_code(setup_code).encode(), expected.encode()):
        limiter.fail(key)
        return fail("That setup code is not right. It is printed in the app's log (docker compose logs).", 403)
    username = username.strip().lower()
    if not username or len(username) > 64 or not all(c.isalnum() or c in "._-@" for c in username):
        return fail("Choose a username (letters, numbers, . _ - @).")
    problem = check_new_password(password, password_confirm)
    if problem:
        return fail(problem)

    password_hash = hash_password(password)
    db = SessionLocal()
    try:
        db.execute(text("BEGIN IMMEDIATE"))
        if db.query(User).count():
            return RedirectResponse("/setup", status_code=303)
        user = User(username=username, password_hash=password_hash, session_version=1)
        db.add(user)
        db.commit()
        bootstrap.state.setup_code = None
        db.refresh(user)
        db.expunge(user)
    finally:
        db.close()
    limiter.reset(key)
    login_session(request, user)
    return RedirectResponse("/setup/unifi", status_code=303)


# --- 2. UniFi -------------------------------------------------------------


@router.get("/unifi")
def unifi_form(request: Request):
    guard = _guard(request)
    if guard:
        return guard
    return unifi_connect.show_form(request, "/setup/unifi", wizard=True)


@router.post("/unifi/test")
def unifi_test(
    request: Request,
    url: str = Form(""),
    token: str = Form(""),
    tls_mode: str = Form("pin"),
    ca_pem: str = Form(""),
):
    guard = _guard(request)
    if guard:
        return guard
    return unifi_connect.test_connection(request, "/setup/unifi", True, "/setup/time", url, token, tls_mode, ca_pem)


@router.post("/unifi/confirm")
def unifi_confirm(request: Request, fingerprint: str = Form(""), trust_new: str = Form("")):
    guard = _guard(request)
    if guard:
        return guard
    return unifi_connect.confirm(request, "/setup/unifi", True, "/setup/time", fingerprint, bool(trust_new))


# --- 3. time --------------------------------------------------------------


@router.get("/time")
def time_form(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    s = get_settings()
    return render(request, "setup_time.html", {"step": 3, "zones": timezone_choices(), "tz": s.timezone,
                                               "interval": s.sync_interval_minutes, "error": None})


@router.post("/time")
def time_save(request: Request, timezone: str = Form(""), sync_interval_minutes: int = Form(5)):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    if not is_valid_timezone(timezone) or not 1 <= sync_interval_minutes <= 1440:
        return render(request, "setup_time.html", {
            "step": 3, "zones": timezone_choices(), "tz": timezone, "interval": sync_interval_minutes,
            "error": "Pick a timezone from the list and an interval between 1 and 1440 minutes.",
        }, status_code=400)
    update_settings(timezone=timezone, sync_interval_minutes=sync_interval_minutes)
    request.session["setup_next"] = "/setup/doors"
    return RedirectResponse("/setup/doors", status_code=303)


# --- 4. doors -------------------------------------------------------------


def _discover() -> tuple[object | None, str | None]:
    db = SessionLocal()
    try:
        with UnifiClient.from_settings(get_settings()) as unifi:
            return door_service.discover(db, unifi), None
    except UnifiError as exc:
        return None, str(exc)
    finally:
        db.close()


@router.get("/doors")
def doors_form(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    db = SessionLocal()
    try:
        has_doors = db.query(Door).count() > 0
    finally:
        db.close()
    result, error = (None, None) if has_doors else _discover()
    return _render_doors(request, result, error)


def _render_doors(request: Request, result=None, error=None, status_code=200):
    db = SessionLocal()
    try:
        doors = db.query(Door).order_by(Door.unifi_name).all()
        choices = []
        if doors:
            try:
                with UnifiClient.from_settings(get_settings()) as unifi:
                    choices = door_service.schedule_choices(db, unifi)
            except UnifiError as exc:
                error = (error + " " if error else "") + f"Could not read schedules from UniFi Access: {exc}"
        names = {c.id: c.name for c in choices}
        rows = []
        for d in doors:
            # Hide "another door's" reasons for this door's own schedule.
            own = [c if c.id != d.unlock_schedule_id else door_service.ScheduleChoice(c.id, c.name) for c in choices]
            own = [c if not (c.owner == d.display_name) else door_service.ScheduleChoice(c.id, c.name) for c in own]
            rows.append({"door": d, "choices": own, "new_name": door_service.default_new_name(d),
                         "selected": d.unlock_schedule_id if d.managed else "",
                         "current": names.get(d.unlock_schedule_id)})
        return render(request, "setup_doors.html", {"step": 4, "doors": doors, "rows": rows, "result": result,
                                                    "error": error}, status_code=status_code)
    finally:
        db.close()


@router.post("/doors/discover")
def doors_discover(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    result, error = _discover()
    return _render_doors(request, result, error)


@router.post("/doors")
async def doors_save(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    form = await request.form()
    errors: list[str] = []
    db = SessionLocal()
    try:
        doors = db.query(Door).all()
        unifi = None
        for door in doors:
            alias = (form.get(f"alias_{door.id}") or "").strip()
            door.alias = alias if alias and alias != door.unifi_name else None
            db.commit()
            wanted = (form.get(f"schedule_{door.id}") or "").strip()
            current = door.unlock_schedule_id if door.managed else ""
            if wanted == current:
                continue
            try:
                if unifi is None:
                    unifi = UnifiClient.from_settings(get_settings())
                with locks.door_lock(door.id):
                    if door.managed:
                        door_service.unmanage(db, unifi, door)
                    if wanted:
                        door_service.manage(db, unifi, door, wanted, copy_hours=bool(form.get("copy_hours")))
            except UnifiError as exc:
                db.rollback()
                errors.append(f"{door.display_name}: {exc}")
        if unifi is not None:
            unifi.close()
    finally:
        db.close()
    if errors:
        return _render_doors(request, None, "Some doors could not be set up: " + " | ".join(errors), 400)
    request.session["setup_next"] = "/setup/calendar"
    return RedirectResponse("/setup/calendar", status_code=303)


# --- 5. first calendar ----------------------------------------------------


@router.get("/calendar")
def calendar_form(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    return _render_calendar(request)


def _render_calendar(request: Request, error=None, values=None, status_code=200):
    db = SessionLocal()
    try:
        doors = db.query(Door).filter(Door.managed.is_(True)).order_by(Door.unifi_name).all()
        sources = db.query(CalendarSource).all()
        return render(request, "setup_calendar.html", {
            "step": 5, "doors": doors, "error": error, "values": values or {}, "sources": sources,
            "provider": IcsProvider, "google_accounts": db.query(GoogleAccount).order_by(GoogleAccount.name).all(),
        }, status_code=status_code)
    finally:
        db.close()


@router.post("/calendar")
async def calendar_save(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    form = await request.form()
    name = (form.get("name") or "").strip() or "Calendar"
    try:
        config, secrets = forms.calendar_values_from_form("ics", form)
    except ValueError as exc:
        return _render_calendar(request, str(exc), dict(form), 400)
    db = SessionLocal()
    try:
        source = CalendarSource(name=name, type="ics", config=config, secret_enc=crypto.encrypt_json(secrets),
                                enabled=True)
        db.add(source)
        db.flush()
        forms.save_mappings(db, source, form)
        db.commit()
    finally:
        db.close()
    request.session["setup_next"] = "/setup/finish"
    return RedirectResponse("/setup/finish", status_code=303)


google.add_routes(router, wizard=True, guard=lambda request: _guard(request, need_unifi=True))


@router.get("/finish")
def finish_page(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    tz = ZoneInfo(get_settings().timezone)
    db = SessionLocal()
    try:
        managed = db.query(Door).filter(Door.managed.is_(True)).order_by(Door.unifi_name).all()
        checks = []
        for src in db.query(CalendarSource).all():
            try:
                start, end = horizon(datetime.now(tz), tz)
                events = build_provider(src, tz).list_events(start, end)
                checks.append({"name": src.name, "ok": True, "events": events[:10], "count": len(events)})
            except Exception as exc:  # noqa: BLE001 - CalendarError or anything unexpected
                checks.append({"name": src.name, "ok": False, "error": str(exc)})
        return render(request, "setup_finish.html", {"step": 5, "managed": managed, "checks": checks})
    finally:
        db.close()


@router.post("/finish")
def finish(request: Request):
    guard = _guard(request, need_unifi=True)
    if guard:
        return guard
    update_settings(setup_complete=True)
    bootstrap.state.setup_code = None
    request.session.pop("setup_next", None)
    scheduler.apply_interval_changes()
    sync_service.run_in_background("setup")
    return RedirectResponse("/?welcome=1", status_code=303)
