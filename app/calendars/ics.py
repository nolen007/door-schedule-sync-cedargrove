"""ICS / iCalendar feed (a URL, no authentication).

Works with the "secret address in iCal format" of a Google calendar, the
published ICS link of an Outlook/Microsoft 365 calendar, Planning Center
Calendar feeds, and most church/school management systems. This is the only
way Outlook and Planning Center are supported for now (no API sign-in).

Recurring events (RRULE/RDATE/EXDATE and moved instances) are expanded with
recurring-ical-events. Times with a TZID, UTC times and floating times (no
zone; read in the feed's X-WR-TIMEZONE if any, otherwise in this app's
timezone) are all handled. Cancelled events/instances are skipped.
"""

import ipaddress
import os
import socket
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import icalendar
import recurring_ical_events

from .. import http
from .base import CalendarError, CalendarProvider, ConfigField, Event, fetch_time_left, within_fetch_deadline

MAX_FEED_BYTES = 15 * 1024 * 1024
MAX_FEED_COMPONENTS = 10_000
MAX_EXPANDED_EVENTS = 2_000
MAX_EXPANDED_TEXT_BYTES = 2 * 1024 * 1024
IGNORED_STATUSES = {"CANCELLED", "TENTATIVE"}


HTTPS_REQUIRED = ("Feed links must use HTTPS. For a feed served over plain HTTP on your own network, "
                  "set ICS_ALLOW_LAN_HTTP=1 (only private/local addresses are then allowed over HTTP).")


def _http_target(url: str) -> str:
    try:
        target = urlsplit(url)
        if target.scheme in {"http", "https"} and target.hostname and target.username is None:
            return url
    except ValueError:
        pass
    raise CalendarError("Feed and redirect destinations must use HTTP or HTTPS with a valid host.")


def lan_http_allowed() -> bool:
    return os.environ.get("ICS_ALLOW_LAN_HTTP", "").strip().lower() in ("1", "true", "yes", "on")


def _default_resolve(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})


resolve_host = _default_resolve  # replaced in tests


def is_private_host(host: str) -> bool:
    """True if `host` is (or resolves to any) loopback, private, link-local
    or otherwise non-public address."""
    host = (host or "").strip("[]")
    try:
        addresses = [host] if _is_ip(host) else resolve_host(host)
    except OSError as exc:
        raise CalendarError("Could not resolve the feed's host name.") from exc
    if not addresses:
        raise CalendarError("Could not resolve the feed's host name.")
    for value in addresses:
        ip = ipaddress.ip_address(value.split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            return True
    return False


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return False


def check_hop(url: str, origin_private: bool | None) -> bool:
    """Validate one request target. `origin_private` is None for the feed's
    own URL, else whether that URL's host was private (for redirects).
    Returns whether this target's host is private."""
    target = urlsplit(_http_target(url))
    private = None
    if target.scheme == "http":
        private = is_private_host(target.hostname)
        if not (lan_http_allowed() and private):
            raise CalendarError(HTTPS_REQUIRED)
    if origin_private is False:
        if private is None:
            private = is_private_host(target.hostname)
        if private:
            raise CalendarError("Feed redirected to a private or local network address; refused.")
    if private is None and origin_private is None:
        private = is_private_host(target.hostname)
    return bool(private)


class IcsProvider(CalendarProvider):
    type_name = "ics"
    label = "ICS feed (iCal URL)"
    description = (
        "Any calendar that can publish an .ics link: Google Calendar's secret iCal address, "
        "Outlook/Microsoft 365 published calendars, Planning Center, and others. "
        "(Outlook and Planning Center are supported only through their ICS feed links for now.)"
    )
    fields = [
        ConfigField(
            "url",
            "Feed URL",
            placeholder="https://calendar.example.org/feed.ics",
            secret=True,
            help="webcal:// links work too. Stored encrypted.",
        )
    ]

    @classmethod
    def validate(cls, config: dict, secrets: dict) -> None:
        super().validate(config, secrets)
        url = secrets.get("url", "").strip()
        try:
            target = urlsplit(_http_target("https://" + url[9:] if url.lower().startswith("webcal://") else url))
            if target.scheme == "http" and not (lan_http_allowed() and is_private_host(target.hostname)):
                raise CalendarError(HTTPS_REQUIRED)
        except CalendarError as exc:
            raise ValueError(str(exc)) from None

    def _fetch(self, deadline: float | None = None) -> bytes:
        url = (self.secrets.get("url") or self.config.get("url", "")).strip()
        if url.lower().startswith("webcal://"):
            url = "https://" + url[len("webcal://"):]
        client = self._http or http.make_client(timeout=30.0)
        try:
            origin_private = None
            for _ in range(6):
                private = check_hop(url, origin_private)
                if origin_private is None:
                    origin_private = private
                timeout = min(30.0, fetch_time_left(deadline)) if deadline is not None else 30.0
                with client.stream("GET", url, headers={"Accept": "text/calendar, */*"},
                                   follow_redirects=False, timeout=timeout) as response:
                    if response.is_redirect and "location" in response.headers:
                        url = urljoin(url, response.headers["location"])
                        continue
                    if not response.is_success:
                        raise CalendarError(f"Feed returned HTTP {response.status_code}.")
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        if deadline is not None:
                            fetch_time_left(deadline)
                        size += len(chunk)
                        if size > MAX_FEED_BYTES:
                            raise CalendarError("Feed is larger than 15 MB.")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise CalendarError("Feed exceeded five redirects.")
        except CalendarError:
            raise
        except Exception as exc:  # noqa: BLE001 - network errors of every kind
            raise CalendarError("Could not download feed.") from exc
        finally:
            if self._http is None:
                client.close()

    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        try:
            return within_fetch_deadline(lambda deadline: parse_ics(self._fetch(deadline), start, end, self.tz))
        except CalendarError:
            raise
        except Exception as exc:
            raise CalendarError("Feed contains malformed calendar data.") from exc


def _as_aware(value, tz) -> tuple[datetime, bool]:
    """Return (aware datetime, is_all_day)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:  # floating time
            return value.replace(tzinfo=tz), False
        return value, False
    if isinstance(value, date):
        return datetime.combine(value, time(0), tzinfo=tz), True
    raise ValueError(f"unsupported date value {value!r}")


def _text(component, key: str) -> str:
    value = component.get(key)
    return str(value).strip() if value is not None else ""


def _occurrences(cal, start: datetime, end: datetime):
    try:
        query = recurring_ical_events.of(cal, skip_bad_series=False)
        count = 0
        # CalendarQuery.between() materializes the whole feed. Iterate its
        # series directly so the budget applies before copying each event.
        for series in query.series:
            for occurrence in series.between(start, end):
                count += 1
                if count > MAX_EXPANDED_EVENTS:
                    raise CalendarError("Feed expands to too many events.")
                yield occurrence.as_component(query.keep_recurrence_attributes)
    except CalendarError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CalendarError("Could not expand recurring events.") from exc


def parse_ics(data: bytes | str, start: datetime, end: datetime, tz) -> list[Event]:
    try:
        cal = icalendar.Calendar.from_ical(data)
    except Exception as exc:  # noqa: BLE001
        raise CalendarError("Not a valid iCalendar feed.") from exc
    if cal.name != "VCALENDAR":
        raise CalendarError("Not a valid iCalendar feed (no VCALENDAR).")

    components = cal.walk("VEVENT")
    if len(components) > MAX_FEED_COMPONENTS:
        raise CalendarError("Feed contains too many events.")
    for component in components:
        if _text(component, "STATUS").upper() not in IGNORED_STATUSES and (
            component.errors or "DTSTART" not in component
        ):
            raise CalendarError("Feed contains a malformed event.")
        rules = component.get("RRULE", [])
        if not isinstance(rules, list):
            rules = [rules]
        for rule in rules:
            # The library eagerly builds each rule's dates before yielding
            # occurrences, so bound its density before invoking it.
            frequencies = rule.get("FREQ", [])
            hours = len(rule.get("BYHOUR", [])) or (24 if "HOURLY" in frequencies else 1)
            density = hours * max(1, len(rule.get("BYMINUTE", [])))
            density *= max(1, len(rule.get("BYSECOND", [])))
            if density > 48 or any(freq in ("SECONDLY", "MINUTELY") for freq in frequencies):
                raise CalendarError("Feed contains a recurrence that repeats too frequently.")

    # Calendars exported with X-WR-TIMEZONE (Google does this) store times
    # in UTC or floating and expect the reader to apply that zone.
    try:
        import x_wr_timezone

        cal = x_wr_timezone.to_standard(cal)
    except ImportError:  # pragma: no cover - dependency of recurring-ical-events
        pass

    # Query a day wider on each side, then filter exactly once every time
    # is timezone-aware: floating and all-day values can't be compared to
    # aware bounds reliably inside the library.
    events: list[Event] = []
    text_bytes = 0
    for comp in _occurrences(cal, start - timedelta(days=1), end + timedelta(days=1)):
        if _text(comp, "STATUS").upper() in IGNORED_STATUSES:
            continue
        if "DTSTART" not in comp:
            raise CalendarError("Feed contains an event with no start time.")
        raw_start = comp.decoded("DTSTART")
        ev_start, all_day = _as_aware(raw_start, tz)
        if "DTEND" in comp:
            ev_end, end_all_day = _as_aware(comp.decoded("DTEND"), tz)
            if all_day != end_all_day:
                raise CalendarError("Feed contains an event with incompatible start and end times.")
        elif "DURATION" in comp:
            duration = comp.decoded("DURATION")
            # Exact durations are absolute time; day durations are calendar days.
            ev_end = ev_start + duration if all_day else (ev_start.astimezone(timezone.utc) + duration)
        else:
            ev_end = ev_start + (timedelta(days=1) if all_day else timedelta(0))
        # Compare in UTC (same-tzinfo comparisons ignore DST `fold`).
        s_utc, e_utc = ev_start.astimezone(timezone.utc), ev_end.astimezone(timezone.utc)
        if e_utc < s_utc:
            raise CalendarError("Feed contains an event ending before it starts.")
        if e_utc == s_utc:
            continue
        if e_utc <= start.astimezone(timezone.utc) or s_utc >= end.astimezone(timezone.utc):
            continue
        title, location = _text(comp, "SUMMARY"), _text(comp, "LOCATION")
        uid = _text(comp, "UID") or f"{title}-{ev_start.isoformat()}"
        text_bytes += sum(len(value.encode("utf-8")) for value in (uid, title, location))
        if text_bytes > MAX_EXPANDED_TEXT_BYTES:
            raise CalendarError("Feed expands to too much event text.")
        events.append(
            Event(
                id=f"{uid}@{ev_start.isoformat()}",
                title=title,
                location=location,
                start=ev_start,
                end=ev_end,
                all_day=all_day,
            )
        )
    events.sort(key=lambda e: (e.start.astimezone(timezone.utc), e.end.astimezone(timezone.utc), e.id))
    return events
