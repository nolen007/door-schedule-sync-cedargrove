"""Form helpers shared by the wizard and the Calendars page."""

from sqlalchemy.orm import Session

from .. import crypto
from ..calendars import provider_class
from ..models import CalendarSource, Door, DoorCalendar


def calendar_values_from_form(type_name: str, form, existing: CalendarSource | None = None) -> tuple[dict, dict]:
    """Return (config, secrets) for a provider from submitted form fields.
    Blank secret fields keep the stored value."""
    cls = provider_class(type_name)
    if type_name == "google_sa" and (form.get("account_id") or "").strip():
        return _google_shared_values(form), {}
    config: dict = {}
    secrets: dict = {}
    old_secrets = {}
    if existing is not None and existing.secret_enc:
        try:
            old_secrets = crypto.decrypt_json(existing.secret_enc)
        except crypto.SecretUnreadable:
            old_secrets = {}
    for f in cls.fields:
        raw = (form.get(f"cfg_{f.name}") or "").strip()
        if f.secret:
            secrets[f.name] = raw or old_secrets.get(f.name, "")
        else:
            config[f.name] = raw
    cls.validate(config, secrets)
    return config, {k: v for k, v in secrets.items() if v}


def save_mappings(db: Session, source: CalendarSource, form) -> None:
    """Checkbox door_<id> + text filter_<id> for every door."""
    wanted = _ticked_doors(db, form)
    current = {link.door_id: link for link in source.door_links}
    for door_id, link in list(current.items()):
        if door_id not in wanted:
            db.delete(link)
    for door_id, filter_text in wanted.items():
        if door_id in current:
            current[door_id].filter_text = filter_text
        else:
            db.add(DoorCalendar(door_id=door_id, calendar_id=source.id, filter_text=filter_text))


def add_mappings(db: Session, source: CalendarSource, form) -> None:
    """Link the ticked doors to a calendar that already exists. Its other links
    stay, and a blank filter box doesn't clear an existing filter."""
    current = {link.door_id: link for link in source.door_links}
    for door_id, filter_text in _ticked_doors(db, form).items():
        if door_id not in current:
            db.add(DoorCalendar(door_id=door_id, calendar_id=source.id, filter_text=filter_text))
        elif filter_text:
            current[door_id].filter_text = filter_text


def _ticked_doors(db: Session, form) -> dict[int, str | None]:
    """{door id: filter text or None} for every ticked door."""
    return {door.id: (form.get(f"filter_{door.id}") or "").strip() or None
            for door in db.query(Door).all() if form.get(f"door_{door.id}")}


def _google_shared_values(form) -> dict:
    """A Google calendar that uses an uploaded (shared) key: only the account
    and calendar ID are stored with the calendar."""
    from ..db import SessionLocal
    from ..models import GoogleAccount

    raw = (form.get("account_id") or "").strip()
    calendar_id = (form.get("cfg_calendar_id") or "").strip() or (form.get("resource_pick") or "").strip()
    if not raw.isdigit():
        raise ValueError("Choose a Google account (key).")
    with SessionLocal() as db:
        if db.get(GoogleAccount, int(raw)) is None:
            raise ValueError("That Google account no longer exists.")
    if not calendar_id:
        raise ValueError("Enter a calendar ID or pick a Workspace resource.")
    if len(calendar_id) > 300 or any(c.isspace() for c in calendar_id):
        raise ValueError("That doesn't look like a calendar ID.")
    return {"account_id": int(raw), "calendar_id": calendar_id}
