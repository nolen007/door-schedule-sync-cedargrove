import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import http
from app.calendars.base import CalendarError
from app.calendars.google_sa import API_BASE, GoogleServiceAccountProvider

CHI = ZoneInfo("America/Chicago")
START = datetime(2026, 12, 2, tzinfo=CHI)
END = datetime(2026, 12, 9, tzinfo=CHI)
EVENTS_URL = f"{API_BASE}/calendars/c_room%40group.calendar.google.com/events"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEfake+body/0=\n-----END PRIVATE KEY-----\n"


def service_key(**over):
    return {"type": "service_account", "client_email": "a@b", "private_key": PEM,
            "token_uri": "https://oauth2.googleapis.com/token", **over}


def provider():
    return GoogleServiceAccountProvider(
        {"calendar_id": "c_room@group.calendar.google.com"},
        {"service_account_json": "{}"},
        CHI,
        token_provider=lambda: "fake-token",
    )


def test_follows_next_page_token_and_skips_cancelled():
    pages = {
        None: {"items": [
            {"id": "1", "summary": "One", "start": {"dateTime": "2026-12-03T18:00:00-06:00"},
             "end": {"dateTime": "2026-12-03T19:00:00-06:00"}},
            {"id": "2", "status": "cancelled", "start": {"dateTime": "2026-12-03T20:00:00-06:00"},
             "end": {"dateTime": "2026-12-03T21:00:00-06:00"}},
        ], "nextPageToken": "p2"},
        "p2": {"items": [
            {"id": "3", "summary": "Three", "location": "Gym", "start": {"date": "2026-12-05"},
             "end": {"date": "2026-12-06"}},
        ], "nextPageToken": "p3"},
        "p3": {"items": [
            {"id": "4", "summary": "Four", "start": {"dateTime": "2026-12-07T09:00:00Z"},
             "end": {"dateTime": "2026-12-07T10:00:00Z"}},
        ]},
    }
    seen_tokens = []

    def handler(request: httpx.Request):
        assert str(request.url.copy_with(query=None)) == EVENTS_URL
        assert request.headers["authorization"] == "Bearer fake-token"
        token = request.url.params.get("pageToken")
        seen_tokens.append(token)
        assert request.url.params["singleEvents"] == "true"
        return httpx.Response(200, json={"kind": "calendar#events", **pages[token]})

    http.set_transport(httpx.MockTransport(handler))
    events = provider().list_events(START, END)
    assert seen_tokens == [None, "p2", "p3"]
    assert [e.id for e in events] == ["1", "3", "4"]
    assert events[1].all_day and events[1].location == "Gym"
    assert events[2].start.hour == 9


def test_not_found_message_mentions_sharing():
    http.set_transport(httpx.MockTransport(lambda r: httpx.Response(404, json={})))
    with pytest.raises(CalendarError, match="shared"):
        provider().list_events(START, END)


def test_tentative_events_and_declined_calendar_responses_are_excluded():
    event = {"start": {"dateTime": "2026-12-03T18:00:00Z"}, "end": {"dateTime": "2026-12-03T19:00:00Z"}}
    items = [
        {**event, "id": "tentative-event", "status": "tentative"},
        {**event, "id": "declined-self", "attendees": [{"self": True, "responseStatus": "declined"}]},
        {**event, "id": "tentative-self", "attendees": [{"self": True, "responseStatus": "tentative"}]},
        {**event, "id": "declined-resource", "attendees": [
            {"email": "C_ROOM@group.calendar.google.com", "responseStatus": "declined"},
        ]},
        {**event, "id": "accepted", "attendees": [
            {"email": "other-room@example.org", "resource": True, "responseStatus": "declined"},
            {"self": True, "responseStatus": "accepted"},
        ]},
    ]
    http.set_transport(httpx.MockTransport(
        lambda r: httpx.Response(200, json={"kind": "calendar#events", "items": items})
    ))
    assert [event.id for event in provider().list_events(START, END)] == ["accepted"]


def test_validation_requires_service_account_json():
    with pytest.raises(ValueError):
        GoogleServiceAccountProvider.validate({"calendar_id": "x"}, {"service_account_json": "not json"})
    with pytest.raises(ValueError):
        GoogleServiceAccountProvider.validate({"calendar_id": "x"}, {"service_account_json": json.dumps({"a": 1})})
    GoogleServiceAccountProvider.validate(
        {"calendar_id": "x"},
        {"service_account_json": json.dumps(service_key())},
    )


def test_bad_key_is_a_calendar_error_not_a_crash():
    p = GoogleServiceAccountProvider({"calendar_id": "x"}, {"service_account_json": "{}"}, CHI)
    with pytest.raises(CalendarError):
        p.list_events(START, END)


@pytest.mark.parametrize("body", [
    {"kind": "calendar#calendar"},
    {"kind": "calendar#events"},
    {"kind": "calendar#events", "nextPageToken": None},
    {"kind": "calendar#events", "items": None},
    {"kind": "calendar#events", "items": {}},
    {"kind": "calendar#events", "items": [
        {"id": "good", "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}},
        {"id": "bad", "start": {"date": "2026-12-04"}},
    ]},
])
def test_invalid_events_response_fails_as_a_whole(body):
    http.set_transport(httpx.MockTransport(lambda request: httpx.Response(200, json=body)))
    with pytest.raises(CalendarError, match="invalid events response|malformed event"):
        provider().list_events(START, END)


@pytest.mark.parametrize("token_uri", [["https://oauth2.googleapis.com/token"], {"a": 1}, 5])
def test_non_string_token_uri_is_a_validation_error(token_uri):
    with pytest.raises(ValueError, match="token endpoint"):
        GoogleServiceAccountProvider.validate({"calendar_id": "x"}, {"service_account_json": json.dumps(
            service_key(token_uri=token_uri))})


@pytest.mark.parametrize("private_key", [
    PEM,
    PEM.replace("PRIVATE KEY", "RSA PRIVATE KEY"),
])
def test_pem_private_keys_are_accepted(private_key):
    GoogleServiceAccountProvider.validate_key(service_key(private_key=private_key))


@pytest.mark.parametrize("private_key", [
    "", "   ", "k", "garbage", None, 5, ["x"],
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----\nMIIEfake\n",
    "-----BEGIN PRIVATE KEY----------END PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----\n<paste here>\n-----END PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----\nMIIEfake\n-----END RSA PRIVATE KEY-----",
    "-----BEGIN PUBLIC KEY-----\nMIIEfake\n-----END PUBLIC KEY-----",
])
def test_non_pem_private_keys_are_rejected(private_key):
    with pytest.raises(ValueError, match="PEM private key"):
        GoogleServiceAccountProvider.validate_key(service_key(private_key=private_key))


def test_empty_items_list_is_a_real_empty_calendar():
    http.set_transport(httpx.MockTransport(lambda request: httpx.Response(
        200, json={"kind": "calendar#events", "items": []})))
    assert provider().list_events(START, END) == []


def test_list_resources_uses_directory_scope_and_pages():
    from app.calendars.google_sa import DIRECTORY_BASE
    used = []

    def handler(request: httpx.Request):
        assert str(request.url.copy_with(query=None)) == f"{DIRECTORY_BASE}/customer/my_customer/resources/calendars"
        if not request.url.params.get("pageToken"):
            return httpx.Response(200, json={"items": [{"resourceEmail": "b@r", "resourceName": "Zed"}],
                                             "nextPageToken": "n"})
        return httpx.Response(200, json={"items": [{"resourceEmail": "a@r", "resourceName": "Alpha", "capacity": 4},
                                                   {"resourceName": "no email"}]})

    http.set_transport(httpx.MockTransport(handler))
    p = GoogleServiceAccountProvider({}, {}, CHI, token_provider=lambda: used.append("cal") or "t",
                                     directory_token_provider=lambda: used.append("dir") or "t")
    found = p.list_resources()
    assert [r["name"] for r in found] == ["Alpha", "Zed"] and found[0]["capacity"] == 4
    assert set(used) == {"dir"}  # the directory scope is never requested for plain calendar reads


def test_resource_listing_denied_explains_what_to_fix():
    http.set_transport(httpx.MockTransport(lambda r: httpx.Response(403, json={"error": {"message": "Not Authorized"}})))
    with pytest.raises(CalendarError) as err:
        provider().list_resources()
    assert "403" in str(err.value) and "super admin" in str(err.value) and "directory scope" in str(err.value)


def test_calendar_list():
    http.set_transport(httpx.MockTransport(lambda r: httpx.Response(200, json={"items": [
        {"id": "a@x", "summary": "A"}, {"id": "b@x", "summary": "B", "summaryOverride": "Mine"}, {"summary": "bad"}]})))
    assert provider().list_calendars() == [{"id": "a@x", "name": "A"}, {"id": "b@x", "name": "Mine"}]


def test_token_error_messages_name_the_fix_without_secrets():
    from app.calendars.google_sa import DIRECTORY_SCOPES, SCOPES, token_error_message
    exc = Exception("unauthorized_client", {"error": "unauthorized_client"})
    msg = token_error_message(exc, SCOPES, "admin@x.org", "123")
    assert "client ID 123" in msg and "calendar.readonly" in msg and "Domain-wide delegation" in msg
    assert "directory scope" in token_error_message(exc, DIRECTORY_SCOPES, "", "123")
    assert "admin@x.org" in token_error_message(Exception("invalid_grant"), SCOPES, "admin@x.org", "")
