"""Certificate handling against real local TLS servers (no mock transport).

The server records every HTTP request it receives, so these tests prove
what was (not) sent, not just what the client reported."""

import pytest
from fastapi.testclient import TestClient

from app import http, sync_service, tls
from app.main import create_app
from app.settings_store import get_settings
from app.unifi_client import UnifiClient, UnifiConfig, UnifiError, probe

from .conftest import configure, csrf_from, login
from .tlsutil import TLSServer, closed_port, make_ca_and_leaf, make_self_signed

PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
              "no_proxy")


@pytest.fixture(autouse=True)
def _real_network(monkeypatch):
    # These tests use real loopback servers, not the mock transport, and
    # must not be routed through a proxy from the environment.
    for var in PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    http.set_transport(None)
    yield


@pytest.fixture
def server(tmp_path):
    cert, key, der = make_self_signed(tmp_path)
    with TLSServer(cert, key) as srv:
        srv.der = der
        yield srv


def test_fingerprint_normalization():
    assert tls.normalize_fingerprint("ab:cd ef") == "AB:CD:EF"
    assert tls.normalize_fingerprint("ABCDEF") == "AB:CD:EF"


def test_fetch_leaf_certificate_reports_fingerprint_and_subject(server):
    info = tls.fetch_leaf_certificate("127.0.0.1", server.port)
    assert info.sha256 == tls.fingerprint_der(server.der)
    assert "unifi-test.local" in info.subject
    assert info.self_signed
    assert server.requests == []  # TLS handshake only, no HTTP


def test_pinned_connection_succeeds_with_matching_fingerprint(server):
    cfg = UnifiConfig(f"https://127.0.0.1:{server.port}", "tok", "pin", tls.fingerprint_der(server.der))
    with UnifiClient(cfg) as c:
        assert c.list_doors() == [{"id": "d1", "name": "Front"}]
    assert len(server.requests) == 1
    assert server.requests[0]["headers"].get("Authorization") == "Bearer tok"


def test_pinned_connection_rejects_changed_certificate_before_any_http(server):
    wrong = "AA:" * 31 + "AA"
    cfg = UnifiConfig(f"https://127.0.0.1:{server.port}", "tok", "pin", wrong)
    with UnifiClient(cfg) as c:
        with pytest.raises(UnifiError) as exc:
            c.list_doors()
    assert exc.value.kind == "tls"
    assert "certificate has changed" in str(exc.value)
    assert server.requests == []  # no request, so no Authorization header, reached the server


def test_system_verification_rejects_self_signed(server):
    cfg = UnifiConfig(f"https://127.0.0.1:{server.port}", "tok", "system")
    with UnifiClient(cfg) as c:
        with pytest.raises(UnifiError) as exc:
            c.list_doors()
    assert exc.value.kind == "tls"
    assert server.requests == []


def test_ca_mode_accepts_leaf_with_matching_san(tmp_path):
    ca_pem, cert, key, _der = make_ca_and_leaf(tmp_path, san_ips=["127.0.0.1"])
    with TLSServer(cert, key) as srv:
        cfg = UnifiConfig(f"https://127.0.0.1:{srv.port}", "tok", "ca", ca_pem=ca_pem)
        with UnifiClient(cfg) as c:
            assert c.list_doors() == [{"id": "d1", "name": "Front"}]
        assert len(srv.requests) == 1


def test_ca_mode_rejects_hostname_mismatch(tmp_path):
    ca_pem, cert, key, _der = make_ca_and_leaf(tmp_path, san_dns=["other.example"])
    with TLSServer(cert, key) as srv:
        cfg = UnifiConfig(f"https://127.0.0.1:{srv.port}", "tok", "ca", ca_pem=ca_pem)
        with UnifiClient(cfg) as c:
            with pytest.raises(UnifiError) as exc:
                c.list_doors()
        assert exc.value.kind == "tls"
        assert "mismatch" in str(exc.value).lower() or "doesn't match" in str(exc.value).lower() or \
            "not valid for" in str(exc.value).lower()
        assert srv.requests == []


def test_ca_mode_rejects_leaf_from_another_ca(tmp_path):
    other_ca, _c, _k, _d = make_ca_and_leaf(tmp_path, san_ips=["127.0.0.1"], stem="other")
    _ca, cert, key, _der = make_ca_and_leaf(tmp_path, san_ips=["127.0.0.1"])
    with TLSServer(cert, key) as srv:
        cfg = UnifiConfig(f"https://127.0.0.1:{srv.port}", "tok", "ca", ca_pem=other_ca)
        with UnifiClient(cfg) as c:
            with pytest.raises(UnifiError) as exc:
                c.list_doors()
        assert exc.value.kind == "tls"
        assert srv.requests == []


def test_probe_needs_a_confirmed_pin(server):
    assert not probe(f"https://127.0.0.1:{server.port}", "tok", "pin").ok
    assert server.requests == []
    result = probe(f"https://127.0.0.1:{server.port}", "tok", "pin", cert_sha256=tls.fingerprint_der(server.der))
    assert result.ok and result.door_count == 1


def test_probe_reports_connection_error():
    port = closed_port()
    result = probe(f"https://127.0.0.1:{port}", "tok", "pin", cert_sha256="AA:" * 31 + "AA")
    assert not result.ok
    assert "Could not connect" in result.message


# --- the Settings flow against a real server ----------------------------------


@pytest.fixture
def real_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_service, "run_in_background", lambda *a, **k: None)
    app = create_app(str(tmp_path / "data" / "app.db"), start_scheduler=False)
    with TestClient(app, follow_redirects=False) as client:
        configure(app)
        login(client)
        yield client


def _test(client, url, token, tls_mode="pin"):
    page = client.get("/settings/unifi").text
    return client.post("/settings/unifi/test", data={"csrf_token": csrf_from(page), "url": url, "token": token,
                                                     "tls_mode": tls_mode, "ca_pem": ""})


def test_token_is_not_sent_before_the_certificate_is_confirmed(real_admin, server):
    url = f"https://127.0.0.1:{server.port}"
    r = _test(real_admin, url, "secret-token")
    assert r.status_code == 200 and "Trust this certificate" in r.text
    assert tls.fingerprint_der(server.der) in r.text
    assert server.requests == [], "an HTTP request reached the server before confirmation"
    assert get_settings().unifi_base_url != url

    r = real_admin.post("/settings/unifi/confirm", data={"csrf_token": csrf_from(r.text),
                                                         "fingerprint": tls.fingerprint_der(server.der)})
    assert r.status_code == 303, r.text
    assert len(server.requests) == 1
    assert server.requests[0]["headers"].get("Authorization") == "Bearer secret-token"
    s = get_settings()
    assert s.unifi_base_url == url and s.unifi_cert_sha256 == tls.fingerprint_der(server.der)


def test_certificate_swapped_after_confirmation_never_gets_the_token(real_admin, tmp_path, monkeypatch):
    """The admin confirmed certificate A, but by step B the address serves
    certificate B (interception): the pinned handshake fails, no HTTP."""
    _cert_a, _key_a, der_a = make_self_signed(tmp_path, cn="a.local")
    cert_b, key_b, _der_b = make_self_signed(tmp_path, cn="b.local")
    monkeypatch.setattr(tls, "fetch_leaf_certificate", lambda host, port, timeout=10.0: tls.describe_der(der_a))
    with TLSServer(cert_b, key_b) as srv:
        r = _test(real_admin, f"https://127.0.0.1:{srv.port}", "secret-token")
        assert tls.fingerprint_der(der_a) in r.text
        r = real_admin.post("/settings/unifi/confirm", data={"csrf_token": csrf_from(r.text),
                                                             "fingerprint": tls.fingerprint_der(der_a)})
        assert "certificate has changed" in r.text
        assert srv.requests == []
    assert get_settings().unifi_base_url != f"https://127.0.0.1:{srv.port}"


def test_confirmation_is_bound_to_the_session(real_admin, server, tmp_path):
    url = f"https://127.0.0.1:{server.port}"
    r = _test(real_admin, url, "secret-token")
    fp = tls.fingerprint_der(server.der)
    with TestClient(real_admin.app, follow_redirects=False) as other:
        login(other)
        page = other.get("/settings/unifi").text
        r2 = other.post("/settings/unifi/confirm", data={"csrf_token": csrf_from(page), "fingerprint": fp})
        assert "expired" in r2.text
    assert server.requests == []
    assert get_settings().unifi_base_url != url
    del r


def test_retest_keeps_pin_and_changed_certificate_needs_explicit_trust(real_admin, server, monkeypatch):
    url = f"https://127.0.0.1:{server.port}"
    r = _test(real_admin, url, "secret-token")
    real_admin.post("/settings/unifi/confirm", data={"csrf_token": csrf_from(r.text),
                                                     "fingerprint": tls.fingerprint_der(server.der)})
    pinned = get_settings().unifi_cert_sha256

    # Same origin, same certificate, blank token: no confirmation, pin kept.
    r = _test(real_admin, url, "")
    assert r.status_code == 303
    assert get_settings().unifi_cert_sha256 == pinned

    # A different address must not reuse the saved token.
    r = _test(real_admin, f"https://127.0.0.1:{closed_port()}", "")
    assert r.status_code == 400 and "only reused for the same controller address" in r.text

    # Same origin, new certificate: needs "trust the new certificate".
    new = tls.CertInfo(sha256=tls.normalize_fingerprint("cd" * 32), subject="CN=new", issuer="CN=new",
                       not_after="2030-01-01", self_signed=True)
    monkeypatch.setattr(tls, "fetch_leaf_certificate", lambda host, port, timeout=10.0: new)
    resp = _test(real_admin, url, "")
    assert "different" in resp.text and 'name="trust_new"' in resp.text
    before = len(server.requests)
    r = real_admin.post("/settings/unifi/confirm", data={"csrf_token": csrf_from(resp.text),
                                                         "fingerprint": new.sha256})
    assert "trusted certificate was not changed" in r.text
    assert get_settings().unifi_cert_sha256 == pinned
    assert len(server.requests) == before  # the token was not sent
