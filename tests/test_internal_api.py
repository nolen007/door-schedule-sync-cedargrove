"""The internal JSON API (/internal/v1): enabled only by INTERNAL_API_KEY, its own key header, no lock/unlock."""

from datetime import datetime, timedelta

import pytest

from app import sync_service
from app.db import SessionLocal
from app.models import AdHocWindow, CalendarSource, Door, DoorCalendar

from .conftest import add_door, configure, csrf_from, login
from .fakes import FRONT, GYM
from .test_schedule_sync import CHI, UTC, assigned, grid, hours, sdoor  # noqa: F401 (assigned is a fixture)

KEY = "internal-test-key-0123456789"
AUTH = {"X-Internal-Api-Key": KEY}
NOT_AUTHORIZED = {"detail": "Missing or invalid X-Internal-Api-Key"}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


@pytest.fixture
def api(monkeypatch, request):
    """A configured app with the API enabled and a client that never signed in."""
    monkeypatch.setenv("INTERNAL_API_KEY", KEY)  # before the app is built
    configure(request.getfixturevalue("app"))
    return request.getfixturevalue("client")


@pytest.fixture
def checks(api, monkeypatch):
    """Record the door checks the API asks for."""
    calls = []
    monkeypatch.setattr(sync_service, "check_in_background",
                        lambda trigger, door_ids=None: calls.append((trigger, door_ids)))
    return calls


def new_window(door_id, **kw):
    return {"door_id": door_id, "date": "2030-01-09", "start_time": "09:00", "end_time": "10:30", **kw}


def create(client, door_id, **kw):
    return client.post("/internal/v1/adhoc", json=new_window(door_id, **kw), headers=AUTH)


def stored(window_id) -> AdHocWindow:
    with SessionLocal() as db:
        return db.get(AdHocWindow, window_id)


def utc_naive(delta=timedelta()):
    return datetime.now(UTC).replace(tzinfo=None) + delta


def add_window_row(door_id, start, end, status="pending"):
    with SessionLocal() as db:
        window = AdHocWindow(door_id=door_id, start_time=start, end_time=end, status=status)
        db.add(window)
        db.commit()
        return window.id


ENDPOINTS = [
    ("GET", "/internal/v1/doors"),
    ("GET", "/internal/v1/doors/1/schedule"),
    ("GET", "/internal/v1/adhoc"),
    ("POST", "/internal/v1/adhoc"),
    ("POST", "/internal/v1/adhoc/1/cancel"),
]


@pytest.mark.parametrize("value", [None, "", "   "])
@pytest.mark.parametrize("set_up", [False, True])
def test_disabled_unless_a_key_is_set(monkeypatch, request, value, set_up):
    if value is None:
        monkeypatch.delenv("INTERNAL_API_KEY", raising=False)
    else:
        monkeypatch.setenv("INTERNAL_API_KEY", value)
    app = request.getfixturevalue("app")
    client = request.getfixturevalue("client")
    if set_up:
        configure(app)
    for method, path in ENDPOINTS:
        r = client.request(method, path, headers=AUTH)
        assert r.status_code == 404, (method, path, r.status_code)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
@pytest.mark.parametrize("headers", [{}, {"X-Internal-Api-Key": ""}, {"X-Internal-Api-Key": "wrong"},
                                     {"X-Internal-Api-Key": KEY + "x"}, {"X-Internal-Api-Key": b"\xff\xfe"}])
def test_missing_or_wrong_key_is_401_json(api, method, path, headers):
    r = api.request(method, path, headers=headers)
    assert r.status_code == 401
    assert r.json() == NOT_AUTHORIZED


def test_key_is_checked_before_the_body_and_a_login_does_not_replace_it(api):
    r = api.post("/internal/v1/adhoc", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    login(api)
    assert api.get("/internal/v1/doors").status_code == 401


def test_no_session_or_cookie_is_involved(api):
    r = api.get("/internal/v1/doors", headers=AUTH)
    assert r.status_code == 200 and r.json() == []
    assert "set-cookie" not in r.headers


def test_setup_incomplete_is_json_503(monkeypatch, request):
    monkeypatch.setenv("INTERNAL_API_KEY", KEY)
    client = request.getfixturevalue("client")
    for method, path in ENDPOINTS:
        r = client.request(method, path, headers=AUTH)
        assert r.status_code == 503
        assert r.json() == {"detail": "setup not complete"}


def test_doors_lists_managed_doors_by_id(api):
    gym = add_door(GYM, "Gym", managed=True)
    add_door("a1b2c3d4-0000-4000-8000-0000000000ff", "Shed", managed=False)
    front = add_door(FRONT, "Front Entrance", managed=True, alias="Lobby")
    r = api.get("/internal/v1/doors", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == [
        {"id": gym, "unifi_door_id": GYM, "name": "Gym", "unifi_name": "Gym", "calendar_ids": []},
        {"id": front, "unifi_door_id": FRONT, "name": "Lobby", "unifi_name": "Front Entrance", "calendar_ids": []},
    ]


def test_doors_name_the_google_calendars_that_drive_them(api):
    gym = add_door(GYM, "Gym", managed=True)
    with SessionLocal() as db:
        def source(name, type_, calendar_id, enabled=True):
            row = CalendarSource(name=name, type=type_, config={"calendar_id": calendar_id}, enabled=enabled)
            db.add(row)
            db.flush()
            return row.id
        db.add_all([
            DoorCalendar(door_id=gym, calendar_id=source("Gym door", "google_sa", " gym@resource.calendar.google.com ")),
            # Filtered, disabled and non-Google links cannot be booked reliably.
            DoorCalendar(door_id=gym, calendar_id=source("Main", "google_sa", "main@group.calendar.google.com"), filter_text="gym"),
            DoorCalendar(door_id=gym, calendar_id=source("Old", "google_sa", "old@resource.calendar.google.com", enabled=False)),
            DoorCalendar(door_id=gym, calendar_id=source("Feed", "ics", "x")),
        ])
        db.commit()
    body = api.get("/internal/v1/doors", headers=AUTH).json()
    assert body[0]["calendar_ids"] == ["gym@resource.calendar.google.com"]


def test_door_schedule(api):
    door_id = add_door(FRONT, "Front Entrance", managed=True, baseline=hours("09:00:00", "12:30:00"))
    r = api.get(f"/internal/v1/doors/{door_id}/schedule", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert list(body["baseline"]) == DAYS
    assert body == {
        "door_id": door_id, "unifi_door_id": FRONT, "name": "Front Entrance",
        "baseline": {d: hours("09:00:00", "12:30:00").get(d, []) for d in DAYS},
        "last_pushed_week": None, "last_sync_ok": None, "last_verified_push_at": None,
    }
    week = {d: [] for d in DAYS}
    with SessionLocal() as db:
        door = db.get(Door, door_id)
        door.last_pushed_week, door.last_sync_ok = week, True
        door.last_verified_push_at = datetime(2030, 1, 9, 16, 0, 5)
        db.commit()
    body = api.get(f"/internal/v1/doors/{door_id}/schedule", headers=AUTH).json()
    assert (body["last_pushed_week"], body["last_sync_ok"], body["last_verified_push_at"]) == (
        week, True, "2030-01-09T16:00:05Z")


def test_door_schedule_404(api):
    unmanaged = add_door(FRONT, "Front Entrance", managed=False)
    for door_id in (unmanaged, 999):
        r = api.get(f"/internal/v1/doors/{door_id}/schedule", headers=AUTH)
        assert r.status_code == 404 and r.json() == {"detail": "Door not found"}


@pytest.mark.parametrize(("body", "start_utc", "end_utc"), [
    ({"date": "2030-01-09", "start_time": "09:00", "end_time": "10:30"},   # CST, UTC-6
     datetime(2030, 1, 9, 15, 0), datetime(2030, 1, 9, 16, 30)),
    ({"date": "2030-07-10", "start_time": "09:00", "end_time": "10:30"},   # CDT, UTC-5
     datetime(2030, 7, 10, 14, 0), datetime(2030, 7, 10, 15, 30)),
    ({"date": "2030-01-09", "start_time": "22:00", "end_time": "01:00"},   # overnight
     datetime(2030, 1, 10, 4, 0), datetime(2030, 1, 10, 7, 0)),
])
def test_create_stores_utc_and_answers_in_local_time(api, checks, body, start_utc, end_utc):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    r = create(api, door_id, **body, label="Delivery", created_by="scheduler-bot")
    assert r.status_code == 201, r.text
    created = r.json()
    window = stored(created["id"])
    assert (window.door_id, window.start_time, window.end_time) == (door_id, start_utc, end_utc)
    assert (window.label, window.created_by, window.status) == ("Delivery", "scheduler-bot", "pending")
    assert created == {"id": window.id, "door_id": door_id, **body, "label": "Delivery", "status": "pending",
                       "created_by": "scheduler-bot", "created_at": window.created_at.isoformat() + "Z"}
    assert api.get("/internal/v1/adhoc", headers=AUTH).json() == [created]
    assert checks == [("adhoc", [door_id])]


@pytest.mark.parametrize(("sent", "saved"), [
    (None, None), ("", None), ("   ", None), ("  Choir  ", "Choir"), ("x" * 250, "x" * 200),
])
def test_label_and_created_by_are_cleaned(api, checks, sent, saved):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    r = create(api, door_id, label=sent, created_by=sent)
    assert r.status_code == 201
    window = stored(r.json()["id"])
    assert (window.label, window.created_by) == (saved, saved)


def test_list_shows_only_live_windows_in_start_order(api):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    hour = timedelta(hours=1)
    later = add_window_row(door_id, utc_naive(2 * hour), utc_naive(3 * hour))
    running = add_window_row(door_id, utc_naive(-hour), utc_naive(hour), status="applied")
    add_window_row(door_id, utc_naive(-3 * hour), utc_naive(-2 * hour))              # ended
    add_window_row(door_id, utc_naive(hour), utc_naive(2 * hour), status="cancelled")
    add_window_row(door_id, utc_naive(hour), utc_naive(2 * hour), status="reverted")
    r = api.get("/internal/v1/adhoc", headers=AUTH)
    assert r.status_code == 200
    assert [w["id"] for w in r.json()] == [running, later]


def test_cancel_and_cancel_again(api, checks):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    created = create(api, door_id).json()
    checks.clear()
    r = api.post(f"/internal/v1/adhoc/{created['id']}/cancel", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {**created, "status": "cancelled"}
    assert stored(created["id"]).status == "cancelled"
    assert checks == [("adhoc-cancel", [door_id])]
    again = api.post(f"/internal/v1/adhoc/{created['id']}/cancel", headers=AUTH)
    assert again.status_code == 200 and again.json() == r.json()
    assert len(checks) == 1
    assert api.get("/internal/v1/adhoc", headers=AUTH).json() == []


def test_cancel_leaves_a_finished_window_alone(api, checks):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    window_id = add_window_row(door_id, utc_naive(timedelta(hours=-2)), utc_naive(timedelta(hours=-1)),
                               status="reverted")
    r = api.post(f"/internal/v1/adhoc/{window_id}/cancel", headers=AUTH)
    assert r.status_code == 200 and r.json()["status"] == "reverted"
    assert stored(window_id).status == "reverted" and checks == []


def test_cancel_404(api, checks):
    r = api.post("/internal/v1/adhoc/999/cancel", headers=AUTH)
    assert r.status_code == 404 and r.json() == {"detail": "Window not found"}
    assert checks == []


def test_create_404_and_409(api, checks):
    unmanaged = add_door(FRONT, "Front Entrance", managed=False)
    r = create(api, 999)
    assert r.status_code == 404 and r.json() == {"detail": "Door not found"}
    r = create(api, unmanaged)
    assert r.status_code == 409 and r.json() == {"detail": "Door is not managed by this app"}
    with SessionLocal() as db:
        assert db.query(AdHocWindow).count() == 0
    assert checks == []


@pytest.mark.parametrize(("change", "detail"), [
    ({"date": "tomorrow"}, "Enter a date and start/end times."),
    ({"start_time": "25:00"}, "Enter a date and start/end times."),
    ({"end_time": "09:00"}, "Start and end times must differ."),
    ({"date": "2030-03-10", "start_time": "02:30", "end_time": "04:00"},
     "A time falls in the spring-forward gap. Choose a time outside the gap."),
    ({"date": "2030-11-03", "start_time": "01:30", "end_time": "04:00"},
     "A time falls in the repeated fall-back hour. Choose an unambiguous time."),
    ({"date": "9999-12-31", "start_time": "22:00", "end_time": "01:00"}, "That date is out of range."),
])
def test_create_422_on_bad_times(api, checks, change, detail):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    r = create(api, door_id, **change)
    assert r.status_code == 422 and r.json() == {"detail": detail}
    assert checks == []


@pytest.mark.parametrize("kwargs", [
    {},
    {"json": {}},
    {"json": []},
    {"json": new_window("front")},
    {"json": new_window(2**70)},
    {"json": new_window(1, label=5)},
    {"content": b"{not json", "headers": {"Content-Type": "application/json"}},
    {"content": b"\xff\xfe\xfd", "headers": {"Content-Type": "application/json"}},
    {"data": {"door_id": "1"}},
])
def test_unusable_bodies_get_a_json_error_with_a_text_detail(api, checks, kwargs):
    headers = {**AUTH, **kwargs.pop("headers", {})}
    r = api.post("/internal/v1/adhoc", headers=headers, **kwargs)
    assert r.status_code in (400, 422), r.text
    assert isinstance(r.json()["detail"], str) and r.json()["detail"]
    assert checks == []


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/internal/v1/doors/abc/schedule"),
    ("GET", f"/internal/v1/doors/{2**70}/schedule"),
    ("POST", f"/internal/v1/adhoc/{2**70}/cancel"),
])
def test_bad_ids_are_422_json(api, method, path):
    r = api.request(method, path, headers=AUTH)
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)


def test_there_is_no_lock_or_unlock_request(api):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    for action in ("lock", "unlock"):
        r = api.post(f"/internal/v1/doors/{door_id}/{action}", headers=AUTH)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_window_goes_through_the_normal_pipeline(api, assigned):  # noqa: F811
    door_id = sdoor()
    now = datetime.now(CHI)
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=40)
    if start.date() != end.date():
        pytest.skip("window would cross midnight")
    day = DAYS[now.weekday()]
    r = create(api, door_id, date=start.date().isoformat(), start_time=start.strftime("%H:%M"),
               end_time=end.strftime("%H:%M"))
    assert r.status_code == 201, r.text
    slots = grid(assigned, day=day)
    assert slots and slots[0]["start_time"] == start.strftime("%H:%M:00")
    assert assigned.unlocked(FRONT)
    assert api.post(f"/internal/v1/adhoc/{r.json()['id']}/cancel", headers=AUTH).status_code == 200
    assert grid(assigned, day=day) == [] and not assigned.unlocked(FRONT)


def test_posts_over_plain_http_work_here_but_html_forms_are_still_refused(api, checks, monkeypatch):
    monkeypatch.delenv("ALLOW_PLAIN_HTTP")
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    assert create(api, door_id).status_code == 201
    r = api.post("/login", data={"username": "admin", "password": "x"})
    assert r.status_code == 403 and r.text.startswith("Refused")


def test_html_routes_and_webhook_are_unaffected(api, checks):
    door_id = add_door(FRONT, "Front Entrance", managed=True)
    # The key is no substitute for signing in, and the webhook still wants its own token.
    r = api.get("/adhoc", headers=AUTH)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert api.post("/webhooks/google-calendar", headers=AUTH).status_code == 403
    login(api)
    form = {"door_id": str(door_id), "date": "2030-01-09", "start_time": "09:00", "end_time": "10:00",
            "label": "  From the page "}
    r = api.post("/adhoc", data=form, headers=AUTH)
    assert r.status_code == 403 and "CSRF" in r.text
    token = csrf_from(api.get("/adhoc").text)
    r = api.post("/adhoc", data={**form, "csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/adhoc"
    listed = api.get("/internal/v1/adhoc", headers=AUTH).json()
    assert [(w["label"], w["created_by"], w["start_time"]) for w in listed] == [("From the page", "admin", "09:00")]
    r = api.post(f"/adhoc/{listed[0]['id']}/cancel", data={"csrf_token": token})
    assert r.status_code == 303 and stored(listed[0]["id"]).status == "cancelled"
    assert checks == [("adhoc", [door_id]), ("adhoc-cancel", [door_id])]
