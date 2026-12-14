from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import http
from app.calendars.door_time import DoorTimeError, door_window, parse_range
from app.calendars.google_sa import API_BASE, GoogleServiceAccountProvider

CHI = ZoneInfo("America/Chicago")
DAY = date(2027, 2, 6)


def at(h, m=0, day=6, month=2):
    return datetime(2027, month, day, h, m, tzinfo=CHI)


@pytest.mark.parametrize("text, expected", [
    ("5:30 PM - 9:30 PM", (17 * 60 + 30, 21 * 60 + 30)),
    ("6pm-8pm", (18 * 60, 20 * 60)),
    ("6 - 8 p.m.", (18 * 60, 20 * 60)),
    ("6:30 to 8 PM", (18 * 60 + 30, 20 * 60)),
    ("11 - 1 PM", (11 * 60, 13 * 60)),
    ("10am – 12pm", (10 * 60, 12 * 60)),
    ("18:00-20:00", (18 * 60, 20 * 60)),
    ("7 PM", (19 * 60, None)),
    ("after lunch", None),
    ("13 PM", None),
    ("19:00 - 9 PM", (19 * 60, 21 * 60)),
    ("07:00 - 9 PM", (7 * 60, 21 * 60)),
    ("7:00 - 9 PM", (19 * 60, 21 * 60)),
    ("6 PM -", None),
    ("6 PM - 6 PM", None),
])
def test_parse_range(text, expected):
    assert parse_range(text) == expected


def test_plain_and_html_descriptions():
    assert door_window("Dinner\nDoor time: 5:30 PM - 9 PM\nBring a dish", DAY, CHI) == (at(17, 30), at(21))
    assert door_window("Dinner<br><b>Door time:</b> 5:30pm-9pm<br>Bring a dish", DAY, CHI) == (at(17, 30), at(21))
    assert door_window("<div>Door Times: 5:30&nbsp;PM - 9&nbsp;PM</div>", DAY, CHI) == (at(17, 30), at(21))
    assert door_window("door-times: 7pm", DAY, CHI) == (at(19), None)


def test_runs_past_midnight():
    assert door_window("Door time: 10 PM - 1 AM", DAY, CHI) == (at(22), at(1, day=7))


def test_absent_is_none():
    assert door_window(None, DAY, CHI) is None
    assert door_window("Public time: 6-8 PM", DAY, CHI) is None


@pytest.mark.parametrize("line", ["Door time: whenever", "Door time: 6 PM - 8:60 PM", "Door time: 6 PM - 6 PM"])
def test_unreadable_is_an_error_not_a_fallback(line):
    with pytest.raises(DoorTimeError):
        door_window(line, DAY, CHI)


def test_a_skipped_spring_forward_time_is_refused():
    with pytest.raises(DoorTimeError):
        door_window("Door time: 1:30 AM - 2:30 AM", date(2027, 3, 14), CHI)
    assert door_window("Door time: 1 AM - 3:30 AM", date(2027, 3, 14), CHI) == (
        datetime(2027, 3, 14, 1, tzinfo=CHI), datetime(2027, 3, 14, 3, 30, tzinfo=CHI))


def test_attributed_breaks_and_entities_still_separate_lines():
    assert door_window('Setup<br class="x">Door time: 5-7 PM', DAY, CHI) == (at(17), at(19))
    assert door_window('Setup<br title="Arrive > 5 PM">Door time: 6-7 PM', DAY, CHI) == (at(18), at(19))
    assert door_window("Bring a dish.&#10;Door time: 6 PM - 8 PM", DAY, CHI) == (at(18), at(20))
    with pytest.raises(DoorTimeError):
        door_window("Door time: 6 PM &minus; 8 PM", DAY, CHI)
    assert door_window("<ul><li>Setup</li><li>Door time&#58; 5-7 PM</li></ul>", DAY, CHI) == (at(17), at(19))
    with pytest.raises(DoorTimeError):
        door_window('Setup<br class="x">Door time: TBD', DAY, CHI)


@pytest.mark.parametrize("description", [
    "Door time\u200b: 6 PM - 8 PM",
    "Door\u200btime: 6 PM - 8 PM",
])
def test_an_unreadable_mention_fails_closed(description):
    with pytest.raises(DoorTimeError):
        door_window(description, DAY, CHI)


def test_a_newline_inside_an_attribute_does_not_split_the_line():
    assert door_window("<span title='First&#10;Second'>Door time: 6 PM - 8 PM</span>", DAY, CHI) == (at(18), at(20))


def test_comments_are_ignored():
    assert door_window("<!-- Staff's note -->Door time: 6-7 PM", DAY, CHI) == (at(18), at(19))


def test_formatting_inside_the_line_is_read():
    assert door_window("<div>Door time: 5 PM <b>- 7 PM</b></div>", DAY, CHI) == (at(17), at(19))


def test_google_events_carry_the_door_window():
    items = [
        {"id": "a", "summary": "Banquet", "description": "Door time: 5:30 PM - 9 PM",
         "start": {"dateTime": "2027-02-06T16:00:00-06:00"}, "end": {"dateTime": "2027-02-06T22:00:00-06:00"}},
        {"id": "b", "summary": "Hope Lodge", "description": "<b>Door time:</b> 6-8 PM",
         "start": {"date": "2027-02-08"}, "end": {"date": "2027-02-09"}},
        {"id": "d", "summary": "Typo", "description": "Door time: soon",
         "start": {"dateTime": "2027-02-09T11:00:00-06:00"}, "end": {"dateTime": "2027-02-09T12:00:00-06:00"}},
        {"id": "c", "summary": "Plain", "start": {"dateTime": "2027-02-09T09:00:00-06:00"},
         "end": {"dateTime": "2027-02-09T10:00:00-06:00"}},
    ]
    http.set_transport(httpx.MockTransport(
        lambda request: httpx.Response(200, json={"kind": "calendar#events", "items": items})))
    provider = GoogleServiceAccountProvider({"calendar_id": "c_room@group.calendar.google.com"},
                                            {"service_account_json": "{}"}, CHI, token_provider=lambda: "t")
    a, b, d, c = provider.list_events(at(0), at(0, day=10))
    assert d.door_start is None and "could not be read" in d.door_error
    assert (a.door_start, a.door_end) == (at(17, 30), at(21))
    assert b.all_day and (b.door_start, b.door_end) == (at(18, day=8), at(20, day=8))
    assert c.door_start is None and c.door_end is None


def test_sync_fetches_far_enough_back_for_an_overnight_door_time(monkeypatch):
    from datetime import timezone

    from app import calendars, sync_service

    seen = []

    class Provider:
        def list_events(self, start, end):
            seen.append((start, end))
            return []

    monkeypatch.setattr(calendars, "build_provider", lambda src, tz: Provider())
    src = type("Src", (), {"id": 1, "name": "Room", "type": "google_sa"})()
    start = datetime(2027, 2, 7, 0, tzinfo=CHI)
    sync_service.fetch_sources([src], CHI, start, start, {1: (0, 0)})
    # A booking that ended at 9 PM yesterday can still hold the door until 1 AM today.
    assert seen[0][0] <= datetime(2027, 2, 5, 0, tzinfo=CHI).astimezone(timezone.utc)
