from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import selectinload

from .. import crypto, google_accounts, sync_service
from ..calendars import REGISTRY, build_provider, provider_class
from ..db import SessionLocal
from ..models import CalendarSource, Door, GoogleAccount
from ..settings_store import get_settings
from ..templating import render
from . import forms

router = APIRouter(prefix="/calendars")

TEST_DAYS = 14


def _door_ids(source: CalendarSource | None) -> list[int]:
    return [link.door_id for link in source.door_links] if source else []


def _google_context(request: Request, db, source, values) -> dict:
    """Accounts, the chosen one and (when asked) its Workspace resources for the Google form."""
    accounts = db.query(GoogleAccount).order_by(GoogleAccount.name).all()
    known = {str(a.id): a.id for a in accounts}
    # What the admin just selected (query string) beats the saved or submitted key.
    chosen = (known.get(request.query_params.get("account") or "")
              or known.get(str((values or {}).get("account_id") or "")))
    if chosen is None and len(accounts) == 1:
        chosen = accounts[0].id
    resources, resource_error = [], None
    if chosen and request.query_params.get("load"):
        account = db.get(GoogleAccount, chosen)
        if account is not None:
            try:
                tz = ZoneInfo(get_settings().timezone or "UTC")
                resources = google_accounts.provider_for(account, tz).list_resources()
            except Exception as exc:  # noqa: BLE001
                resource_error = str(exc)
    return {"accounts": accounts, "chosen_account": chosen, "resources": resources, "resource_error": resource_error}


def _render_form(request: Request, db, source: CalendarSource | None, type_name: str, error=None,
                 test=None, values=None, status_code=200):
    cls = provider_class(type_name)
    doors = db.query(Door).order_by(Door.managed.desc(), Door.unifi_name).all()
    links = {link.door_id: link for link in source.door_links} if source else {}
    has_secret = set()
    if source and source.secret_enc:
        try:
            has_secret = {k for k, v in crypto.decrypt_json(source.secret_enc).items() if v}
        except crypto.SecretUnreadable:
            pass
    google = {}
    if type_name == "google_sa":
        google = _google_context(request, db, source, values if values is not None else (source.config if source else {}))
        google["shared_key"] = bool(source is None or (source.config or {}).get("account_id"))
    return render(request, "calendar_form.html", {
        **google,
        "source": source,
        "provider": cls,
        "type_name": type_name,
        "doors": doors,
        "links": links,
        "has_secret": has_secret,
        "values": values if values is not None else (source.config if source else {}),
        "error": error,
        "test": test,
        "msg": request.query_params.get("msg"),
    }, status_code=status_code)


@router.get("")
def list_sources(request: Request):
    db = SessionLocal()
    try:
        sources = (
            db.query(CalendarSource)
            .options(selectinload(CalendarSource.door_links))
            .order_by(CalendarSource.name)
            .all()
        )
        doors = {d.id: d for d in db.query(Door).all()}
        return render(request, "calendars.html", {
            "sources": sources, "doors": doors, "providers": REGISTRY, "msg": request.query_params.get("msg"),
        })
    finally:
        db.close()


@router.get("/new")
def new_source(request: Request, type: str = "ics"):
    if type not in REGISTRY:
        return RedirectResponse("/calendars", status_code=303)
    db = SessionLocal()
    try:
        return _render_form(request, db, None, type)
    finally:
        db.close()


@router.post("/new")
async def create_source(request: Request):
    form = await request.form()
    type_name = form.get("type") or "ics"
    if type_name not in REGISTRY:
        return RedirectResponse("/calendars", status_code=303)
    db = SessionLocal()
    try:
        name = (form.get("name") or "").strip()
        try:
            if not name:
                raise ValueError("Give the calendar a name.")
            config, secrets = forms.calendar_values_from_form(type_name, form)
        except ValueError as exc:
            values = {f.name: form.get(f"cfg_{f.name}", "") for f in provider_class(type_name).fields if not f.secret}
            values["name"] = name
            if form.get("account_id"):
                values["account_id"] = form.get("account_id")
                values["calendar_id"] = form.get("cfg_calendar_id", "")
            return _render_form(request, db, None, type_name, error=str(exc), values=values, status_code=400)
        source = None
        if type_name == "google_sa" and config.get("account_id"):
            source = google_accounts.existing_google_source(db, config["calendar_id"], config["account_id"])
        if source is not None:
            forms.add_mappings(db, source, form)
            message = f"That calendar was already added as {source.name}; the ticked doors are linked to it."
        else:
            source = CalendarSource(name=name, type=type_name, config=config, secret_enc=crypto.encrypt_json(secrets),
                                    enabled=bool(form.get("enabled")))
            db.add(source)
            db.flush()
            forms.save_mappings(db, source, form)
            message = "Saved."
        db.commit()
        db.refresh(source)
        source_id = source.id
        door_ids = _door_ids(source)
    finally:
        db.close()
    if door_ids:
        sync_service.run_in_background("calendar-change", door_ids)
    return RedirectResponse(f"/calendars/{source_id}?msg={quote(message)}", status_code=303)


@router.get("/{source_id}")
def edit_source(source_id: int, request: Request):
    db = SessionLocal()
    try:
        source = db.get(CalendarSource, source_id)
        if not source:
            return RedirectResponse("/calendars", status_code=303)
        return _render_form(request, db, source, source.type)
    finally:
        db.close()


@router.post("/{source_id}")
async def update_source(source_id: int, request: Request):
    form = await request.form()
    db = SessionLocal()
    try:
        source = db.get(CalendarSource, source_id)
        if not source:
            return RedirectResponse("/calendars", status_code=303)
        before = set(_door_ids(source))
        name = (form.get("name") or "").strip()
        try:
            if not name:
                raise ValueError("Give the calendar a name.")
            config, secrets = forms.calendar_values_from_form(source.type, form, existing=source)
        except ValueError as exc:
            values = None
            if source.type == "google_sa" and "account_id" in form:
                # Keep the key and calendar the admin submitted, not the saved ones.
                values = {"account_id": form.get("account_id"), "calendar_id": form.get("cfg_calendar_id", "")}
            return _render_form(request, db, source, source.type, error=str(exc), values=values, status_code=400)
        source.name = name
        source.config = config
        source.secret_enc = crypto.encrypt_json(secrets)
        source.enabled = bool(form.get("enabled"))
        forms.save_mappings(db, source, form)
        db.commit()
        db.refresh(source)
        affected = sorted(before | set(_door_ids(source)))
    finally:
        db.close()
    if affected:
        sync_service.run_in_background("calendar-change", affected)
    return RedirectResponse(f"/calendars/{source_id}?msg=Saved.", status_code=303)


@router.post("/{source_id}/test")
def test_source(source_id: int, request: Request):
    db = SessionLocal()
    try:
        source = db.get(CalendarSource, source_id)
        if not source:
            return RedirectResponse("/calendars", status_code=303)
        tz = ZoneInfo(get_settings().timezone)
        now = datetime.now(tz)
        try:
            events = build_provider(source, tz).list_events(now, now + timedelta(days=TEST_DAYS))
            test = {"ok": True, "events": events[:25], "count": len(events), "days": TEST_DAYS}
        except Exception as exc:  # noqa: BLE001
            test = {"ok": False, "error": str(exc)}
        return _render_form(request, db, source, source.type, test=test)
    finally:
        db.close()


@router.post("/{source_id}/delete")
def delete_source(source_id: int):
    db = SessionLocal()
    try:
        source = db.get(CalendarSource, source_id)
        if not source:
            return RedirectResponse("/calendars", status_code=303)
        affected = _door_ids(source)
        name = source.name
        db.delete(source)
        db.commit()
    finally:
        db.close()
    if affected:
        sync_service.run_in_background("calendar-change", affected)
    return RedirectResponse(f"/calendars?msg=Deleted {name}.", status_code=303)
