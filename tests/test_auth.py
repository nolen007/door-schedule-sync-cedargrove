from app.db import SessionLocal
from app.models import User
from app.settings_store import get_settings

from .conftest import PASSWORD, configure, csrf_from, get_csrf, login


def test_pages_require_login(client, app):
    configure(app)
    for path in ("/", "/doors", "/calendars", "/adhoc", "/settings", "/doors/1/preview"):
        r = client.get(path)
        assert r.status_code == 303, path
        assert r.headers["location"].startswith("/login?next="), path
    assert client.get("/healthz").status_code == 200
    assert client.get("/login").status_code == 200
    # Setup pages are closed once setup is complete.
    login(client)
    assert client.get("/setup/admin").headers["location"] == "/"


def test_login_redirects_back_only_to_local_paths(client, app):
    configure(app)
    token = get_csrf(client)
    r = client.post("/login", data={"username": "admin", "password": PASSWORD, "csrf_token": token,
                                    "next": "https://evil.example/"})
    assert r.headers["location"] == "/"


def test_wrong_password_and_rate_limit(client, app):
    configure(app)
    for _ in range(5):
        token = get_csrf(client)
        r = client.post("/login", data={"username": "admin", "password": "nope", "csrf_token": token})
        assert r.status_code == 401
    token = get_csrf(client)
    r = client.post("/login", data={"username": "admin", "password": PASSWORD, "csrf_token": token})
    assert r.status_code == 429
    assert "Too many" in r.text


def test_logout_needs_csrf_and_ends_session(admin):
    assert admin.get("/").status_code == 200
    assert admin.post("/logout").status_code == 403
    token = csrf_from(admin.get("/").text)
    assert admin.post("/logout", data={"csrf_token": token}).headers["location"] == "/login"
    assert admin.get("/").status_code == 303


def test_copied_cookie_is_rejected_after_logout(admin, app):
    from fastapi.testclient import TestClient

    stolen = admin.cookies.get("dss_session")
    assert stolen
    token = csrf_from(admin.get("/").text)
    admin.post("/logout", data={"csrf_token": token})
    with TestClient(app, follow_redirects=False) as attacker:
        attacker.cookies.set("dss_session", stolen)
        r = attacker.get("/")
        assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_cookie_secure_setting(tmp_path, monkeypatch, web):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("COOKIE_SECURE", "1")
    app = create_app(str(tmp_path / "s" / "app.db"), start_scheduler=False)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        r = c.get("/login")
        assert "secure" in r.headers["set-cookie"].lower()
    monkeypatch.delenv("COOKIE_SECURE")
    app = create_app(str(tmp_path / "p" / "app.db"), start_scheduler=False)
    with TestClient(app, follow_redirects=False) as c:
        assert "secure" not in c.get("/login").headers["set-cookie"].lower()


def _fail_logins(client, n, forwarded_for=None):
    statuses = []
    for i in range(n):
        token = get_csrf(client)
        headers = {"X-Forwarded-For": forwarded_for or f"203.0.113.{i}"}
        r = client.post("/login", data={"username": "admin", "password": "nope", "csrf_token": token},
                        headers=headers)
        statuses.append(r.status_code)
    return statuses


def test_forwarded_headers_ignored_without_trusted_proxy(client, app):
    configure(app)
    # Rotating X-Forwarded-For must not dodge the per-IP limit.
    assert _fail_logins(client, 6)[-1] == 429


def test_forwarded_headers_honoured_from_trusted_proxy(tmp_path, monkeypatch, web):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("TRUSTED_PROXY", "*")
    app = create_app(str(tmp_path / "t" / "app.db"), start_scheduler=False)
    with TestClient(app, follow_redirects=False) as c:
        configure(app)
        assert 429 not in _fail_logins(c, 6)  # each forwarded client has its own budget
        assert _fail_logins(c, 6, forwarded_for="198.51.100.7")[-1] == 429


def test_state_changing_posts_need_csrf(admin):
    r = admin.post("/settings/general", data={"timezone": "UTC", "sync_interval_minutes": "5"})
    assert r.status_code == 403
    assert get_settings().timezone == "America/Chicago"


def test_password_change_invalidates_other_sessions(admin, app):
    from fastapi.testclient import TestClient

    with TestClient(app, follow_redirects=False) as other:
        login(other)
        assert other.get("/").status_code == 200
        token = csrf_from(admin.get("/settings").text)
        r = admin.post("/settings/password", data={
            "csrf_token": token, "current_password": PASSWORD,
            "new_password": "a brand new passphrase", "new_password_confirm": "a brand new passphrase",
        })
        assert r.status_code == 303
        assert admin.get("/").status_code == 200  # this session survives
        assert other.get("/").status_code == 303  # the other one is signed out
    db = SessionLocal()
    assert db.query(User).one().session_version == 2
    db.close()


def test_settings_never_render_the_unifi_token(admin):
    page = admin.get("/settings").text + admin.get("/settings/unifi").text
    assert "good-token" not in page
    assert "saved (encrypted)" in page


def test_settings_general_saves(admin):
    token = csrf_from(admin.get("/settings").text)
    r = admin.post("/settings/general", data={"csrf_token": token, "timezone": "Europe/London",
                                              "sync_interval_minutes": "7"})
    assert r.status_code == 303
    s = get_settings()
    assert (s.timezone, s.sync_interval_minutes) == ("Europe/London", 7)


def test_webhook_token_is_random_and_checked(client, app):
    configure(app)
    token = get_settings().webhook_token
    assert token and token != "change-me-webhook-token" and len(token) >= 32
    assert client.post("/webhooks/google-calendar", headers={"X-Goog-Channel-Token": "wrong"}).status_code == 403
    r = client.post("/webhooks/google-calendar",
                    headers={"X-Goog-Channel-Token": token, "X-Goog-Resource-State": "sync"})
    assert r.status_code == 200


def test_webhook_unavailable_before_setup(client):
    assert client.post("/webhooks/google-calendar").status_code == 503


def test_parallel_logins_reserve_attempts_and_limit_hashes(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from fastapi.testclient import TestClient
    from app.routes import auth

    configure(app)
    limiter = app.state.login_limiter
    charging = Barrier(8)
    original_reserve = limiter.reserve
    all_active = Barrier(4)
    release = Event()

    def reserve(key):
        result = original_reserve(key)
        charging.wait(timeout=10)
        return result

    def verify(*args):
        all_active.wait(timeout=10)
        assert release.wait(10)
        return False

    monkeypatch.setattr(limiter, "reserve", reserve)
    monkeypatch.setattr(auth, "verify_password", verify)

    def attempt():
        with TestClient(app, follow_redirects=False) as browser:
            return browser.post("/login", data={"csrf_token": get_csrf(browser), "username": "admin",
                                                "password": "wrong"}).status_code

    with ThreadPoolExecutor(8) as pool:
        requests = [pool.submit(attempt) for _ in range(8)]
        try:
            from concurrent.futures import wait
            rejected = set()
            while len(rejected) < 4:
                done, _ = wait(set(requests) - rejected, timeout=10, return_when="FIRST_COMPLETED")
                assert done
                assert all(result.result() == 429 for result in done)
                rejected.update(done)
        finally:
            release.set()
    assert sorted(result.result() for result in requests) == [401] * 4 + [429] * 4
    # 5 reserved, 4 checked a password, 1 was turned away for load and refunded.
    assert len(next(iter(limiter._failures.values()))) == 4


def test_forwarded_proto_only_applies_to_configured_proxy(tmp_path, monkeypatch, web):
    from fastapi import Request
    from fastapi.testclient import TestClient

    from app.main import create_app

    def scheme(request: Request):
        return request.url.scheme

    for trusted, expected in [("192.0.2.2", "http"), ("192.0.2.1", "https")]:
        monkeypatch.setenv("TRUSTED_PROXY", trusted)
        app = create_app(str(tmp_path / trusted / "app.db"), start_scheduler=False)
        app.add_api_route("/livez/scheme", scheme)
        with TestClient(app, client=("192.0.2.1", 5000)) as browser:
            assert browser.get("/livez/scheme", headers={"X-Forwarded-Proto": "https"}).json() == expected


def test_plain_http_posts_from_other_machines_are_refused(app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.delenv("ALLOW_PLAIN_HTTP", raising=False)
    configure(app)
    with TestClient(app, base_url="http://192.168.1.50:8080", follow_redirects=False) as lan:
        page = lan.get("/login")
        assert "plain HTTP" in page.text
        r = lan.post("/login", data={"csrf_token": csrf_from(page.text), "username": "admin", "password": PASSWORD})
        assert r.status_code == 403 and "ALLOW_PLAIN_HTTP" in r.text
        assert lan.get("/livez").status_code == 200
    for base in ("http://127.0.0.1:8080", "https://doors.example.org"):
        with TestClient(app, base_url=base, follow_redirects=False) as browser:
            page = browser.get("/login")
            assert "plain HTTP" not in page.text
            r = browser.post("/login", data={"csrf_token": csrf_from(page.text), "username": "admin",
                                             "password": PASSWORD})
            assert r.status_code == 303
    monkeypatch.setenv("ALLOW_PLAIN_HTTP", "1")
    with TestClient(app, base_url="http://192.168.1.50:8080", follow_redirects=False) as lan:
        page = lan.get("/login")
        assert "plain HTTP" not in page.text
        assert lan.post("/login", data={"csrf_token": csrf_from(page.text), "username": "admin",
                                        "password": PASSWORD}).status_code == 303
