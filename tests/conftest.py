import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app import bootstrap, crypto, http, security, sync_service, tls
from app.db import SessionLocal
from app.main import create_app
from app.models import Door, User
from app.settings_store import update_settings

from .fakes import GOOD_TOKEN, UNIFI_URL, FakeUnifi, FakeWeb

PASSWORD = "correct horse battery"
FAKE_CERT = tls.CertInfo(
    sha256=tls.normalize_fingerprint("ab" * 32),
    subject="CN=unifi.test",
    issuer="CN=unifi.test",
    not_after="2030-01-01",
    self_signed=True,
)


@pytest.fixture(autouse=True)
def _reset_transport():
    yield
    http.set_transport(None)


@pytest.fixture
def fake_unifi():
    return FakeUnifi()


@pytest.fixture
def web(fake_unifi):
    w = FakeWeb(fake_unifi)
    http.set_transport(httpx.MockTransport(w))
    return w


@pytest.fixture
def app(tmp_path, web, monkeypatch):
    # Run "background" syncs inline so tests are deterministic.
    monkeypatch.setattr(sync_service, "run_in_background",
                        lambda trigger, door_ids=None: sync_service.reconcile(trigger, door_ids))
    monkeypatch.setattr(sync_service, "check_in_background",
                        lambda trigger, door_ids=None: sync_service.check_doors(trigger, door_ids, wait=True))
    monkeypatch.setattr(tls, "fetch_leaf_certificate", lambda host, port, timeout=10.0: FAKE_CERT)
    return create_app(str(tmp_path / "data" / "app.db"), start_scheduler=False)


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


def csrf_from(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no CSRF token on page"
    return m.group(1)


def get_csrf(client, path="/login") -> str:
    return csrf_from(client.get(path).text)


def configure(app, tz="America/Chicago"):
    """Finish setup directly in the DB (UniFi pinned to FAKE_CERT, one admin)."""
    db = SessionLocal()
    try:
        db.add(User(username="admin", password_hash=security.hash_password(PASSWORD), session_version=1))
        db.commit()
    finally:
        db.close()
    update_settings(
        setup_complete=True,
        unifi_base_url=UNIFI_URL,
        unifi_api_token_enc=crypto.encrypt(GOOD_TOKEN),
        unifi_tls_mode="pin",
        unifi_cert_sha256=FAKE_CERT.sha256,
        timezone=tz,
    )
    bootstrap.state.setup_code = None


def login(client, username="admin", password=PASSWORD):
    token = get_csrf(client, "/login")
    r = client.post("/login", data={"username": username, "password": password, "csrf_token": token})
    assert r.status_code == 303, r.text
    return r


@pytest.fixture
def admin(app, client):
    """A configured app with a logged-in admin client."""
    configure(app)
    login(client)
    return client


def add_door(unifi_id="a1b2c3d4-0000-4000-8000-000000000001", name="Front Entrance", managed=False, **kw) -> int:
    db = SessionLocal()
    try:
        door = Door(unifi_door_id=unifi_id, unifi_name=name, baseline=kw.pop("baseline", {}), managed=managed, **kw)
        db.add(door)
        db.commit()
        return door.id
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _plain_http_test_client(monkeypatch):
    # TestClient talks plain HTTP to "testserver"; tests of the refusal unset this.
    monkeypatch.setenv("ALLOW_PLAIN_HTTP", "1")


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch):
    """Test host names resolve without the network: *.local / *.lan are a
    private address, localhost is loopback, everything else is public."""
    from app.calendars import ics

    def resolve(host):
        host = host.lower()
        if host == "localhost":
            return ["127.0.0.1"]
        if host.endswith((".local", ".lan", ".internal")):
            return ["192.168.1.20"]
        return ["93.184.215.14"]

    monkeypatch.setattr(ics, "resolve_host", resolve)
