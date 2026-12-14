"""Google Calendar via a service account.

Two ways to read a calendar:

* Share it with the account's client_email ("See all event details"), or
* Google Workspace *resource* calendars (a door set up as a room/resource),
  which can't be shared with anyone: grant the service account domain-wide
  delegation and have it act as a Workspace admin ("Act as" user). This is
  how the original Door Schedule Sync worked and what most churches and
  schools with doors-as-resources need.

The key is uploaded once on the Google page (app/routes/google.py) and shared
by every calendar that uses it (calendar config carries an "account_id").
Older calendars may still carry their own key in their secrets.

Delegation scopes: calendar.readonly (reading events) and, only for the
"pick from Workspace resources" list, admin.directory.resource.calendar.readonly.
They are requested separately because Google refuses a token that asks for
any scope the Admin console hasn't authorized.
"""

import json
import re
import uuid
from datetime import date, datetime, time, timezone
from urllib.parse import quote

from .. import http
from .door_time import DoorTimeError, door_window
from .base import CalendarError, CalendarProvider, ConfigField, Event, fetch_time_left, within_fetch_deadline

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
DIRECTORY_SCOPES = ["https://www.googleapis.com/auth/admin.directory.resource.calendar.readonly"]
API_BASE = "https://www.googleapis.com/calendar/v3"
DIRECTORY_BASE = "https://admin.googleapis.com/admin/directory/v1"
MAX_PAGES = 40
TOKEN_URIS = {"https://oauth2.googleapis.com/token", "https://accounts.google.com/o/oauth2/token"}
PEM_RE = re.compile(r"\s*-----BEGIN ((?:RSA )?PRIVATE KEY)-----[A-Za-z0-9+/=\s]+-----END \1-----\s*")


def token_error_message(exc: Exception, scopes: list[str], subject: str, client_id: str) -> str:
    """Explain why Google refused to issue a token, without echoing anything secret."""
    text = " ".join(str(a) for a in getattr(exc, "args", ()))
    cid = f" (client ID {client_id})" if client_id else ""
    which = "the directory scope (admin.directory.resource.calendar.readonly)" if scopes == DIRECTORY_SCOPES \
        else "the calendar scope (calendar.readonly)"
    if "unauthorized_client" in text:
        return (f"Google says domain-wide delegation isn't set up for this key{cid} and {which}. In the Google "
                "Admin console, Security > API controls > Domain-wide delegation, add this client ID with that scope.")
    if "invalid_grant" in text:
        if subject:
            return (f"Google rejected the \"Act as\" user {subject}. It must be a real user in your Workspace "
                    "domain (an admin is best), and the clock on this server must be correct.")
        return "Google rejected the service account (invalid grant). Check the key hasn't been deleted or disabled."
    if "invalid_scope" in text:
        return f"Google refused {which}."
    return "Google rejected the service account."


def denied_message(what: str, response) -> str:
    reason = ""
    try:
        err = response.json().get("error", {})
        reason = err.get("message", "") if isinstance(err, dict) else ""
    except Exception:  # noqa: BLE001
        pass
    hint = ""
    if what == "resource list":
        hint = (" The \"Act as\" user must be a Workspace super admin, the Admin SDK API must be enabled "
                "in the Google Cloud project, and the directory scope must be added to domain-wide delegation.")
    elif what == "calendar list":
        hint = " Check the Google Calendar API is enabled in the Google Cloud project."
    reason = reason[:160]
    return f"Google denied access to the {what} ({response.status_code}{': ' + reason if reason else ''}).{hint}"


class GoogleServiceAccountProvider(CalendarProvider):
    type_name = "google_sa"
    label = "Google Calendar (service account)"
    advanced = False
    description = (
        "Reads a Google calendar with a service-account key: a shared calendar, or Google Workspace "
        "resource calendars (doors booked like rooms) through domain-wide delegation. Upload the key "
        "once and use it for every door."
    )
    fields = [
        ConfigField(
            "calendar_id",
            "Calendar ID",
            placeholder="c_abc123@group.calendar.google.com",
            help="Google Calendar settings, \"Integrate calendar\" section.",
        ),
        ConfigField(
            "impersonate_user",
            "Act as user (domain-wide delegation, optional)",
            required=False,
            placeholder="admin@example.org",
        ),
        ConfigField(
            "service_account_json",
            "Service account key (JSON)",
            secret=True,
            multiline=True,
            help="Paste the whole JSON key file. Stored encrypted; never shown again.",
        ),
    ]

    def __init__(self, *args, token_provider=None, directory_token_provider=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._token_provider = token_provider
        self._directory_token_provider = directory_token_provider or token_provider
        self._creds: dict[tuple, object] = {}

    @classmethod
    def validate(cls, config: dict, secrets: dict) -> None:
        super().validate(config, secrets)
        try:
            info = json.loads(secrets.get("service_account_json", ""))
        except ValueError as exc:
            raise ValueError("Service account key is not valid JSON.") from exc
        cls.validate_key(info)

    @staticmethod
    def validate_key(info) -> None:
        """Raise ValueError (user-facing) unless `info` is a service-account key."""
        if not isinstance(info, dict) or info.get("type") != "service_account" or "client_email" not in info or "private_key" not in info:
            raise ValueError("That JSON doesn't look like a service-account key (type/client_email/private_key).")

        private_key = info["private_key"]
        if not isinstance(private_key, str) or not PEM_RE.fullmatch(private_key):
            raise ValueError("The private_key in that service-account key isn't a PEM private key. Download a new "
                             "JSON key from Google Cloud and upload it unchanged.")

        token_uri = info.get("token_uri")
        if not isinstance(token_uri, str) or token_uri not in TOKEN_URIS:
            raise ValueError("Service account key must use a Google OAuth token endpoint.")

    def _key_info(self) -> dict:
        try:
            info = json.loads(self.secrets.get("service_account_json", "{}"))
        except ValueError:
            return {}
        return info if isinstance(info, dict) else {}

    @property
    def client_email(self) -> str:
        return str(self._key_info().get("client_email", ""))

    @property
    def client_id(self) -> str:
        return str(self._key_info().get("client_id", ""))

    def _token(self, scopes: list[str] | None = None) -> str:
        scopes = scopes or SCOPES
        if self._token_provider is not None:
            provider = self._directory_token_provider if scopes == DIRECTORY_SCOPES else self._token_provider
            return provider()
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2 import service_account

        subject = (self.config.get("impersonate_user") or "").strip()
        key = tuple(scopes)
        creds = self._creds.get(key)
        if creds is None:
            try:
                info = json.loads(self.secrets["service_account_json"])
                self.validate_key(info)
                creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
            except Exception as exc:  # noqa: BLE001
                raise CalendarError("Service account key could not be loaded.") from exc
            if subject:
                creds = creds.with_subject(subject)
            self._creds[key] = creds
        if not creds.valid:
            try:
                creds.refresh(GoogleAuthRequest())
            except Exception as exc:  # noqa: BLE001
                raise CalendarError(token_error_message(exc, scopes, subject, self.client_id)) from exc
        return creds.token

    def _client(self):
        return self._http or http.make_client(timeout=20.0)

    def _calendar_path(self) -> str:
        return f"{API_BASE}/calendars/{quote(self.config['calendar_id'].strip(), safe='')}"

    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        return within_fetch_deadline(lambda deadline: self._list_events(start, end, deadline))

    def _list_events(self, start: datetime, end: datetime, deadline: float) -> list[Event]:
        params = {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": "250",
            "showDeleted": "false",
        }
        headers = {"Authorization": f"Bearer {self._token()}"}
        client = self._client()
        items: list[dict] = []
        try:
            for _ in range(MAX_PAGES):
                r = client.get(f"{self._calendar_path()}/events", params=params, headers=headers,
                               timeout=min(20.0, fetch_time_left(deadline)))
                if r.status_code == 404:
                    raise CalendarError(
                        "Calendar not found (404). Check the calendar ID and that it is shared with "
                        f"{self.client_email or 'the service account'}."
                    )
                if r.status_code in (401, 403):
                    raise CalendarError(f"Google denied access ({r.status_code}).")
                if r.status_code >= 400:
                    raise CalendarError(f"Google Calendar API error {r.status_code}.")
                body = r.json()
                # A real events list always carries "items" (empty when there
                # are no events); a bare kind label is not "no events".
                if (not isinstance(body, dict) or body.get("kind") != "calendar#events"
                        or not isinstance(body.get("items"), list)):
                    raise CalendarError("Google returned an invalid events response.")
                items.extend(body["items"])
                token = body.get("nextPageToken")
                if token is not None and not isinstance(token, str):
                    raise CalendarError("Google returned an invalid pagination token.")
                if not token:
                    break
                params = {**params, "pageToken": token}
            else:
                raise CalendarError("Too many pages of events from Google.")
        except CalendarError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CalendarError("Could not read Google Calendar response.") from exc
        finally:
            if self._http is None:
                client.close()
        try:
            return [event for item in items if (event := self._to_event(item)) is not None]
        except (ValueError, TypeError, AttributeError) as exc:
            raise CalendarError("Google returned a malformed event.") from exc

    def _to_event(self, item: dict) -> Event | None:
        if item.get("status") in ("cancelled", "tentative"):
            return None
        attendees = item.get("attendees", [])
        if not isinstance(attendees, list) or not all(isinstance(attendee, dict) for attendee in attendees):
            raise ValueError("Invalid event attendees.")
        calendar_id = self.config["calendar_id"].strip().casefold()
        if any(attendee.get("responseStatus") in ("declined", "tentative") and (
            attendee.get("self") is True or str(attendee.get("email", "")).casefold() == calendar_id
        ) for attendee in attendees):
            return None
        if not isinstance(item.get("id"), str) or not item["id"]:
            raise ValueError("Missing event ID.")
        if any(item.get(key) is not None and not isinstance(item[key], str) for key in ("summary", "location", "status")):
            raise ValueError("Invalid event text.")
        s, e = item.get("start", {}), item.get("end", {})
        if "dateTime" in s and "dateTime" in e:
            start = datetime.fromisoformat(s["dateTime"])
            end = datetime.fromisoformat(e["dateTime"])
            all_day = False
            if start.tzinfo is None:
                start = start.replace(tzinfo=self.tz)
            if end.tzinfo is None:
                end = end.replace(tzinfo=self.tz)
        elif "date" in s and "date" in e:
            start = datetime.combine(date.fromisoformat(s["date"]), time(0), tzinfo=self.tz)
            end = datetime.combine(date.fromisoformat(e["date"]), time(0), tzinfo=self.tz)
            all_day = True
        else:
            raise ValueError("Missing event time.")
        if end.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
            raise ValueError("Event ends before or at its start.")
        door_error = None
        try:
            door = door_window(item.get("description"), start.astimezone(self.tz).date(), self.tz)
        except DoorTimeError as exc:
            door, door_error = None, str(exc)
        return Event(
            id=item.get("id", ""),
            title=item.get("summary", "") or "",
            location=item.get("location", "") or "",
            start=start,
            end=end,
            all_day=all_day,
            door_start=door[0] if door else None,
            door_end=door[1] if door else None,
            door_error=door_error,
        )

    # --- discovery (Test button, "pick from Workspace resources") ----------

    def _get_json(self, url: str, params: dict, scopes: list[str], what: str) -> dict:
        client = self._client()
        try:
            r = client.get(url, params=params, headers={"Authorization": f"Bearer {self._token(scopes)}"})
            if r.status_code in (401, 403):
                raise CalendarError(denied_message(what, r))
            if r.status_code >= 400:
                raise CalendarError(f"Google {what} error {r.status_code}.")
            body = r.json()
            if not isinstance(body, dict):
                raise CalendarError(f"Google returned an invalid {what} response.")
            return body
        except CalendarError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CalendarError(f"Could not read Google's {what} response.") from exc
        finally:
            if self._http is None:
                client.close()

    def list_calendars(self) -> list[dict]:
        """Calendars this account (acting as the Act-as user, if any) can see:
        [{"id", "name"}]. Calendars shared with the service account appear
        here only once they are in its calendar list; the Test button also
        reads a specific calendar for that case."""
        found: list[dict] = []
        params: dict = {"maxResults": "250", "minAccessRole": "reader"}
        for _ in range(MAX_PAGES):
            body = self._get_json(f"{API_BASE}/users/me/calendarList", params, SCOPES, "calendar list")
            items = body.get("items", [])
            if not isinstance(items, list):
                raise CalendarError("Google returned an invalid calendar list.")
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    name = item.get("summaryOverride") or item.get("summary") or item["id"]
                    found.append({"id": item["id"], "name": str(name)})
            token = body.get("nextPageToken")
            if not isinstance(token, str) or not token:
                break
            params = {**params, "pageToken": token}
        return found

    def list_resources(self) -> list[dict]:
        """Every Workspace resource (room / door) calendar through the Admin
        SDK Directory API: [{"name", "email", "building", "capacity", "description"}],
        where "email" is the calendar ID. Needs an Act-as user who is a super
        admin and the directory scope authorized for delegation."""
        found: list[dict] = []
        params: dict = {"maxResults": "200"}
        url = f"{DIRECTORY_BASE}/customer/my_customer/resources/calendars"
        for _ in range(MAX_PAGES):
            body = self._get_json(url, params, DIRECTORY_SCOPES, "resource list")
            items = body.get("items", [])
            if not isinstance(items, list):
                raise CalendarError("Google returned an invalid resource list.")
            for item in items:
                if not isinstance(item, dict):
                    continue
                email = item.get("resourceEmail")
                if not isinstance(email, str) or not email:
                    continue
                name = item.get("resourceName") or item.get("generatedResourceName") or email
                found.append({
                    "name": str(name),
                    "email": email,
                    "building": str(item.get("buildingId") or ""),
                    "capacity": item.get("capacity") if isinstance(item.get("capacity"), int) else None,
                    "description": str(item.get("resourceDescription") or ""),
                })
            token = body.get("nextPageToken")
            if not isinstance(token, str) or not token:
                break
            params = {**params, "pageToken": token}
        found.sort(key=lambda r: r["name"].lower())
        return found

    # --- push notifications (Advanced) --------------------------------

    def watch(self, webhook_url: str, token: str) -> dict:
        body = {"id": str(uuid.uuid4()), "type": "web_hook", "address": webhook_url, "token": token}
        client = self._client()
        try:
            r = client.post(
                f"{self._calendar_path()}/events/watch",
                headers={"Authorization": f"Bearer {self._token()}"},
                json=body,
            )
            if r.status_code >= 400:
                raise CalendarError(f"Google refused the watch request ({r.status_code}).")
            return r.json()
        except CalendarError:
            raise
        except Exception as exc:
            raise CalendarError("Could not register Google Calendar notifications.") from exc
        finally:
            if self._http is None:
                client.close()

    def stop_channel(self, channel_id: str, resource_id: str) -> None:
        client = self._client()
        try:
            client.post(
                f"{API_BASE}/channels/stop",
                headers={"Authorization": f"Bearer {self._token()}"},
                json={"id": channel_id, "resourceId": resource_id},
            )
        finally:
            if self._http is None:
                client.close()
