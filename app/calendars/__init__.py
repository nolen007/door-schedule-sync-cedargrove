"""Calendar provider registry.

Add new providers here. Planned but not implemented yet:
  "pco"          Planning Center Calendar API (OAuth / personal access token)
  "google_oauth" Google Calendar with a user's OAuth consent instead of a
                 service account
"""

from zoneinfo import ZoneInfo

from .. import crypto
from .base import CalendarError, CalendarProvider, ConfigField, Event
from .google_sa import GoogleServiceAccountProvider
from .ics import IcsProvider

REGISTRY: dict[str, type[CalendarProvider]] = {
    IcsProvider.type_name: IcsProvider,
    GoogleServiceAccountProvider.type_name: GoogleServiceAccountProvider,
}


def provider_class(type_name: str) -> type[CalendarProvider]:
    try:
        return REGISTRY[type_name]
    except KeyError:
        raise CalendarError(f"Unknown calendar type '{type_name}'.") from None


def build_provider(source, tz: ZoneInfo) -> CalendarProvider:
    """Instantiate the provider for a CalendarSource row. Raises
    CalendarError (never anything else) so callers can isolate failures."""
    cls = provider_class(source.type)
    config = dict(source.config or {})
    if source.type == "google_sa" and config.get("account_id"):
        # Shared key: the account supplies the key and the "Act as" user.
        from ..google_accounts import provider_for

        account = _google_account(source, config["account_id"])
        if account is None:
            raise CalendarError("The Google account this calendar used was removed. Edit the calendar and pick one.")
        return provider_for(account, tz, config.get("calendar_id", ""))
    try:
        secrets = crypto.decrypt_json(source.secret_enc)
    except crypto.SecretUnreadable as exc:
        raise CalendarError(str(exc)) from exc
    return cls(config, secrets, tz)


def _google_account(source, account_id):
    from sqlalchemy.orm import object_session

    from ..db import SessionLocal
    from ..models import GoogleAccount

    session = object_session(source)
    if session is not None:
        return session.get(GoogleAccount, account_id)
    with SessionLocal() as db:
        account = db.get(GoogleAccount, account_id)
        if account is not None:
            db.expunge(account)
        return account


__all__ = [
    "REGISTRY",
    "CalendarError",
    "CalendarProvider",
    "ConfigField",
    "Event",
    "build_provider",
    "provider_class",
]
