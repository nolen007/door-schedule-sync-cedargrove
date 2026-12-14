from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import http
from app.calendars.door_time import door_window, parse_range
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


def test_absent_or_unreadable_is_none():
    assert door_window(None, DAY, CHI) is None
    assert door_window("Public time: 6-8 PM", DAY, CHI) is None
    assert door_window("Door time: whenever", DAY, CHI) is None


def test_google_events_carry_the_door_window():
    items = [
        {"id": "a", "summary": "Banquet", "description": "Door time: 5:30 PM - 9 PM",
         "start": {"dateTime": "2027-02-06T16:00:00-06:00"}, "end": {"dateTime": "2027-02-06T22:00:00-06:00"}},
        {"id": "b", "summary": "Hope Lodge", "description": "<b>Door time:</b> 6-8 PM",
         "start": {"date": "2027-02-08"}, "end": {"date": "2027-02-09"}},
        {"id": "c", "summary": "Plain", "start": {"dateTime": "2027-02-09T09:00:00-06:00"},
         "end": {"dateTime": "2027-02-09T10:00:00-06:00"}},
    ]
    http.set_transport(httpx.MockTransport(
        lambda request: httpx.Response(200, json={"kind": "calendar#events", "items": items})))
    provider = GoogleServiceAccountProvider({"calendar_id": "c_room@group.calendar.google.com"},
                                            {"service_account_json": "{}"}, CHI, token_provider=lambda: "t")
    a, b, c = provider.list_events(at(0), at(0, day=10))
    assert (a.door_start, a.door_end) == (at(17, 30), at(21))
    assert b.all_day and (b.door_start, b.door_end) == (at(18, day=8), at(20, day=8))
    assert c.door_start is None and c.door_end is None
