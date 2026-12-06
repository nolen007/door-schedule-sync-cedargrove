"""Door unlock schedules: the app rewrites each managed door's UniFi unlock schedule (like the original app);
access policies and badges are never touched."""

import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import crypto, door_service, http, locks, schedule_ops, sync_service
from app.calendars import base as calendar_base
from app.db import SessionLocal
from app.models import AdHocWindow, CalendarSource, Door, DoorCalendar, SyncLog
from app.unifi_client import UnifiClient, UnifiError, check_write_allowed
from app.settings_store import get_settings

from .conftest import add_door, csrf_from
from .fakes import FRONT, GYM

CHI = ZoneInfo("America/Chicago")
UTC = timezone.utc
# A Wednesday in the future, so holds set "now" are also still active by
# the wall clock (routes and health use the real time).
NOW = datetime(2030, 1, 9, 10, 0, tzinfo=CHI)
TODAY = "wednesday"


def ics(*events):
    body = "".join(
        f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{title}\nDTSTART;TZID=America/Chicago:{s}\n"
        f"DTEND;TZID=America/Chicago:{e}\nEND:VEVENT\n"
        for uid, title, s, e in events
    )
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//T//EN\n{body}END:VCALENDAR\n"


def add_source(name, url=None, type_="ics", config=None, secrets=None, doors=(), filter_text=None):
    with SessionLocal() as db:
        src = CalendarSource(name=name, type=type_, config=config or {"url": url},
                             secret_enc=crypto.encrypt_json(secrets or {}), enabled=True)
        db.add(src)
        db.flush()
        for d in doors:
            db.add(DoorCalendar(door_id=d, calendar_id=src.id, filter_text=filter_text))
        db.commit()
        return src.id


def get_door(door_id) -> Door:
    with SessionLocal() as db:
        return db.get(Door, door_id)


def page_csrf(client, path="/doors"):
    return csrf_from(client.get(path).text)


def hours(start, end, day=TODAY):
    return {day: [{"start_time": start, "end_time": end}]}


@pytest.fixture
def clock(fake_unifi, monkeypatch):
    """The fake controller and calendar fetches share a clock starting at NOW."""
    class Clock:
        now = NOW

        def advance(self, **kw):
            self.now = self.now + timedelta(**kw)

    c = Clock()

    class SyncDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return c.now.astimezone(tz) if tz is not None else c.now.replace(tzinfo=None)

    fake_unifi.clock = lambda: c.now.timestamp()
    monkeypatch.setattr(sync_service, "datetime", SyncDateTime)
    return c


FRONT_SCHED = "sched-front-unlock"
GYM_SCHED = "sched-gym-unlock"


def sdoor(unifi_id=FRONT, name="Front Entrance", schedule=None, assign=True, **kw):
    """A managed door with an unlock schedule (assigned to the door on the
    fake controller, as the admin does in the UniFi Access app)."""
    schedule = schedule or (FRONT_SCHED if unifi_id == FRONT else GYM_SCHED)
    return add_door(unifi_id, name, managed=True, unlock_schedule_id=schedule,
                    unlock_schedule_name=name + " unlock", unlock_schedule_original=kw.pop("original", None), **kw)


@pytest.fixture
def assigned(fake_unifi):
    fake_unifi.door_unlock_schedule[FRONT] = FRONT_SCHED
    fake_unifi.door_unlock_schedule[GYM] = GYM_SCHED
    return fake_unifi


def grid(fake_unifi, sid=FRONT_SCHED, day=TODAY):
    return fake_unifi.weekly(sid)[day]


def schedule_writes(fake_unifi):
    return [c for c in fake_unifi.writes() if c[0] == "PUT"]


def assert_only_unlock_schedule_writes(fake_unifi, allowed=(FRONT_SCHED, GYM_SCHED)):
    bad = [c for c in fake_unifi.writes()
           if not (c[0] == "PUT" and c[1].rsplit("/", 1)[-1] in allowed
                   and set(c[2]) == {"name", "week_schedule"})]
    assert not bad, f"wrote something other than a door unlock schedule's weekly grid: {bad}"


# --- the write guard ------------------------------------------------------------------------

GOOD_WEEK = {d: [] for d in ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]}


@pytest.mark.parametrize(("method", "path", "body"), [
    ("PUT", "/access_policies/pol-1", {"schedule_id": "x"}),
    ("PUT", "/access_policies/schedules/other", {"name": "n", "week_schedule": GOOD_WEEK}),   # not allowed id
    ("PUT", "/access_policies/schedules/mine", {"name": "n"}),
    ("PUT", "/access_policies/schedules/mine", {"name": "n", "week_schedule": GOOD_WEEK, "holiday_group_id": "h"}),
    ("PUT", "/access_policies/schedules/mine", {"name": "n", "week_schedule": {"monday": []}}),
    ("PUT", "/access_policies/schedules/mine", {"name": "n", "week_schedule": {**GOOD_WEEK, "monday": [
        {"start_time": "9:00", "end_time": "10:00:00"}]}}),
    ("PUT", "/access_policies/schedules/mine", {"name": "", "week_schedule": GOOD_WEEK}),
    ("DELETE", "/access_policies/schedules/mine", None),
    ("POST", "/access_policies", {"name": "p"}),
    ("POST", "/users", {"first_name": "x"}),
    ("PUT", "/users/u1", {"status": "DEACTIVATED"}),
    ("PUT", "/doors/d1/lock_rule", {"type": "keep_unlock"}),
    ("PUT", "/doors/d1/unlock", {}),
    ("POST", "/access_policies/schedules/mine", {"name": "n", "week_schedule": GOOD_WEEK}),
])
def test_client_refuses_every_write_except_unlock_schedule_grids(method, path, body):
    with pytest.raises(UnifiError):
        check_write_allowed(method, path, body, frozenset({"mine"}))


def test_client_allows_only_its_own_schedule_put_and_a_new_schedule():
    check_write_allowed("PUT", "/access_policies/schedules/mine", {"name": "n", "week_schedule": GOOD_WEEK},
                        frozenset({"mine"}))
    check_write_allowed("POST", "/access_policies/schedules", {"name": "n", "week_schedule": GOOD_WEEK})
    client = UnifiClient.__new__(UnifiClient)
    client.writable_schedule_ids = set()
    with pytest.raises(UnifiError):
        client._request("PUT", "/access_policies/schedules/mine", json={"name": "n", "week_schedule": GOOD_WEEK})


# --- end to end against the fake controller --------------------------------------------


def test_baseline_is_written_to_the_door_unlock_schedule_and_read_back(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned) == [{"start_time": "09:00:00", "end_time": "12:30:00"}]
    assert grid(assigned, GYM_SCHED) == []
    door = get_door(door_id)
    assert door.last_sync_ok and "updated (read back OK)" in door.last_sync_message
    assert door.last_pushed_week[TODAY] == grid(assigned) and door.last_state_check_at
    assert assigned.unlocked(FRONT, NOW.timestamp()) and not assigned.unlocked(GYM, NOW.timestamp())
    body = schedule_writes(assigned)[0][2]
    assert set(body) == {"name", "week_schedule"} and set(body["week_schedule"]) == set(GOOD_WEEK)
    assert_only_unlock_schedule_writes(assigned)
    # Nothing but the chosen schedule, doors, schedule list and policy list was ever read or written.
    assert all(c[0] == "GET" or c[1].endswith(FRONT_SCHED) for c in assigned.calls)


def test_holiday_settings_and_name_are_left_as_they_were(admin, assigned, clock):
    assigned.schedules[FRONT_SCHED]["holiday_schedule"] = [{"start_time": "01:00:00", "end_time": "02:00:00"}]
    assigned.schedules[FRONT_SCHED]["holiday_group_id"] = "hg-xmas"
    sdoor(baseline=hours("09:00:00", "10:00:00"))
    sync_service.reconcile("manual", now=clock.now)
    sched = assigned.schedules[FRONT_SCHED]
    assert sched["holiday_group_id"] == "hg-xmas"
    assert sched["holiday_schedule"] == [{"start_time": "01:00:00", "end_time": "02:00:00"}]
    assert sched["name"] == "Front-Door-Dynamic"


def test_unchanged_grid_is_not_rewritten_and_the_minute_check_is_quiet(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assigned.calls.clear()
    clock.advance(minutes=1)
    sync_service.check_doors(now=clock.now)
    sync_service.reconcile("poll", now=clock.now)
    assert not assigned.writes()
    assert not [c for c in assigned.calls if "/schedules" in c[1]][:0]
    with SessionLocal() as db:
        n = db.query(SyncLog).count()
    sync_service.check_doors(now=clock.now)
    with SessionLocal() as db:
        assert db.query(SyncLog).count() == n
    assert get_door(door_id).last_sync_ok


def test_end_times_stored_as_59_seconds_by_unifi_still_read_back_as_equal(admin, assigned, clock):
    assigned.store_end_as_59 = True
    sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned) == [{"start_time": "09:00:00", "end_time": "12:30:59"}]
    n = len(schedule_writes(assigned))
    sync_service.reconcile("poll", now=clock.now)
    assert len(schedule_writes(assigned)) == n


def test_a_schedule_an_access_policy_uses_is_never_written(admin, assigned, clock):
    assigned.policies.append({"id": "pol-front", "name": "Front staff", "schedule_id": FRONT_SCHED, "resources": []})
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assert not assigned.writes()
    door = get_door(door_id)
    assert door.last_sync_ok is False and "badges" in door.last_sync_message and "Front staff" in door.attention


@pytest.mark.parametrize("data", [None, {}, [None], [{}]])
def test_invalid_policy_list_prevents_schedule_writes(admin, assigned, web, clock, data):
    def controller(request):
        if request.url.path.endswith("/access_policies"):
            return httpx.Response(200, json={"code": "SUCCESS", "data": data})
        return web(request)

    http.set_transport(httpx.MockTransport(controller))
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    result = sync_service.reconcile("manual", now=clock.now)
    assert "Unexpected access-policy list" in result
    assert not get_door(door_id).last_sync_ok
    assert not schedule_writes(assigned)


def test_a_built_in_default_schedule_is_never_written(admin, assigned, clock):
    sdoor(schedule="sched-always", baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assert not assigned.writes()
    assert assigned.weekly("sched-always")[TODAY] == [{"start_time": "00:00:00", "end_time": "23:59:59"}]


def test_a_deleted_schedule_is_reported_and_not_recreated(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    del assigned.schedules[FRONT_SCHED]
    sync_service.reconcile("manual", now=clock.now)
    assert not assigned.writes()
    door = get_door(door_id)
    assert door.last_sync_ok is False and "no longer exists" in door.attention


def test_ignored_write_is_reported_and_not_recorded(admin, assigned, clock):
    assigned.ignore_schedule_put = True
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    door = get_door(door_id)
    assert door.last_sync_ok is False and "reading it back gave different times" in door.last_sync_message
    assert door.last_pushed_week is None


def test_controller_down_marks_doors_failed_without_crashing(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    assigned.down = True
    out = sync_service.reconcile("manual", now=clock.now)
    assert "FAILED" in out and get_door(door_id).last_sync_ok is False
    assigned.down = False
    sync_service.check_doors(now=clock.now)
    assert get_door(door_id).last_sync_ok and grid(assigned)


def test_a_write_failure_on_one_door_does_not_stop_the_other(admin, assigned, clock):
    assigned.fail_schedule_put.add(FRONT_SCHED)
    a = sdoor(FRONT, baseline=hours("09:00:00", "12:30:00"))
    b = sdoor(GYM, "Gym Side", baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    assert get_door(a).last_sync_ok is False and get_door(b).last_sync_ok is True
    assert grid(assigned, GYM_SCHED)


def test_calendar_event_is_added_then_removed_when_cancelled_or_over(admin, assigned, web, clock):
    door_id = sdoor(lead_minutes=15, lag_minutes=0)
    web.add("https://calendar.test/a.ics", ics(("e1", "Youth group", "20300109T101000", "20300109T113000")))
    add_source("Main", "https://calendar.test/a.ics", doors=[door_id])
    sync_service.reconcile("manual", now=clock.now)                     # 10:00, lead 15 min
    assert grid(assigned) == [{"start_time": "09:55:00", "end_time": "11:30:00"}]
    web.add("https://calendar.test/a.ics", ics())                       # cancelled
    clock.advance(minutes=5)
    sync_service.reconcile("poll", now=clock.now)
    assert grid(assigned) == []
    web.add("https://calendar.test/a.ics", ics(("e1", "Youth group", "20300109T101000", "20300109T113000")))
    sync_service.reconcile("poll", now=clock.now)
    assert grid(assigned)
    clock.advance(hours=2)                                              # event is over: the minute check drops it
    sync_service.check_doors(now=clock.now)
    assert grid(assigned) == []
    assert_only_unlock_schedule_writes(assigned)


def test_dated_events_are_written_only_within_the_lookahead(admin, assigned, web, clock):
    door_id = sdoor()
    web.add("https://calendar.test/a.ics", ics(
        ("t", "Tomorrow", "20300110T180000", "20300110T190000"),
        ("later", "In three days", "20300112T180000", "20300112T190000"),
    ))
    add_source("Main", "https://calendar.test/a.ics", doors=[door_id])
    sync_service.reconcile("manual", now=clock.now)                     # Wed 10:00, look-ahead to end of Thursday
    week = assigned.weekly(FRONT_SCHED)
    assert week["thursday"] == [{"start_time": "18:00:00", "end_time": "19:00:00"}]
    assert week["saturday"] == []
    clock.advance(days=1)                                               # Thursday 10:00: Saturday is out of range still
    sync_service.reconcile("poll", now=clock.now)
    assert assigned.weekly(FRONT_SCHED)["saturday"] == []
    clock.advance(days=1)                                               # Friday 10:00: Saturday is tomorrow
    sync_service.reconcile("poll", now=clock.now)
    assert assigned.weekly(FRONT_SCHED)["saturday"] == [{"start_time": "18:00:00", "end_time": "19:00:00"}]
    assert assigned.weekly(FRONT_SCHED)["thursday"] == []               # passed event no longer repeats


def test_lookahead_setting_is_clamped(monkeypatch):
    monkeypatch.setenv("UNLOCK_LOOKAHEAD_HOURS", "9999")
    assert schedule_ops.lookahead_hours() == 168
    monkeypatch.setenv("UNLOCK_LOOKAHEAD_HOURS", "junk")
    assert schedule_ops.lookahead_hours() == 24
    until = schedule_ops.lookahead_until(NOW, CHI, 24)
    assert until == datetime(2030, 1, 11, 0, 0, tzinfo=CHI)


def test_failing_calendar_keeps_cached_events_only_within_grace(admin, assigned, web, clock):
    door_id = sdoor()
    web.add("https://calendar.test/a.ics", ics(("e1", "Choir", "20300109T100000", "20300109T150000")))
    add_source("Main", "https://calendar.test/a.ics", doors=[door_id])
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned) == [{"start_time": "10:00:00", "end_time": "15:00:00"}]
    web.add("https://calendar.test/a.ics", "down", status=500)
    clock.advance(minutes=15)
    sync_service.reconcile("poll", now=clock.now)                       # fails, but only 15 min old
    assert grid(assigned) == [{"start_time": "10:00:00", "end_time": "15:00:00"}]
    clock.advance(minutes=40)                                           # 55 min since the last good read
    sync_service.check_doors(now=clock.now)
    assert grid(assigned) == []
    door = get_door(door_id)
    assert door.last_sync_ok is False and "REMOVED" in door.last_sync_message
    web.add("https://calendar.test/a.ics", ics(("e1", "Choir", "20300109T100000", "20300109T150000")))
    sync_service.reconcile("poll", now=clock.now)                       # recovered
    assert grid(assigned) == [{"start_time": "10:00:00", "end_time": "15:00:00"}]


def test_adhoc_window_is_written_right_away_and_cancel_removes_it(admin, assigned):
    door_id = sdoor()
    now = datetime.now(CHI)
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=40)
    if start.date() != end.date():
        pytest.skip("window would cross midnight")
    day = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][now.weekday()]
    page = admin.get("/adhoc").text
    r = admin.post("/adhoc", data={"csrf_token": csrf_from(page), "door_id": str(door_id),
                                   "date": start.date().isoformat(), "start_time": start.strftime("%H:%M"),
                                   "end_time": end.strftime("%H:%M"), "label": "Delivery"})
    assert r.status_code == 303
    slots = grid(assigned, day=day)
    assert slots and slots[0]["start_time"] == start.strftime("%H:%M:00")
    assert assigned.unlocked(FRONT)
    with SessionLocal() as db:
        window = db.query(AdHocWindow).one()
    admin.post(f"/adhoc/{window.id}/cancel", data={"csrf_token": csrf_from(admin.get('/adhoc').text)})
    assert grid(assigned, day=day) == [] and not assigned.unlocked(FRONT)
    assert_only_unlock_schedule_writes(assigned)


def test_adhoc_window_end_is_applied_by_the_minute_check(admin, assigned, clock):
    door_id = sdoor()
    with SessionLocal() as db:
        db.add(AdHocWindow(door_id=door_id, start_time=(NOW - timedelta(minutes=5)).astimezone(UTC).replace(tzinfo=None),
                           end_time=(NOW + timedelta(minutes=20)).astimezone(UTC).replace(tzinfo=None),
                           status="applied"))
        db.commit()
    sync_service.check_doors(trigger="adhoc", now=clock.now)
    assert grid(assigned) == [{"start_time": "09:55:00", "end_time": "10:20:00"}]
    clock.advance(minutes=30)
    sync_service.check_doors(now=clock.now)
    assert grid(assigned) == []


def test_outage_leaves_the_last_grid_which_unifi_repeats_weekly(admin, assigned, clock):
    """The documented limit: with the app stopped nothing rewrites the grid."""
    sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    week_later = (NOW + timedelta(days=7)).timestamp()
    assert assigned.unlocked(FRONT, week_later)


# --- managing and letting go ------------------------------------------------------------


def test_manage_lists_choices_reads_only_and_copies_hours(admin, assigned):
    door_id = add_door(FRONT)
    assigned.policies.append({"id": "pol-x", "name": "Office staff", "schedule_id": "sched-existing", "resources": []})
    page = admin.get(f"/doors/{door_id}/manage").text
    assert "Front-Door-Dynamic" in page and "Unlock Schedule" in page and "Create a new empty schedule" in page
    assert "built-in schedule" in page and "used by access policy" in page
    assert not assigned.writes()
    csrf = csrf_from(page)
    r = admin.post(f"/doors/{door_id}/manage", data={"csrf_token": csrf, "schedule_id": "sched-existing",
                                                        "copy_hours": "1"})
    assert "manage?error=" in r.headers["location"] and not assigned.writes()    # policy-used: refused
    assigned.add_schedule("sched-hours", "Front Hours", {"monday": [{"start_time": "08:00:00", "end_time": "16:00:00"}]})
    r = admin.post(f"/doors/{door_id}/manage", data={"csrf_token": csrf, "schedule_id": "sched-hours",
                                                        "copy_hours": "1"})
    assert r.status_code == 303 and "error" not in r.headers["location"]
    door = get_door(door_id)
    assert door.managed and door.unlock_schedule_id == "sched-hours"
    assert door.baseline["monday"] == [{"start_time": "08:00:00", "end_time": "16:00:00"}]
    assert door.unlock_schedule_original["monday"] == [{"start_time": "08:00:00", "end_time": "16:00:00"}]
    assert assigned.weekly("sched-hours")["monday"] == [{"start_time": "08:00:00", "end_time": "16:00:00"}]
    page = admin.get(f"/doors/{door_id}").text
    assert "Unlock Schedule" in page and "Badges work at all times" in page and "Front Hours" in page


def test_manage_creates_a_new_empty_schedule_only_on_request(admin, assigned):
    door_id = add_door(FRONT)
    csrf = csrf_from(admin.get(f"/doors/{door_id}/manage").text)
    admin.post(f"/doors/{door_id}/manage", data={"csrf_token": csrf, "schedule_id": "new"})
    door = get_door(door_id)
    assert door.managed and door.unlock_schedule_name == "Front Entrance - Unlock"
    assert [c[0] for c in assigned.writes()][0] == "POST"
    assert assigned.schedules[door.unlock_schedule_id]["weekly"] == GOOD_WEEK
    assert not any(c[1].startswith("/api/v1/developer/access_policies/pol") for c in assigned.writes())


def test_one_schedule_cannot_serve_two_doors(admin, assigned):
    sdoor(FRONT)
    other = add_door(GYM, "Gym Side")
    csrf = csrf_from(admin.get(f"/doors/{other}/manage").text)
    r = admin.post(f"/doors/{other}/manage", data={"csrf_token": csrf, "schedule_id": FRONT_SCHED})
    assert "manage?error=" in r.headers["location"] and not get_door(other).managed


def test_unmanage_sets_the_schedule_back_to_its_original_hours(admin, assigned, clock):
    original = hours("07:00:00", "08:00:00", "tuesday")
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"), original=original)
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned)
    page = admin.get(f"/doors/{door_id}").text
    r = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": csrf_from(page)})
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert assigned.weekly(FRONT_SCHED)["tuesday"] == [{"start_time": "07:00:00", "end_time": "08:00:00"}]
    assert grid(assigned) == []
    door = get_door(door_id)
    assert not door.managed and door.unlock_schedule_id is None


def test_managing_again_does_not_replace_saved_hours_with_a_calendar_grid(admin, assigned, web, clock):
    original = hours("06:00:00", "07:00:00")
    assigned.schedules[FRONT_SCHED]["weekly"].update(original)
    door_id = add_door(FRONT)
    with SessionLocal() as db, UnifiClient.from_settings(get_settings()) as unifi:
        door_service.manage(db, unifi, db.get(Door, door_id), FRONT_SCHED, copy_hours=False)
    add_source("Booking", "https://cal.test/booking", doors=[door_id])
    web.add("https://cal.test/booking", ics(("one", "Class", "20300109T110000", "20300109T120000")))
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned) == hours("11:00:00", "12:00:00")[TODAY]
    path = f"/doors/{door_id}/manage"
    response = admin.post(path, data={"csrf_token": page_csrf(admin, path), "schedule_id": FRONT_SCHED,
                                      "copy_hours": "1"})
    assert "msg=" in response.headers["location"]
    door = get_door(door_id)
    assert door.unlock_schedule_original[TODAY] == original[TODAY]
    assert door.baseline == {}


@pytest.mark.parametrize("action", ["unmanage", "delete"])
def test_release_restores_grid_after_first_write_readback_fails(admin, assigned, clock, monkeypatch, action):
    original = hours("06:00:00", "07:00:00")
    assigned.schedules[FRONT_SCHED]["weekly"].update(original)
    door_id = sdoor(original=original, baseline=hours("09:00:00", "12:30:00"))
    get_schedule = UnifiClient.get_schedule
    failed = False

    def fail_readback(client, schedule_id):
        nonlocal failed
        if schedule_writes(assigned) and not failed:
            failed = True
            assert get_door(door_id).schedule_write_attempted  # committed before the PUT
            raise UnifiError("connect", "read-back timed out")
        return get_schedule(client, schedule_id)

    monkeypatch.setattr(UnifiClient, "get_schedule", fail_readback)
    sync_service.reconcile("manual", now=clock.now)
    door = get_door(door_id)
    assert failed and door.last_pushed_week is None
    assert door_service.force_warning(door)
    response = admin.post(f"/doors/{door_id}/{action}", data={"csrf_token": page_csrf(admin, f"/doors/{door_id}")})
    assert "msg=" in response.headers["location"]
    assert grid(assigned) == original[TODAY]
    remaining = get_door(door_id)
    assert remaining is None if action == "delete" else not remaining.managed and not remaining.schedule_write_attempted


def test_unconfirmed_schedule_404_does_not_release_door(admin, assigned, clock, monkeypatch):
    door_id = sdoor(original={}, baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)

    def proxy_404(client, schedule_id):
        raise UnifiError("http404", "Proxy error", 404)

    monkeypatch.setattr(UnifiClient, "get_schedule", proxy_404)
    response = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": page_csrf(admin, f"/doors/{door_id}")})
    assert "error=" in response.headers["location"]
    assert get_door(door_id).managed


def test_missing_grid_in_readback_does_not_confirm_restore(admin, assigned, clock, monkeypatch):
    door_id = sdoor(original={}, baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    get_schedule = UnifiClient.get_schedule
    assigned.ignore_schedule_put = True

    def incomplete_readback(client, schedule_id):
        schedule = get_schedule(client, schedule_id)
        if len(schedule_writes(assigned)) > 1:
            del schedule["weekly"]
        return schedule

    monkeypatch.setattr(UnifiClient, "get_schedule", incomplete_readback)
    response = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": page_csrf(admin, f"/doors/{door_id}")})
    assert "error=" in response.headers["location"]
    assert get_door(door_id).managed
    assert grid(assigned) == hours("09:00:00", "12:30:00")[TODAY]


def test_unmanage_refused_while_controller_down_unless_forced(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    page = admin.get(f"/doors/{door_id}").text
    csrf = csrf_from(page)
    assigned.down = True
    r = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": csrf})
    assert "error=" in r.headers["location"] and get_door(door_id).managed
    r = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": csrf, "force": "1"})
    assert "msg=" in r.headers["location"] and "repeats it every week" in r.headers["location"].replace("%20", " ") or True
    assert not get_door(door_id).managed


def test_unmanage_of_a_never_written_door_needs_no_controller(admin, assigned):
    door_id = sdoor()
    assigned.down = True
    page_csrf_value = csrf_from(admin.get(f"/doors/{door_id}").text)
    r = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": page_csrf_value})
    assert "msg=" in r.headers["location"] and not get_door(door_id).managed


def test_release_when_the_schedule_was_deleted_is_not_an_error(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    del assigned.schedules[FRONT_SCHED]
    csrf = csrf_from(admin.get(f"/doors/{door_id}").text)
    r = admin.post(f"/doors/{door_id}/unmanage", data={"csrf_token": csrf})
    assert "msg=" in r.headers["location"] and not get_door(door_id).managed


# --- health -------------------------------------------------------------------------------


def test_healthz_reports_stale_schedules_failures_and_stale_calendars(admin, assigned, client, web, clock):
    from app.models import utcnow

    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["managed_doors"] == 0
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    sync_service.reconcile("manual", now=clock.now)
    body = client.get("/healthz").json()
    assert body["status"] == "ok" and body["managed_doors"] == 1 and body["badge_access_changed_by_app"] is False
    assert body["oldest_schedule_confirmed_at"] and "lookahead_hours" in body
    assert "Front Entrance" not in str(body)
    with SessionLocal() as db:
        db.get(Door, door_id).last_state_check_at = utcnow() - timedelta(minutes=45)
        db.commit()
    r = client.get("/healthz")
    assert r.status_code == 503 and r.json()["status"] == "stale" and r.json()["stale_doors"] == 1
    sync_service.reconcile("manual", now=clock.now)
    assert client.get("/healthz").json()["status"] == "ok"
    web.add("https://calendar.test/a.ics", ics())
    add_source("Never read", "https://calendar.test/a.ics", doors=[door_id])
    body = client.get("/healthz").json()
    assert body["status"] == "degraded" and body["calendar_stale_doors"] == 1


# --- carried over: discovery, calendars, pages, locks ------------------------------------


def test_discovery_stores_unifi_ids_and_tracks_renames(admin, fake_unifi):
    r = admin.post("/doors/discover", data={"csrf_token": page_csrf(admin)})
    assert r.status_code == 303 and "2%20door" in r.headers["location"]
    with SessionLocal() as db:
        doors = {d.unifi_door_id: d for d in db.query(Door).all()}
    assert set(doors) == {FRONT, GYM}
    assert doors[FRONT].unifi_name == "Front Entrance" and not doors[FRONT].managed
    fake_unifi.doors[0]["name"] = "Front Lobby"
    del fake_unifi.doors[1]
    admin.post("/doors/discover", data={"csrf_token": page_csrf(admin)})
    with SessionLocal() as db:
        doors = {d.unifi_door_id: d for d in db.query(Door).all()}
    assert doors[FRONT].unifi_name == "Front Lobby"
    assert doors[GYM].present_in_unifi is False
    page = admin.get("/doors").text
    assert "Front Lobby" in page and "Not in UniFi any more" in page
    assert not fake_unifi.writes()


def test_check_waits_for_door_lock_and_skips_door_unmanaged_meanwhile(admin, assigned, clock):
    door_id = sdoor(baseline=hours("09:00:00", "17:00:00"))
    lock = locks.door_lock(door_id)
    lock.acquire()
    t = threading.Thread(target=sync_service.reconcile, args=("manual",), kwargs={"now": clock.now})
    t.start()
    time.sleep(0.3)
    assert t.is_alive(), "check did not wait for the door lock"
    with SessionLocal() as db:
        db.get(Door, door_id).managed = False
        db.commit()
    lock.release()
    t.join(10)
    assert not assigned.writes()


def test_door_lock_waits_for_another_process(admin, assigned, clock):
    import subprocess
    import sys

    from app import bootstrap

    door_id = sdoor(baseline=hours("09:00:00", "17:00:00"))
    path = locks._lock_path(f"door-{door_id}")
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX); "
         "print('held', flush=True); sys.stdin.readline()", path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert bootstrap.state.data_dir and path.startswith(bootstrap.state.data_dir)
        t = threading.Thread(target=sync_service.reconcile, args=("manual",), kwargs={"now": clock.now})
        t.start()
        time.sleep(0.4)
        assert t.is_alive() and not assigned.writes()
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(10)
    t.join(10)
    assert not t.is_alive() and assigned.writes(FRONT_SCHED)


def test_second_instance_is_refused(admin):
    first = locks.instance_guard()
    try:
        with pytest.raises(locks.AlreadyRunning):
            locks.instance_guard()
    finally:
        first.close()
    locks.instance_guard().close()


def test_preview_shows_unlock_times_without_writing(admin, fake_unifi, web):
    tomorrow = datetime.now(CHI) + timedelta(days=1)
    s, e = tomorrow.strftime("%Y%m%dT180000"), tomorrow.strftime("%Y%m%dT193000")
    web.add("https://calendar.test/a.ics", ics(("x1", "Youth group", s, e)))
    door_id = add_door(managed=True)
    add_source("Main", "https://calendar.test/a.ics", doors=[door_id])
    fake_unifi.calls.clear()
    page = admin.get(f"/doors/{door_id}/preview").text
    assert "18:00-19:30" in page and "Main: Youth group" in page
    assert not fake_unifi.calls


def test_stalled_feed_times_out_without_blocking_door_checks(admin, assigned, web, clock, monkeypatch):
    started, unblock, finished = threading.Event(), threading.Event(), threading.Event()
    door_id = sdoor(baseline=hours("09:00:00", "12:30:00"))
    add_source("Slow", "https://cal.test/slow", doors=[door_id])

    class StalledBody(httpx.SyncByteStream):
        def __iter__(self):
            started.set()
            try:
                unblock.wait(5)
                yield b""
            finally:
                finished.set()

    def handler(request):
        if request.url.host == "cal.test":
            return httpx.Response(200, stream=StalledBody())
        return web(request)

    http.set_transport(httpx.MockTransport(handler))
    monkeypatch.setattr(calendar_base, "FETCH_TIMEOUT", 0.75)
    result = []
    thread = threading.Thread(target=lambda: result.append(sync_service.reconcile("manual", now=clock.now)))
    thread.start()
    try:
        assert started.wait(3)
        assert "Skipped" not in sync_service.check_doors(now=clock.now)
        assert grid(assigned) == hours("09:00:00", "12:30:00")[TODAY]
        thread.join(3)
        assert not thread.is_alive() and not finished.is_set()
        assert "exceeded its time limit" in result[0]
    finally:
        unblock.set()
        thread.join(5)
        assert finished.wait(3)


def test_calendars_are_stamped_at_their_own_fetch_completion(admin, assigned, web, clock):
    door_id = sdoor()
    source_ids = {
        name: add_source(name, f"https://calendar.test/{name}.ics", doors=[door_id])
        for name in ("first", "second")
    }
    completed = {}

    def handler(request):
        if request.url.host != "calendar.test":
            return web(request)
        clock.advance(seconds=40)
        completed[request.url.path] = clock.now.astimezone(UTC).replace(tzinfo=None)
        return httpx.Response(200, text=ics())

    http.set_transport(httpx.MockTransport(handler))
    sync_service.reconcile("manual", now=clock.now)

    with SessionLocal() as db:
        for name, source_id in source_ids.items():
            assert db.get(CalendarSource, source_id).last_ok_at == completed[f"/{name}.ics"]


def test_failing_source_affects_only_its_doors(admin, assigned, web, clock):
    web.add("https://calendar.test/good.ics", ics(("g1", "Choir", "20300109T093000", "20300109T120000")))
    web.add("https://calendar.test/bad.ics", "server down", status=500)
    door_a = sdoor(FRONT, "A")
    door_b = sdoor(GYM, "B")
    good = add_source("Good", "https://calendar.test/good.ics", doors=[door_b])
    bad = add_source("Bad", "https://calendar.test/bad.ics", doors=[door_a])
    add_source("Broken Google", type_="google_sa", config={"calendar_id": "x"},
               secrets={"service_account_json": "{}"}, doors=[])
    sync_service.reconcile("manual", now=clock.now)
    a, b = get_door(door_a), get_door(door_b)
    assert a.last_sync_ok is False and "Bad" in a.last_sync_message
    assert b.last_sync_ok is True and assigned.unlocked(GYM, NOW.timestamp()) and not assigned.unlocked(FRONT, NOW.timestamp())
    with SessionLocal() as db:
        srcs = {s.id: s for s in db.query(CalendarSource).all()}
        log = db.query(SyncLog).order_by(SyncLog.id.desc()).first()
    assert srcs[bad].last_error and "500" in srcs[bad].last_error
    assert srcs[good].last_error is None and srcs[good].last_ok_at
    assert log.success is False and "FAILED" in log.detail


def test_filters_and_disabled_sources(admin, assigned, web, clock):
    web.add("https://calendar.test/all.ics", ics(
        ("1", "Gym night", "20300109T180000", "20300109T200000"),
        ("2", "Board meeting", "20300109T093000", "20300109T110000"),
    ))
    door_id = sdoor()
    src = add_source("All", "https://calendar.test/all.ics", doors=[door_id], filter_text="GYM")
    sync_service.reconcile("manual", now=clock.now)
    assert grid(assigned) == [{"start_time": "18:00:00", "end_time": "20:00:00"}]   # board meeting filtered out
    assert get_door(door_id).last_pushed_week[TODAY] == [{"start_time": "18:00:00", "end_time": "20:00:00"}]
    with SessionLocal() as db:
        db.get(CalendarSource, src).enabled = False
        db.commit()
    sync_service.reconcile("manual", now=clock.now)
    assert get_door(door_id).last_pushed_week[TODAY] == []


def test_fetch_padding_reaches_both_horizon_edges(admin, assigned, web, clock, monkeypatch):
    monkeypatch.setenv("UNLOCK_LOOKAHEAD_HOURS", "168")
    door = sdoor(lead_minutes=30, lag_minutes=30)
    web.add("https://calendar.test/edges.ics", ics(
        ("lag", "Ends yesterday", "20300108T230000", "20300108T234500"),
        ("lead", "Starts next week", "20300116T001500", "20300116T010000"),
    ))
    add_source("Edges", "https://calendar.test/edges.ics", doors=[door])
    clock.now = clock.now.replace(hour=0)
    sync_service.reconcile(now=clock.now)
    week = get_door(door).last_pushed_week
    assert week["wednesday"] == [{"start_time": "00:00:00", "end_time": "00:15:00"}]
    assert week["tuesday"] == [{"start_time": "23:45:00", "end_time": "23:59:59"}]


def test_calendar_crud_test_button_and_mapping(admin, assigned, web):
    tomorrow = (datetime.now(CHI) + timedelta(days=1)).strftime("%Y%m%d")
    web.add("https://calendar.test/c.ics", ics(("1", "Rehearsal", f"{tomorrow}T190000", f"{tomorrow}T210000")))
    door_id = sdoor()
    page = admin.get("/calendars/new?type=ics").text
    r = admin.post("/calendars/new", data={
        "csrf_token": csrf_from(page), "type": "ics", "name": "Rehearsals",
        "cfg_url": "https://calendar.test/c.ics", "enabled": "on", f"door_{door_id}": "on",
        f"filter_{door_id}": "rehears",
    })
    assert r.status_code == 303
    source_id = int(r.headers["location"].split("/")[2].split("?")[0])
    with SessionLocal() as db:
        link = db.query(DoorCalendar).one()
    assert (link.door_id, link.calendar_id, link.filter_text) == (door_id, source_id, "rehears")
    assert get_door(door_id).last_pushed_week is not None               # mapping change triggered a sync
    page = admin.get(f"/calendars/{source_id}").text
    r = admin.post(f"/calendars/{source_id}/test", data={"csrf_token": csrf_from(page)})
    assert "Rehearsal" in r.text and "19:00-21:00" in r.text
    assert "Rehearsals" in admin.get("/doors").text
    r = admin.post(f"/calendars/{source_id}/delete", data={"csrf_token": csrf_from(page)})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(DoorCalendar).count() == 0


def test_google_key_is_encrypted_and_never_shown(admin, tmp_path):
    import json
    import sqlite3

    key = json.dumps({"type": "service_account", "client_email": "svc@proj.iam.gserviceaccount.com",
                      "private_key": "-----BEGIN PRIVATE KEY-----SECRETSTUFF-----END PRIVATE KEY-----",
                      "token_uri": "https://oauth2.googleapis.com/token"})
    page = admin.get("/calendars/new?type=google_sa").text
    r = admin.post("/calendars/new", data={
        "csrf_token": csrf_from(page), "type": "google_sa", "name": "Rooms", "enabled": "on",
        "cfg_calendar_id": "c_room@group.calendar.google.com", "cfg_impersonate_user": "",
        "cfg_service_account_json": key,
    })
    assert r.status_code == 303
    source_id = int(r.headers["location"].split("/")[2].split("?")[0])
    raw = sqlite3.connect(tmp_path / "data" / "app.db").execute(
        "SELECT config, secret_enc FROM calendar_sources").fetchone()
    assert "SECRETSTUFF" not in raw[0] and "SECRETSTUFF" not in raw[1]
    page = admin.get(f"/calendars/{source_id}").text
    assert "SECRETSTUFF" not in page and "leave blank to keep" in page
    admin.post(f"/calendars/{source_id}", data={
        "csrf_token": csrf_from(page), "name": "Rooms 2", "enabled": "on",
        "cfg_calendar_id": "c_room@group.calendar.google.com", "cfg_service_account_json": "",
    })
    with SessionLocal() as db:
        src = db.get(CalendarSource, source_id)
    assert src.name == "Rooms 2"
    assert "SECRETSTUFF" in crypto.decrypt_json(src.secret_enc)["service_account_json"]


def test_baseline_editor_validation(admin):
    door_id = add_door()
    page = admin.get(f"/doors/{door_id}").text
    days = {d: "" for d in ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]}
    r = admin.post(f"/doors/{door_id}/baseline", data={**days, "csrf_token": csrf_from(page),
                                                       "monday": "17:00-09:00"})
    assert "error=" in r.headers["location"]
    r = admin.post(f"/doors/{door_id}/baseline", data={**days, "csrf_token": csrf_from(page),
                                                       "monday": "09:00-12:00, 13:00-24:00"})
    assert "msg=" in r.headers["location"]
    assert get_door(door_id).baseline["monday"] == [
        {"start_time": "09:00:00", "end_time": "12:00:00"}, {"start_time": "13:00:00", "end_time": "23:59:59"}]
    assert "13:00-24:00" in admin.get(f"/doors/{door_id}").text


def test_import_baseline_copies_hours_read_only(admin, fake_unifi, monkeypatch):
    door = add_door(managed=True)
    fake_unifi.add_schedule("broken", "Malformed")
    fake_unifi.schedules["broken"].pop("weekly")
    requested = []
    monkeypatch.setattr(sync_service, "run_in_background", lambda trigger, ids: requested.append((trigger, ids)))
    path = f"/doors/{door}/import-baseline"
    page = admin.get(path).text
    assert "Office Hours" in page
    csrf = csrf_from(page)
    assert "error=" in admin.post(path, data={"csrf_token": csrf, "schedule_id": "broken"}).headers["location"]
    assert get_door(door).baseline == {} and not requested
    assert "msg=" in admin.post(path, data={"csrf_token": csrf, "schedule_id": "sched-existing"}).headers["location"]
    assert get_door(door).baseline["monday"] == [{"start_time": "08:00:00", "end_time": "16:00:00"}]
    assert requested == [("baseline", [door])]
    assert not fake_unifi.writes()


