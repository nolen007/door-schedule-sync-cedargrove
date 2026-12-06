"""Google service accounts: upload a key once, test it, pick Workspace door
resources and map them to doors. The same handlers serve the setup wizard
(/setup/google, step 5) and the normal app (/google)."""

import re
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import google_accounts, sync_service
from ..calendars.base import CalendarError
from ..calendars.google_sa import DIRECTORY_SCOPES, SCOPES
from ..db import SessionLocal
from ..models import CalendarSource, Door, DoorCalendar, GoogleAccount
from ..settings_store import get_settings
from ..templating import render

router = APIRouter()
# The most resources the bulk picker lists. Each row posts 4 fields and the form
# parser refuses a form with more than 1000, so every listed row can be submitted.
MAX_ROWS = 240
ROW_RE = re.compile(r"pick_(\d{1,6})")
TEST_DAYS = 7


def _calendars_using(db, account_id: int) -> list[CalendarSource]:
    return [s for s in db.query(CalendarSource).filter(CalendarSource.type == "google_sa").all()
            if (s.config or {}).get("account_id") == account_id]


def _doors(db, wizard: bool):
    query = db.query(Door)
    if wizard:
        query = query.filter(Door.managed.is_(True))
    return query.order_by(Door.managed.desc(), Door.unifi_name).all()


def _ctx(request: Request, wizard: bool, **extra) -> dict:
    base = "/setup/google" if wizard else "/google"
    ctx = {"wizard": wizard, "base": base, "step": 5, "scopes": SCOPES, "directory_scopes": DIRECTORY_SCOPES,
           "msg": request.query_params.get("msg"), "error": None}
    ctx.update(extra)
    return ctx


def _read_key(form) -> bytes:
    """The uploaded file, or pasted JSON as a fallback."""
    upload = form.get("key_file")
    if upload is not None and hasattr(upload, "read") and getattr(upload, "filename", ""):
        data = upload.file.read(google_accounts.MAX_KEY_BYTES + 1)
        if data:
            return data
    return (form.get("key_text") or "").strip().encode()


def add_routes(router: APIRouter, wizard: bool, guard=None) -> None:
    base = "/setup/google" if wizard else "/google"

    def blocked(request):
        return guard(request) if guard else None

    def back(request, account_id=None):
        return {"back_href": f"{base}/{account_id}" if account_id else
                ("/setup/calendar" if wizard else "/calendars"),
                "back_label": "this Google account" if account_id else ("calendar choices" if wizard else "calendars")}

    @router.get("/google")
    def index(request: Request):
        if (r := blocked(request)):
            return r
        return _render_index(request)

    def _render_index(request, error=None, values=None, status_code=200):
        with SessionLocal() as db:
            accounts = db.query(GoogleAccount).order_by(GoogleAccount.name).all()
            used = {a.id: len(_calendars_using(db, a.id)) for a in accounts}
            return render(request, "google_accounts.html", _ctx(
                request, wizard, accounts=accounts, used=used, error=error, values=values or {}, **back(request)),
                status_code=status_code)

    @router.post("/google/new")
    async def create(request: Request):
        if (r := blocked(request)):
            return r
        form = await request.form()
        values = {"name": form.get("name", ""), "impersonate_user": form.get("impersonate_user", "")}
        with SessionLocal() as db:
            try:
                raw = _read_key(form)
                info = google_accounts.parse_key(raw)
                if any(a.client_email == info["client_email"] for a in db.query(GoogleAccount).all()):
                    raise ValueError(f"{info['client_email']} is already uploaded. Open it below to change its "
                                     "settings or replace its key.")
                account = google_accounts.create_account(db, values["name"], raw, values["impersonate_user"])
                db.commit()
                account_id = account.id
            except ValueError as exc:
                db.rollback()
                return _render_index(request, str(exc), values, 400)
        return RedirectResponse(f"{base}/{account_id}?msg=Key saved. Now authorize it in Google (steps below), then test it.",
                                status_code=303)

    def _load(db, account_id):
        return db.get(GoogleAccount, account_id)

    def _render_account(request, db, account, test=None, error=None, status_code=200):
        return render(request, "google_account.html", _ctx(
            request, wizard, account=account, calendars=_calendars_using(db, account.id), test=test, error=error,
            **back(request)), status_code=status_code)

    @router.get("/google/{account_id}")
    def detail(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            return _render_account(request, db, account)

    @router.post("/google/{account_id}/settings")
    async def save_settings(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        form = await request.form()
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            try:
                account.name = (form.get("name") or "").strip() or account.name
                account.impersonate_user = google_accounts.clean_user(form.get("impersonate_user")) or None
                raw = _read_key(form)
                if raw:
                    google_accounts.replace_key(account, raw)
                db.commit()
            except ValueError as exc:
                db.rollback()
                return _render_account(request, db, account, error=str(exc), status_code=400)
            door_ids = sorted({link.door_id for s in _calendars_using(db, account.id) for link in s.door_links})
        if door_ids and not wizard:
            sync_service.run_in_background("calendar-change", door_ids)
        return RedirectResponse(f"{base}/{account_id}?msg=Saved.", status_code=303)

    @router.post("/google/{account_id}/test")
    async def test(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        form = await request.form()
        calendar_id = (form.get("calendar_id") or "").strip()
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            result = await run_in_threadpool(_run_test, account, calendar_id)
            return _render_account(request, db, account, test=result)

    @router.post("/google/{account_id}/delete")
    def delete(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            using = _calendars_using(db, account.id)
            if using:
                return _render_account(
                    request, db, account, status_code=400,
                    error=f"{len(using)} calendar(s) use this key ({', '.join(s.name for s in using[:5])}). "
                          "Delete or change those calendars first.")
            db.delete(account)
            db.commit()
        return RedirectResponse(f"{base}?msg=Key deleted.", status_code=303)

    # --- Workspace resources -> calendars + door mapping -------------------

    @router.get("/google/{account_id}/resources")
    async def resources(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            return await _render_resources(request, db, account)

    async def _render_resources(request, db, account, error=None, status_code=200):
        tz = ZoneInfo(get_settings().timezone or "UTC")
        listing_error, found = None, []
        try:
            found = await run_in_threadpool(lambda: google_accounts.provider_for(account, tz).list_resources())
        except CalendarError as exc:
            listing_error = str(exc)
        doors = _doors(db, wizard)
        existing = {}
        # An enabled source wins over a disabled one for the same resource (and the oldest among those).
        for s in sorted(_calendars_using(db, account.id), key=lambda s: (s.enabled, -s.id)):
            existing[(s.config or {}).get("calendar_id")] = s
        rows = []
        for res in found[:MAX_ROWS]:
            added = existing.get(res["email"])
            rows.append({**res, "suggested": google_accounts.suggest_door(res["name"], doors),
                         "added": added.name if added else None,
                         "linked": sorted(link.door_id for link in added.door_links) if added else []})
        # Tick a suggestion only if submitting it as shown can't replace a door's
        # current resource or give one door two.
        mapped = {link.door_id for link in db.query(DoorCalendar).join(CalendarSource)
                  .filter(CalendarSource.type == "google_sa")}
        suggestions = Counter(r["suggested"] for r in rows if not r["added"])
        for r in rows:
            r["tick"] = bool(not r["added"] and r["suggested"] and r["suggested"] not in mapped
                             and suggestions[r["suggested"]] == 1)
        return render(request, "google_resources.html", _ctx(
            request, wizard, account=account, rows=rows, total=len(found), doors=doors, listing_error=listing_error,
            error=error,
            **back(request, account.id)), status_code=status_code)

    @router.post("/google/{account_id}/resources")
    async def add_resources(account_id: int, request: Request):
        if (r := blocked(request)):
            return r
        form = await request.form()
        entries: list[tuple[str, str, str]] = []  # (calendar id, name, door id)
        # Every ticked row that was submitted, however many there are.
        picked = sorted(int(m.group(1)) for key in form.keys() if (m := ROW_RE.fullmatch(key)) and form.get(key))
        for i in picked:
            entries.append(((form.get(f"cal_{i}") or "").strip(), (form.get(f"name_{i}") or "").strip(),
                            form.get(f"door_{i}") or ""))
        if (form.get("manual_cal") or "").strip():
            entries.append(((form.get("manual_cal") or "").strip(), (form.get("manual_name") or "").strip(),
                            form.get("manual_door") or ""))
        with SessionLocal() as db:
            account = _load(db, account_id)
            if not account:
                return RedirectResponse(base, status_code=303)
            if not entries:
                return await _render_resources(request, db, account, status_code=400,
                                               error="Tick at least one resource, or type a calendar ID.")
            try:
                chosen = _check_entries(db, entries)
            except ValueError as exc:
                return await _render_resources(request, db, account, status_code=400, error=str(exc))
            added, mapped, moved, door_ids = 0, 0, 0, set()
            for cal_id, name, door in chosen:
                if door is None:
                    added += google_accounts.get_or_create_source(db, account, cal_id, name)[1]
                    continue
                released = google_accounts.release_resource(db, cal_id, door.id)
                before = {link.calendar_id for link in db.query(DoorCalendar).filter(DoorCalendar.door_id == door.id)}
                source, created = google_accounts.set_door_resource(db, door, account, cal_id, name)
                added += created
                mapped += source.id not in before
                moved += len(released)
                door_ids |= released | {door.id}
            db.commit()
        if door_ids and not wizard:
            sync_service.run_in_background("calendar-change", sorted(door_ids))
        message = f"Added {added} calendar(s), mapped {mapped} door link(s)."
        if moved:
            message += f" Unlinked {moved} door(s) whose resource moved to another door."
        if wizard:
            return RedirectResponse("/setup/finish", status_code=303)
        return RedirectResponse(f"/calendars?msg={message}", status_code=303)


def _check_entries(db, entries) -> list[tuple[str, str, Door | None]]:
    """Validate a whole submission before anything changes: good calendar IDs,
    one door per resource and one resource per door."""
    door_by_id = {str(d.id): d for d in db.query(Door).all()}
    chosen, door_for_cal, cal_for_door = [], {}, {}
    for cal_id, name, door_raw in entries:
        cal_id = google_accounts.valid_calendar_id(cal_id)
        door = door_by_id.get(door_raw)
        if door is not None:
            if door_for_cal.setdefault(cal_id, door.id) != door.id:
                raise ValueError(f"{cal_id} is chosen for more than one door. A resource unlocks one door.")
            if cal_for_door.setdefault(door.id, cal_id) != cal_id:
                raise ValueError(f"{door.display_name} is chosen for more than one resource. A door has one resource.")
        chosen.append((cal_id, name, door))
    return chosen


def _run_test(account: GoogleAccount, calendar_id: str) -> dict:
    """Run the checks behind the Test button (blocking network calls)."""
    tz = ZoneInfo(get_settings().timezone or "UTC")
    checks: list[dict] = []
    try:
        provider = google_accounts.provider_for(account, tz)
    except CalendarError as exc:
        return {"checks": [{"label": "Key", "ok": False, "detail": str(exc)}], "calendars": [], "resources": []}
    calendars: list[dict] = []
    resources: list[dict] = []
    try:
        calendars = provider.list_calendars()
        checks.append({"label": "Google accepted the key (Calendar API)", "ok": True,
                       "detail": f"{len(calendars)} calendar(s) visible to this account"
                                 f"{' as ' + account.impersonate_user if account.impersonate_user else ''}."})
    except CalendarError as exc:
        checks.append({"label": "Google accepted the key (Calendar API)", "ok": False, "detail": str(exc)})
    try:
        resources = provider.list_resources()
        checks.append({"label": "Workspace resources list (Directory API)", "ok": True,
                       "detail": f"{len(resources)} resource calendar(s) found."})
    except CalendarError as exc:
        checks.append({"label": "Workspace resources list (Directory API)", "ok": False, "detail": str(exc)})
    if calendar_id:
        label = f"Read events from {calendar_id[:80]}"
        try:
            now = datetime.now(tz)
            events = google_accounts.provider_for(account, tz, calendar_id).list_events(now, now + timedelta(days=TEST_DAYS))
            checks.append({"label": label, "ok": True, "detail": f"{len(events)} event(s) in the next {TEST_DAYS} days."})
        except CalendarError as exc:
            checks.append({"label": label, "ok": False, "detail": str(exc)})
    return {"checks": checks, "calendars": calendars[:25], "resources": resources[:25]}


add_routes(router, wizard=False)
