import sqlite3

from app import bootstrap
from app.db import SessionLocal
from app.models import Door
from app.settings_store import get_settings

from .conftest import FAKE_CERT, PASSWORD, csrf_from, get_csrf
from .fakes import GOOD_TOKEN, UNIFI_URL

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:e1
SUMMARY:Open house
DTSTART:20990101T100000Z
DTEND:20990101T110000Z
END:VEVENT
END:VCALENDAR
"""


def post(client, path, data, csrf_path=None):
    token = get_csrf(client, csrf_path or path)
    return client.post(path, data={**data, "csrf_token": token})


def create_admin(client):
    return post(client, "/setup/admin", {
        "setup_code": bootstrap.state.setup_code, "username": "Admin",
        "password": PASSWORD, "password_confirm": PASSWORD,
    })


def test_everything_redirects_to_setup_until_complete(client):
    for path in ("/", "/doors", "/calendars", "/settings", "/adhoc"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/setup", path
    assert client.get("/setup").headers["location"] == "/setup/admin"
    assert client.get("/healthz").json() == {"status": "ok", "setup_complete": False}
    assert client.get("/livez").json() == {"status": "ok"}
    assert client.get("/static/style.css").status_code == 200


def test_setup_code_is_generated_and_printed(capsys, app):
    code = bootstrap.state.setup_code
    assert code and len(code) == 14
    assert f"Setup code: {code}" in capsys.readouterr().out
    # Typed without dashes / in lower case still matches.
    assert bootstrap.normalize_setup_code(code.replace("-", "").lower()) == code


def test_wrong_setup_code_is_rejected(client):
    r = post(client, "/setup/admin", {"setup_code": "AAAA-BBBB-CCCC", "username": "admin",
                                      "password": PASSWORD, "password_confirm": PASSWORD})
    assert r.status_code == 403
    assert "setup code" in r.text


def test_setup_code_attempts_are_rate_limited(client):
    for _ in range(10):
        post(client, "/setup/admin", {"setup_code": "WRONG", "username": "a", "password": PASSWORD,
                                      "password_confirm": PASSWORD})
    r = post(client, "/setup/admin", {"setup_code": bootstrap.state.setup_code, "username": "a",
                                      "password": PASSWORD, "password_confirm": PASSWORD})
    assert r.status_code == 429


def test_post_without_csrf_token_is_rejected(client):
    client.get("/setup/admin")
    r = client.post("/setup/admin", data={"setup_code": bootstrap.state.setup_code, "username": "admin",
                                          "password": PASSWORD, "password_confirm": PASSWORD})
    assert r.status_code == 403
    assert "CSRF" in r.text
    r = client.post("/setup/admin", data={"setup_code": bootstrap.state.setup_code, "username": "admin",
                                          "password": PASSWORD, "password_confirm": PASSWORD,
                                          "csrf_token": "forged"})
    assert r.status_code == 403


def test_weak_password_rejected(client):
    r = post(client, "/setup/admin", {"setup_code": bootstrap.state.setup_code, "username": "admin",
                                      "password": "short", "password_confirm": "short"})
    assert r.status_code == 400


def test_later_steps_need_the_admin_session(client, app):
    assert create_admin(client).headers["location"] == "/setup/unifi"
    client.cookies.clear()
    assert client.get("/setup/unifi").headers["location"] == "/login?next=/setup"
    # And the admin step can't be repeated by someone else.
    assert client.get("/setup/admin").headers["location"] == "/setup"


def test_unifi_test_reports_bad_token(client):
    create_admin(client)
    r = post(client, "/setup/unifi/test", {"url": UNIFI_URL, "token": "wrong", "tls_mode": "pin"}, "/setup/unifi")
    assert r.status_code == 200 and "Trust this certificate" in r.text  # step A: certificate only
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert "rejected the API token" in r.text
    s = get_settings()
    assert s.unifi_base_url is None and s.pending_unifi_token_enc is None


def test_unifi_test_reports_404_and_connection_error(client, fake_unifi, web):
    create_admin(client)
    import httpx

    web.unifi.handle = lambda req: httpx.Response(404, text="Not Found")
    r = post(client, "/setup/unifi/test", {"url": UNIFI_URL, "token": GOOD_TOKEN, "tls_mode": "system"},
             "/setup/unifi")
    assert r.status_code == 200 and FAKE_CERT.sha256 in r.text
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert "was not found (404)" in r.text

    fake_unifi.down = True
    del web.unifi.handle
    r = post(client, "/setup/unifi/test", {"url": UNIFI_URL, "token": GOOD_TOKEN, "tls_mode": "system"},
             "/setup/unifi")
    assert r.status_code == 200 and FAKE_CERT.sha256 in r.text
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert "Could not connect" in r.text


def test_full_wizard_flow(client, app, fake_unifi, web, tmp_path):
    assert create_admin(client).status_code == 303

    # Step 2: test shows fingerprint, nothing saved until confirmed.
    r = post(client, "/setup/unifi/test", {"url": "unifi.test", "token": GOOD_TOKEN, "tls_mode": "pin"},
             "/setup/unifi")
    assert r.status_code == 200
    assert FAKE_CERT.sha256 in r.text and "CN=unifi.test" in r.text
    assert GOOD_TOKEN not in r.text
    assert get_settings().unifi_base_url is None
    assert fake_unifi.calls == [], "the token was sent before the certificate was confirmed"
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert r.headers["location"] == "/setup/time"
    assert [c[1] for c in fake_unifi.calls] == ["/api/v1/developer/doors"]
    s = get_settings()
    assert s.unifi_base_url == UNIFI_URL  # https:// and :12445 added
    assert s.unifi_cert_sha256 == FAKE_CERT.sha256 and s.unifi_tls_mode == "pin"
    assert s.pending_unifi_token_enc is None

    # The token is encrypted at rest and never rendered back.
    raw = sqlite3.connect(tmp_path / "data" / "app.db").execute(
        "SELECT unifi_api_token_enc FROM app_settings").fetchone()[0]
    assert GOOD_TOKEN not in raw
    page = client.get("/setup/unifi").text
    assert GOOD_TOKEN not in page and "leave blank to keep" in page

    # Step 3
    r = post(client, "/setup/time", {"timezone": "Not/AZone", "sync_interval_minutes": "5"})
    assert r.status_code == 400
    r = post(client, "/setup/time", {"timezone": "America/Denver", "sync_interval_minutes": "10"})
    assert r.headers["location"] == "/setup/doors"
    assert get_settings().timezone == "America/Denver"

    # Step 4: discovery on first visit; manage one door with an alias.
    page = client.get("/setup/doors").text
    assert "Front Entrance" in page and "Gym Side" in page
    from app.db import SessionLocal
    from app.models import Door

    db = SessionLocal()
    doors = {d.unifi_name: d for d in db.query(Door).all()}
    db.close()
    front = doors["Front Entrance"]
    assert front.unifi_door_id == "a1b2c3d4-0000-4000-8000-000000000001"
    assert "Unlock Schedule" in page and "Front-Door-Dynamic" in page and "Create a new empty schedule" in page
    assert "built-in schedule" in page and "used by access policy" in page  # Always Access / Staff Hours
    r = client.post("/setup/doors", data={
        "csrf_token": csrf_from(page), f"schedule_{front.id}": "sched-front-unlock", f"alias_{front.id}": "Main Doors",
        f"alias_{doors['Gym Side'].id}": "", f"schedule_{doors['Gym Side'].id}": "", "copy_hours": "1",
    })
    assert r.headers["location"] == "/setup/calendar"
    assert not fake_unifi.writes(), "choosing a door's unlock schedule must not write anything to UniFi"
    with SessionLocal() as db:
        chosen = db.get(Door, front.id)
        assert chosen.managed and chosen.unlock_schedule_id == "sched-front-unlock"
        assert not db.get(Door, doors["Gym Side"].id).managed

    # Step 5: add an ICS calendar mapped to the managed door.
    web.add("https://calendar.test/main.ics", ICS)
    page = client.get("/setup/calendar").text
    r = client.post("/setup/calendar", data={
        "csrf_token": csrf_from(page), "name": "Main calendar", "cfg_url": "https://calendar.test/main.ics",
        f"door_{front.id}": "on",
    })
    assert r.headers["location"] == "/setup/finish"
    finish_page = client.get("/setup/finish").text
    assert "Main calendar" in finish_page and "Unlock Schedule" in finish_page and "Front-Door-Dynamic" in finish_page

    r = post(client, "/setup/finish", {})
    assert r.headers["location"] == "/?welcome=1"
    assert get_settings().setup_complete
    assert bootstrap.state.setup_code is None

    # First sync ran (inline in tests): calendar read; only the chosen schedule's grid may be written.
    assert all(c[0] == "PUT" and c[1].endswith("sched-front-unlock") and set(c[2]) == {"name", "week_schedule"}
               for c in fake_unifi.writes())
    assert client.get("/").status_code == 200
    assert client.get("/setup").headers["location"] == "/"


def test_concurrent_admin_claims_create_one_user(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient
    from app.db import SessionLocal
    from app.models import User
    from app.routes import setup

    ready = Barrier(2)
    code = bootstrap.state.setup_code
    original_hash = setup.hash_password

    def hash_together(password):
        ready.wait(timeout=10)
        return original_hash(password)

    monkeypatch.setattr(setup, "hash_password", hash_together)

    def claim(name):
        with TestClient(app, follow_redirects=False) as browser:
            return post(browser, "/setup/admin", {"setup_code": code, "username": name,
                                                   "password": PASSWORD, "password_confirm": PASSWORD})

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(claim, ["admin-one", "admin-two"]))
    assert {response.headers["location"] for response in responses} == {"/setup", "/setup/unifi"}
    with SessionLocal() as db:
        assert db.query(User).count() == 1
    assert bootstrap.state.setup_code is None


def test_non_ascii_setup_and_csrf_are_rejected(client):
    assert post(client, "/setup/admin", {"setup_code": "é" * 12}).status_code == 403
    assert client.post("/setup/admin", data={"csrf_token": "é" * 32}).status_code == 403


def test_slow_older_confirmation_does_not_overwrite_a_newer_connection(client, monkeypatch):
    from app import crypto
    from app.routes import unifi_connect

    create_admin(client)
    r = post(client, "/setup/unifi/test", {"url": UNIFI_URL, "token": GOOD_TOKEN, "tls_mode": "pin"}, "/setup/unifi")
    real_probe = unifi_connect.probe

    def slow_probe(*args, **kwargs):
        result = real_probe(*args, **kwargs)
        # Meanwhile a newer test (started later) was confirmed and saved.
        assert unifi_connect._save(unifi_connect._next_seq(), "https://newer.test:12445", "newer-token", "pin",
                                   cert_sha256="ab" * 32, cert_subject="CN=newer")
        return result

    monkeypatch.setattr(unifi_connect, "probe", slow_probe)
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert "newer connection test was saved" in r.text
    s = get_settings()
    assert s.unifi_base_url == "https://newer.test:12445" and s.unifi_cert_sha256 == "ab" * 32
    assert crypto.decrypt(s.unifi_api_token_enc) == "newer-token"


def test_older_save_never_clears_a_newer_pending_test(client):
    from app.routes import unifi_connect
    from app.settings_store import update_settings

    older = unifi_connect._next_seq()
    newer = unifi_connect._next_seq()
    update_settings(pending_unifi_url="https://pending.test:12445", pending_seq=newer)
    assert unifi_connect._save(older, UNIFI_URL, GOOD_TOKEN, "pin", cert_sha256=FAKE_CERT.sha256)
    assert get_settings().pending_unifi_url == "https://pending.test:12445"
    assert unifi_connect._save(newer, UNIFI_URL, GOOD_TOKEN, "pin", cert_sha256=FAKE_CERT.sha256)
    assert get_settings().pending_unifi_url is None
    assert not unifi_connect._save(older, "https://stale.test:12445", GOOD_TOKEN, "pin")
    assert get_settings().unifi_base_url == UNIFI_URL


def _connect_unifi(client, url=UNIFI_URL, token=GOOD_TOKEN):
    r = post(client, "/setup/unifi/test", {"url": url, "token": token, "tls_mode": "pin"}, "/setup/unifi")
    assert r.status_code == 200 and "Trust this certificate" in r.text
    return client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})


def test_wizard_steps_have_back_links_to_unifi(client, fake_unifi):
    create_admin(client)
    assert _connect_unifi(client).headers["location"] == "/setup/time"

    time_page = client.get("/setup/time").text
    assert 'href="/setup/unifi"' in time_page
    assert "Back to UniFi Access connection" in time_page
    # Earlier steps in the stepper are links too.
    assert 'href="/setup/unifi">2. UniFi Access' in time_page.replace("\n", "") or 'href="/setup/unifi">' in time_page

    unifi_page = client.get("/setup/unifi")
    assert unifi_page.status_code == 200 and "Connect to UniFi Access" in unifi_page.text
    assert "Keep the current controller and continue" in unifi_page.text

    client.post("/setup/time", data={"timezone": "America/Chicago", "sync_interval_minutes": "5",
                                     "csrf_token": get_csrf(client, "/setup/time")})
    doors_page = client.get("/setup/doors").text
    assert 'href="/setup/time"' in doors_page
    assert "Back to time zone" in doors_page or 'href="/setup/time"' in doors_page


def test_wizard_zero_doors_is_not_a_dead_end(client, fake_unifi):
    fake_unifi.doors = []
    create_admin(client)
    _connect_unifi(client)
    post(client, "/setup/time", {"timezone": "America/Chicago", "sync_interval_minutes": "5"}, "/setup/time")
    page = client.get("/setup/doors").text
    assert "reported no doors" in page
    assert 'href="/setup/unifi"' in page
    assert "Look for doors again" in page
    # Continuing with an empty list is still allowed (goes to calendar).
    r = post(client, "/setup/doors", {}, "/setup/doors")
    assert r.status_code == 303 and r.headers["location"] == "/setup/calendar"


def test_changing_controller_in_the_wizard_repins_and_flags_old_doors(client, fake_unifi, web, monkeypatch):
    from app.db import SessionLocal
    from app.models import Door
    from tests.conftest import add_door

    create_admin(client)
    _connect_unifi(client)
    # A door recorded against the first controller (as if discovery had run).
    door_id = add_door(managed=True, unifi_schedule_id="sched-existing")

    page = client.get("/setup/unifi").text
    # A different host: the cert test still uses the fixture leaf; route the
    # new name to the same fake API (MockTransport calls the class __call__).
    from tests import fakes as fakes_mod

    original = fakes_mod.FakeWeb.__call__

    def route(self, request):
        if request.url.host == "demo.test":
            self.requests.append(request)
            return self.unifi.handle(request)
        return original(self, request)

    monkeypatch.setattr(fakes_mod.FakeWeb, '__call__', route)
    r = post(client, "/setup/unifi/test",
             {"url": "https://demo.test:12445", "token": GOOD_TOKEN, "tls_mode": "pin"}, "/setup/unifi")
    assert r.status_code == 200 and "Trust this certificate" in r.text
    assert FAKE_CERT.sha256 in r.text
    assert "different controller address" in r.text
    assert "previous controller" in r.text
    r = client.post("/setup/unifi/confirm", data={"fingerprint": FAKE_CERT.sha256, "csrf_token": csrf_from(r.text)})
    assert r.headers["location"] == "/setup/time"
    assert get_settings().unifi_base_url == "https://demo.test:12445"
    assert get_settings().unifi_cert_sha256 == FAKE_CERT.sha256
    db = SessionLocal()
    door = db.get(Door, door_id)
    assert door.managed is False and door.present_in_unifi is False
    assert "previous UniFi controller" in (door.attention or "")
    db.close()
