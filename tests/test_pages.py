from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import crypto, scheduler, sync_service
from app.db import SessionLocal
from app.models import AdHocStatus, AdHocWindow, CalendarSource, DoorCalendar

from .conftest import add_door


def test_every_page_renders_with_data(admin, fake_unifi, web):
    web.add("https://calendar.test/x.ics", "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//T//EN\nEND:VCALENDAR\n")
    door_id = add_door(managed=True, unifi_schedule_id="sched-existing", alias="Lobby",
                       baseline={"monday": [{"start_time": "09:00:00", "end_time": "17:00:00"}]},
                       attention="Schedule was recreated.")
    add_door("a1b2c3d4-0000-4000-8000-000000000002", "Gym Side")
    db = SessionLocal()
    src = CalendarSource(name="Main", type="ics", config={"url": "https://calendar.test/x.ics"},
                         secret_enc=crypto.encrypt_json({}), enabled=True)
    db.add(src)
    db.flush()
    db.add(DoorCalendar(door_id=door_id, calendar_id=src.id, filter_text="gym"))
    db.add(AdHocWindow(door_id=door_id, start_time=datetime(2030, 1, 1, 9), end_time=datetime(2030, 1, 1, 10),
                       label="Test", status="pending"))
    db.commit()
    source_id = src.id
    db.close()
    sync_service.reconcile("manual")

    pages = [
        "/", "/doors", f"/doors/{door_id}", f"/doors/{door_id}/preview",
        f"/doors/{door_id}/import-baseline", "/calendars", "/calendars/new?type=ics",
        "/calendars/new?type=google_sa", f"/calendars/{source_id}", "/adhoc", "/settings", "/settings/unifi",
    ]
    for path in pages:
        r = admin.get(path)
        assert r.status_code == 200, (path, r.text[:500])
    dash = admin.get("/").text
    assert "Lobby" in dash and "Needs attention" in dash
    assert "Badges always work" in dash
    assert admin.get(f"/doors/{door_id}/policy").status_code in (303, 404, 405)  # no policy page any more
    settings_page = admin.get("/settings").text
    assert '<option value="America/Chicago" selected>' in settings_page
    assert admin.get("/doors/9999").status_code == 303


def test_adhoc_lifecycle_marks_and_resyncs(admin, fake_unifi, monkeypatch):
    # Pin the clock to mid-day so the open window never straddles local
    # midnight (which would split it over two weekdays in the schedule).
    pinned = datetime(2030, 6, 12, 15, 0, 0, tzinfo=ZoneInfo("UTC"))

    class PinnedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return pinned.astimezone(tz) if tz else pinned.replace(tzinfo=None)

    monkeypatch.setattr(sync_service, "datetime", PinnedDatetime)
    monkeypatch.setattr(scheduler, "datetime", PinnedDatetime)
    now = pinned.replace(tzinfo=None)
    door_id = add_door(managed=True, unlock_schedule_id="sched-front-unlock", unlock_schedule_name="Front-Door-Dynamic")
    db = SessionLocal()
    db.add(AdHocWindow(door_id=door_id, start_time=now - timedelta(hours=2), end_time=now - timedelta(hours=1),
                       status=AdHocStatus.applied.value))
    db.add(AdHocWindow(door_id=door_id, start_time=now - timedelta(minutes=5), end_time=now + timedelta(hours=1),
                       status=AdHocStatus.pending.value))
    db.commit()
    db.close()
    changed = scheduler.process_adhoc_lifecycle()
    assert changed == {door_id}
    db = SessionLocal()
    statuses = sorted(w.status for w in db.query(AdHocWindow).all())
    db.close()
    assert statuses == ["applied", "reverted"]
    # The door was checked right away: the open window is in its unlock schedule.
    written = fake_unifi.weekly("sched-front-unlock")
    assert sum(len(v) for v in written.values()) == 1
    assert [c[1].rsplit("/", 1)[-1] for c in fake_unifi.writes()] == ["sched-front-unlock"]


def test_webhook_dispatch_validates_watch_and_coalesces(admin, monkeypatch):
    from threading import Event

    from app.models import CalendarWatch, utcnow
    from app.routes import webhook
    from app.settings_store import get_settings

    door = add_door(managed=True)
    with SessionLocal() as db:
        source = CalendarSource(name="Push calendar", type="google_sa", config={}, enabled=True)
        db.add(source)
        db.flush()
        watch = CalendarWatch(calendar_source_id=source.id, channel_id="channel", resource_id="resource",
                              expiration=utcnow() + timedelta(hours=1))
        db.add_all([watch, DoorCalendar(door_id=door, calendar_id=source.id)])
        db.commit()
        source_id, watch_id = source.id, watch.id

    dispatched = Event()
    calls = []
    monkeypatch.setattr(webhook, "DEBOUNCE_SECONDS", 0.3)

    def reconcile(trigger, ids):
        calls.append((trigger, ids))
        dispatched.set()

    monkeypatch.setattr(sync_service, "reconcile", reconcile)
    path = "/webhooks/google-calendar"
    headers = {"X-Goog-Channel-Token": get_settings().webhook_token, "X-Goog-Channel-ID": "channel",
               "X-Goog-Resource-ID": "resource", "X-Goog-Resource-State": "exists"}
    assert admin.post(path, headers={**headers, "X-Goog-Resource-ID": "wrong"}).status_code == 200
    assert admin.post(path, headers={**headers, "X-Goog-Resource-State": "sync"}).status_code == 200
    with SessionLocal() as db:
        db.get(CalendarWatch, watch_id).expiration = utcnow()
        db.commit()
    assert admin.post(path, headers=headers).status_code == 200
    with SessionLocal() as db:
        db.get(CalendarWatch, watch_id).expiration = utcnow() + timedelta(hours=1)
        db.get(CalendarSource, source_id).enabled = False
        db.commit()
    assert admin.post(path, headers=headers).status_code == 200
    assert not dispatched.wait(0.4)
    with SessionLocal() as db:
        db.get(CalendarSource, source_id).enabled = True
        db.commit()
    for _ in range(4):
        assert admin.post(path, headers=headers).status_code == 200
    assert dispatched.wait(2)
    assert calls == [("webhook", [door])]


def test_webhook_rotation_registers_new_watch(admin, monkeypatch):
    from types import SimpleNamespace

    from app.models import CalendarWatch, utcnow
    from app.settings_store import get_settings, update_settings
    from .conftest import get_csrf

    old_token = get_settings().webhook_token
    update_settings(public_base_url="https://doors.example.org")
    with SessionLocal() as db:
        source = CalendarSource(name="Push calendar", type="google_sa", config={}, enabled=True)
        db.add(source)
        db.flush()
        db.add(CalendarWatch(calendar_source_id=source.id, channel_id="old", resource_id="old-resource",
                             expiration=utcnow() + timedelta(days=4)))
        db.commit()

    calls = []

    def register(url, token):
        calls.append((url, token))
        expiration = datetime.now(ZoneInfo("UTC")) + timedelta(days=5)
        return {"id": "new", "resourceId": "new-resource", "expiration": str(int(expiration.timestamp() * 1000))}

    monkeypatch.setattr(scheduler.calendars, "build_provider", lambda *args: SimpleNamespace(watch=register))
    assert admin.post("/settings/webhook-token", data={"csrf_token": get_csrf(admin, "/settings")}).status_code == 303
    assert calls == [("https://doors.example.org/webhooks/google-calendar", get_settings().webhook_token)]
    assert calls[0][1] != old_token
    with SessionLocal() as db:
        assert db.query(CalendarWatch).one().channel_id == "new"
    assert admin.post("/webhooks/google-calendar", headers={"X-Goog-Channel-Token": old_token}).status_code == 403
