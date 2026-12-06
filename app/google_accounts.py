"""Uploaded Google service-account keys, shared by many calendars.

The raw key file is validated, then stored Fernet-encrypted in the database
(the Fernet key sits in the data directory, mode 600, like every other
secret). Pages only ever show client_email, client ID and key ID."""

import json
import re
from zoneinfo import ZoneInfo

from . import crypto
from .calendars.base import CalendarError
from .calendars.google_sa import DIRECTORY_SCOPES, SCOPES, GoogleServiceAccountProvider
from .models import CalendarSource, DoorCalendar, GoogleAccount

MAX_KEY_BYTES = 32 * 1024
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DELEGATION_SCOPES = SCOPES + DIRECTORY_SCOPES


def parse_key(raw: bytes | str) -> dict:
    """Validate an uploaded key file and return the parsed key. Raises
    ValueError with a user-facing message."""
    if isinstance(raw, str):
        raw = raw.encode()
    if not raw or not raw.strip():
        raise ValueError("Choose the service account's JSON key file.")
    if len(raw) > MAX_KEY_BYTES:
        raise ValueError("That file is too large to be a service-account key.")
    try:
        info = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("That file isn't valid JSON. Upload the .json key you downloaded from Google Cloud.") from exc
    GoogleServiceAccountProvider.validate_key(info)
    return info


def clean_user(value: str | None) -> str:
    value = (value or "").strip()
    if value and not EMAIL_RE.match(value):
        raise ValueError("\"Act as\" must be an email address, e.g. admin@yourchurch.org (or blank).")
    return value


def create_account(db, name: str, raw_key: bytes | str, impersonate_user: str = "") -> GoogleAccount:
    info = parse_key(raw_key)
    user = clean_user(impersonate_user)
    account = GoogleAccount(
        name=(name or "").strip() or info["client_email"],
        client_email=str(info["client_email"]),
        client_id=str(info.get("client_id") or "") or None,
        private_key_id=str(info.get("private_key_id") or "") or None,
        impersonate_user=user or None,
        secret_enc=crypto.encrypt_json({"service_account_json": json.dumps(info)}),
    )
    db.add(account)
    db.flush()
    return account


def replace_key(account: GoogleAccount, raw_key: bytes | str) -> None:
    info = parse_key(raw_key)
    account.client_email = str(info["client_email"])
    account.client_id = str(info.get("client_id") or "") or None
    account.private_key_id = str(info.get("private_key_id") or "") or None
    account.secret_enc = crypto.encrypt_json({"service_account_json": json.dumps(info)})


def provider_for(account: GoogleAccount, tz: ZoneInfo, calendar_id: str = "", **kwargs) -> GoogleServiceAccountProvider:
    """A provider that uses this account's key (raises CalendarError if the stored key is unreadable)."""
    try:
        secrets = crypto.decrypt_json(account.secret_enc)
    except crypto.SecretUnreadable as exc:
        raise CalendarError(str(exc)) from exc
    config = {"calendar_id": calendar_id, "impersonate_user": account.impersonate_user or ""}
    return GoogleServiceAccountProvider(config, secrets, tz, **kwargs)


def _norm(text: str) -> str:
    text = re.sub(r"\b(door|doors|room|entrance|entry)\b", " ", text.lower())
    return re.sub(r"[^a-z0-9]+", "", text)


def suggest_door(resource_name: str, doors) -> int | None:
    """Best door for a resource, by name: exact match first, then one name
    containing the other (ignoring words like "door"/"room"). None if
    nothing matches or the match is ambiguous."""
    target = _norm(resource_name)
    if not target:
        return None
    exact = [d.id for d in doors if _norm(d.display_name) == target or _norm(d.unifi_name) == target]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    loose = []
    for d in doors:
        for candidate in {_norm(d.display_name), _norm(d.unifi_name)}:
            if len(candidate) >= 3 and (candidate in target or target in candidate):
                loose.append(d.id)
                break
    return loose[0] if len(loose) == 1 else None


def google_sources(db, calendar_id: str) -> list[CalendarSource]:
    """Every Google calendar source for this calendar ID (any key, enabled or not), oldest first."""
    query = db.query(CalendarSource).filter(CalendarSource.type == "google_sa").order_by(CalendarSource.id)
    return [src for src in query.all() if (src.config or {}).get("calendar_id") == calendar_id]


def existing_google_source(db, calendar_id: str, account_id: int) -> CalendarSource | None:
    """The calendar source to reuse for this resource: an enabled one that
    uses the same key, else None. A disabled source, or one that uses another
    key, is never reused."""
    return next((src for src in google_sources(db, calendar_id)
                 if src.enabled and (src.config or {}).get("account_id") == account_id), None)


def valid_calendar_id(calendar_id: str) -> str:
    calendar_id = (calendar_id or "").strip()
    if not calendar_id or len(calendar_id) > 300 or any(c.isspace() for c in calendar_id):
        raise ValueError(f'"{calendar_id[:60]}" isn\'t a valid calendar ID.')
    return calendar_id


def get_or_create_source(db, account: GoogleAccount, calendar_id: str, name: str = "") -> tuple[CalendarSource, bool]:
    """The source for this key and calendar, adding one if there is none to reuse. Returns (source, created)."""
    source = existing_google_source(db, calendar_id, account.id)
    if source is not None:
        return source, False
    source = CalendarSource(
        name=(name or "").strip() or calendar_id,
        type="google_sa",
        enabled=True,
        config={"account_id": account.id, "calendar_id": calendar_id},
        secret_enc=None,
    )
    db.add(source)
    db.flush()
    return source, True


def release_resource(db, calendar_id: str, keep_door_id: int) -> set[int]:
    """Unlink this resource from every door except `keep_door_id`. Returns the doors that lost it."""
    source_ids = [src.id for src in google_sources(db, calendar_id)]
    links = db.query(DoorCalendar).filter(
        DoorCalendar.calendar_id.in_(source_ids), DoorCalendar.door_id != keep_door_id
    ).all() if source_ids else []
    released = {link.door_id for link in links}
    for link in links:
        db.delete(link)
    db.flush()
    return released


def set_door_resource(db, door, account: GoogleAccount, calendar_id: str, name: str = "") -> tuple[CalendarSource, bool]:
    """Link this door to one Workspace resource calendar, reusing a source
    that already exists for that resource. Replaces any previous Google
    mapping for this door; ICS mappings are left alone. Returns (source, created)."""
    calendar_id = valid_calendar_id(calendar_id)
    source, created = get_or_create_source(db, account, calendar_id, name)
    links = db.query(DoorCalendar).filter(DoorCalendar.door_id == door.id).all()
    source_ids = {link.calendar_id: link for link in links}
    others = db.query(CalendarSource).filter(
        CalendarSource.id.in_(source_ids), CalendarSource.type == "google_sa"
    ).all() if source_ids else []
    for src in others:
        if src.id != source.id:
            db.delete(source_ids[src.id])
    db.flush()
    if db.query(DoorCalendar).filter(DoorCalendar.door_id == door.id, DoorCalendar.calendar_id == source.id).first() is None:
        db.add(DoorCalendar(door_id=door.id, calendar_id=source.id))
        db.flush()
    return source, created


def unlink_door_calendar(db, door_id: int, source_id: int) -> bool:
    link = db.query(DoorCalendar).filter(DoorCalendar.door_id == door_id, DoorCalendar.calendar_id == source_id).first()
    if link is None:
        return False
    db.delete(link)
    db.flush()
    return True
