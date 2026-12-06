from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import http
from app.calendars.base import CalendarError
from app.calendars.ics import IcsProvider, parse_ics

from .fakes import FakeUnifi, FakeWeb

CHI = ZoneInfo("America/Chicago")
START = datetime(2026, 12, 2, 0, 0, tzinfo=CHI)  # Wednesday
END = datetime(2026, 12, 9, 0, 0, tzinfo=CHI)

FEED = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VTIMEZONE
TZID:America/Chicago
BEGIN:STANDARD
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
TZOFFSETFROM:-0500
TZOFFSETTO:-0600
TZNAME:CST
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
TZOFFSETFROM:-0600
TZOFFSETTO:-0500
TZNAME:CDT
END:DAYLIGHT
END:VTIMEZONE
BEGIN:VEVENT
UID:weekly-choir
SUMMARY:Choir practice
LOCATION:Music Room
DTSTART;TZID=America/Chicago:20261105T183000
DTEND;TZID=America/Chicago:20261105T200000
RRULE:FREQ=WEEKLY;BYDAY=TH
END:VEVENT
BEGIN:VEVENT
UID:daily-standup
SUMMARY:Daily open
DTSTART;TZID=America/Chicago:20261201T080000
DTEND;TZID=America/Chicago:20261201T083000
RRULE:FREQ=DAILY;COUNT=10
EXDATE;TZID=America/Chicago:20261204T080000
END:VEVENT
BEGIN:VEVENT
UID:daily-standup
RECURRENCE-ID;TZID=America/Chicago:20261205T080000
SUMMARY:Daily open (moved)
DTSTART;TZID=America/Chicago:20261205T100000
DTEND;TZID=America/Chicago:20261205T103000
END:VEVENT
BEGIN:VEVENT
UID:daily-standup
RECURRENCE-ID;TZID=America/Chicago:20261206T080000
SUMMARY:Daily open
STATUS:CANCELLED
DTSTART;TZID=America/Chicago:20261206T080000
DTEND;TZID=America/Chicago:20261206T083000
END:VEVENT
BEGIN:VEVENT
UID:utc-event
SUMMARY:Board meeting
DTSTART:20261204T010000Z
DTEND:20261204T023000Z
END:VEVENT
BEGIN:VEVENT
UID:floating-event
SUMMARY:Floating cleanup
DTSTART:20261205T090000
DTEND:20261205T110000
END:VEVENT
BEGIN:VEVENT
UID:all-day
SUMMARY:Holiday
DTSTART;VALUE=DATE:20261207
DTEND;VALUE=DATE:20261208
END:VEVENT
BEGIN:VEVENT
UID:cancelled
SUMMARY:Cancelled thing
STATUS:CANCELLED
DTSTART;TZID=America/Chicago:20261203T120000
DTEND;TZID=America/Chicago:20261203T130000
END:VEVENT
BEGIN:VEVENT
UID:duration-event
SUMMARY:With duration
DTSTART;TZID=America/Chicago:20261208T150000
DURATION:PT90M
END:VEVENT
BEGIN:VEVENT
UID:outside
SUMMARY:Far future
DTSTART;TZID=America/Chicago:20270115T150000
DTEND;TZID=America/Chicago:20270115T160000
END:VEVENT
END:VCALENDAR
"""


@pytest.fixture
def events():
    return parse_ics(FEED, START, END, CHI)


def by_title(events, title):
    return [e for e in events if e.title == title]


def local(e):
    return e.start.astimezone(CHI).strftime("%a %H:%M"), e.end.astimezone(CHI).strftime("%a %H:%M")


def test_weekly_rrule_with_tzid_expands_into_window(events):
    choir = by_title(events, "Choir practice")
    assert [local(e) for e in choir] == [("Thu 18:30", "Thu 20:00")]
    assert choir[0].location == "Music Room"


def test_daily_rrule_respects_exdate_moved_and_cancelled_instances(events):
    daily = sorted(by_title(events, "Daily open"), key=lambda e: e.start)
    days = [e.start.astimezone(CHI).day for e in daily]
    # 1st is before the window; 4th is EXDATE; 5th moved; 6th cancelled; COUNT=10 ends on the 10th.
    assert days == [2, 3, 7, 8]
    moved = by_title(events, "Daily open (moved)")
    assert [local(e) for e in moved] == [("Sat 10:00", "Sat 10:30")]


def test_utc_times_are_converted(events):
    (board,) = by_title(events, "Board meeting")
    assert board.start == datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)
    assert local(board) == ("Thu 19:00", "Thu 20:30")


def test_floating_times_use_configured_timezone(events):
    (cleanup,) = by_title(events, "Floating cleanup")
    assert cleanup.start.tzinfo is not None
    assert local(cleanup) == ("Sat 09:00", "Sat 11:00")


def test_all_day_events_are_flagged(events):
    (holiday,) = by_title(events, "Holiday")
    assert holiday.all_day
    assert holiday.start == datetime(2026, 12, 7, 0, 0, tzinfo=CHI)


def test_cancelled_events_are_skipped(events):
    assert not by_title(events, "Cancelled thing")


def test_duration_without_dtend(events):
    (e,) = by_title(events, "With duration")
    assert local(e) == ("Tue 15:00", "Tue 16:30")


def test_events_outside_window_are_dropped(events):
    assert not by_title(events, "Far future")


def test_x_wr_timezone_feeds():
    feed = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Google Inc//Google Calendar 70.9054//EN
X-WR-TIMEZONE:America/Chicago
BEGIN:VEVENT
UID:g1
SUMMARY:Youth night
DTSTART:20261203T000000Z
DTEND:20261203T020000Z
END:VEVENT
END:VCALENDAR
"""
    (e,) = parse_ics(feed, START, END, ZoneInfo("UTC"))
    assert local(e) == ("Wed 18:00", "Wed 20:00")


def test_invalid_feed_raises_calendar_error():
    with pytest.raises(CalendarError):
        parse_ics("<html>not a calendar</html>", START, END, CHI)


@pytest.mark.parametrize(("rule", "message"), [
    ("FREQ=SECONDLY", "repeats too frequently"),
    ("FREQ=DAILY;COUNT=5", "expands to too many events"),
])
def test_recurrence_budget_is_enforced(rule, message, monkeypatch):
    from app.calendars import ics

    monkeypatch.setattr(ics, "MAX_EXPANDED_EVENTS", 2)
    feed = EMPTY_FEED.replace("END:VCALENDAR", (
        "BEGIN:VEVENT\nUID:dense\nDTSTART:20261203T180000Z\nDURATION:PT1S\n"
        f"RRULE:{rule}\nEND:VEVENT\nEND:VCALENDAR"
    ))
    with pytest.raises(CalendarError, match=message):
        parse_ics(feed, START, END, CHI)


def test_tentative_ics_event_is_ignored():
    feed = EMPTY_FEED.replace("END:VCALENDAR", (
        "BEGIN:VEVENT\nUID:tentative\nDTSTART:20261203T180000Z\nDURATION:PT1H\n"
        "STATUS:TENTATIVE\nEND:VEVENT\nEND:VCALENDAR"
    ))
    assert parse_ics(feed, START, END, CHI) == []


def test_hourly_recurrence_within_budget_is_preserved():
    feed = EMPTY_FEED.replace("END:VCALENDAR", (
        "BEGIN:VEVENT\nUID:hourly\nDTSTART:20261203T180000Z\nDURATION:PT30M\n"
        "RRULE:FREQ=HOURLY;COUNT=2\nEND:VEVENT\nEND:VCALENDAR"
    ))
    assert [event.start.hour for event in parse_ics(feed, START, END, CHI)] == [18, 19]


def test_provider_downloads_feed_and_handles_webcal():
    web = FakeWeb(FakeUnifi())
    web.add("https://calendar.test/feed.ics", FEED)
    http.set_transport(httpx.MockTransport(web))
    provider = IcsProvider({"url": "webcal://calendar.test/feed.ics"}, {}, CHI)
    events = provider.list_events(START, END)
    assert by_title(events, "Choir practice")
    assert web.requests[0].url.scheme == "https"


def test_provider_reports_http_errors():
    web = FakeWeb(FakeUnifi())
    web.add("https://calendar.test/feed.ics", "nope", status=500)
    http.set_transport(httpx.MockTransport(web))
    with pytest.raises(CalendarError, match="HTTP 500"):
        IcsProvider({"url": "https://calendar.test/feed.ics"}, {}, CHI).list_events(START, END)


def test_provider_validation():
    with pytest.raises(ValueError):
        IcsProvider.validate({}, {"url": ""})
    with pytest.raises(ValueError):
        IcsProvider.validate({}, {"url": "ftp://x"})
    IcsProvider.validate({}, {"url": "https://calendar.test/feed.ics"})


def test_redirect_rejects_non_http_and_hides_private_url():
    import httpx

    from app.calendars.base import CalendarError

    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(302, headers={"Location": "file:///tmp/PRIVATE-FEED"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        provider = IcsProvider({}, {"url": "https://calendar.test/PRIVATE-FEED"}, CHI, http=client)
        with pytest.raises(CalendarError, match="must use HTTP or HTTPS") as caught:
            provider._fetch()
    assert len(requests) == 1
    assert "PRIVATE-FEED" not in str(caught.value)


def _redirecting_client(chain):
    """chain: {url: (status, location_or_body)}; records requested URLs."""
    import httpx

    seen = []

    def handler(request):
        url = str(request.url)
        seen.append(url)
        status, value = chain[url]
        if status in (301, 302, 307):
            return httpx.Response(status, headers={"Location": value})
        return httpx.Response(status, content=value.encode(), headers={"Content-Type": "text/calendar"})

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


EMPTY_FEED = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//T//EN\nEND:VCALENDAR\n"


@pytest.mark.parametrize("url", ["http://calendar.test/feed.ics", "http://192.168.1.5/feed.ics"])
def test_plain_http_feeds_are_refused_by_default(url, monkeypatch):
    monkeypatch.delenv("ICS_ALLOW_LAN_HTTP", raising=False)
    with pytest.raises(ValueError, match="HTTPS"):
        IcsProvider.validate({}, {"url": url})
    client, seen = _redirecting_client({url: (200, EMPTY_FEED)})
    with pytest.raises(CalendarError, match="HTTPS"):
        IcsProvider({}, {"url": url}, CHI, http=client)._fetch()
    assert not seen


def test_lan_http_opt_in_allows_only_private_hosts(monkeypatch):
    monkeypatch.setenv("ICS_ALLOW_LAN_HTTP", "1")
    IcsProvider.validate({}, {"url": "http://churchserver.lan/feed.ics"})
    with pytest.raises(ValueError, match="HTTPS"):
        IcsProvider.validate({}, {"url": "http://calendar.test/feed.ics"})
    client, seen = _redirecting_client({"http://churchserver.lan/feed.ics": (200, EMPTY_FEED)})
    assert IcsProvider({}, {"url": "http://churchserver.lan/feed.ics"}, CHI, http=client)._fetch()
    assert seen == ["http://churchserver.lan/feed.ics"]


@pytest.mark.parametrize("target", ["https://127.0.0.1/admin", "https://localhost/x", "https://10.0.0.8/x",
                                    "https://169.254.169.254/latest/meta-data", "https://[::1]/x",
                                    "https://nas.local/x"])
def test_public_feed_cannot_redirect_to_private_addresses(target):
    origin = "https://calendar.test/feed.ics"
    client, seen = _redirecting_client({origin: (302, target), target: (200, EMPTY_FEED)})
    with pytest.raises(CalendarError, match="private or local"):
        IcsProvider({}, {"url": origin}, CHI, http=client)._fetch()
    assert seen == [origin]


def test_private_feed_may_redirect_within_the_network_and_https_downgrade_is_refused(monkeypatch):
    monkeypatch.delenv("ICS_ALLOW_LAN_HTTP", raising=False)
    origin, inner = "https://nas.local/feed.ics", "https://10.0.0.8/real.ics"
    client, seen = _redirecting_client({origin: (302, inner), inner: (200, EMPTY_FEED)})
    assert IcsProvider({}, {"url": origin}, CHI, http=client)._fetch()
    assert seen == [origin, inner]
    public, downgraded = "https://calendar.test/a.ics", "http://calendar.test/a.ics"
    client, seen = _redirecting_client({public: (302, downgraded), downgraded: (200, EMPTY_FEED)})
    with pytest.raises(CalendarError, match="HTTPS"):
        IcsProvider({}, {"url": public}, CHI, http=client)._fetch()
    assert seen == [public]
