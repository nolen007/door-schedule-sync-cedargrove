import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app import cf_access

from .conftest import configure

TEAM = "example.cloudflareaccess.com"
AUD = "aud-tag-123"
KID = "key-1"
HEADERS = "Cf-Access-Jwt-Assertion"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwk(key, kid=KID) -> dict:
    nums = key.public_key().public_numbers()
    size = (key.key_size + 7) // 8
    return {"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
            "n": b64(nums.n.to_bytes(size, "big")), "e": b64(nums.e.to_bytes(3, "big"))}


def make_jwt(key=KEY, alg="RS256", kid=KID, **overrides) -> str:
    claims = {"aud": [AUD], "iss": f"https://{TEAM}", "email": "pastor@example.org",
              "exp": time.time() + 600, "iat": time.time()}
    claims.update(overrides)
    head = b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    signing = f"{head}.{body}".encode()
    if alg == "RS256":
        sig = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    else:  # "none" / "HS256": unsigned or garbage signature
        sig = b""
    return f"{head}.{body}.{b64(sig)}"


@pytest.fixture
def cf(app, monkeypatch):
    """Cloudflare Access on, JWKS served from a stub, app configured."""
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setattr(cf_access, "_keys", {})
    monkeypatch.setattr(cf_access, "_fetched_at", 0.0)
    calls = []

    def fake_fetch(team):
        calls.append(team)
        return {"keys": [jwk(KEY)]}

    monkeypatch.setattr(cf_access, "fetch_jwks", fake_fetch)
    configure(app)
    return calls


def assert_in(client, token):
    r = client.get("/", headers={HEADERS: token})
    assert r.status_code == 200, r.status_code
    assert client.get("/").status_code == 200  # session cookie now carries the login


def assert_login_redirect(client, token=None):
    r = client.get("/", headers={HEADERS: token} if token else {})
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")


def test_off_by_default_ignores_jwt(client, app, monkeypatch):
    configure(app)
    monkeypatch.setattr(cf_access, "fetch_jwks", lambda team: pytest.fail("must not fetch"))
    assert_login_redirect(client, make_jwt())


def test_needs_both_team_domain_and_aud(client, app, monkeypatch):
    configure(app)
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setattr(cf_access, "fetch_jwks", lambda team: pytest.fail("must not fetch"))
    assert_login_redirect(client, make_jwt())


def test_valid_jwt_logs_in_with_csrf(client, cf, caplog):
    caplog.set_level("INFO")
    assert_in(client, make_jwt())
    assert 'name="csrf_token"' in client.get("/settings").text
    assert "pastor@example.org" in caplog.text
    assert "eyJ" not in caplog.text  # the JWT itself is never logged


def test_missing_header_uses_normal_login(client, cf):
    assert_login_redirect(client)
    assert cf == []  # nothing fetched without a token


def test_plain_email_header_is_not_trusted(client, cf):
    r = client.get("/", headers={"Cf-Access-Authenticated-User-Email": "pastor@example.org"})
    assert r.status_code == 303


@pytest.mark.parametrize("overrides", [
    {"aud": ["someone-else"]},
    {"aud": "someone-else"},
    {"exp": time.time() - 5},
    {"nbf": time.time() + 600},
    {"iss": "https://evil.cloudflareaccess.com"},
    {"email": None},
    {"email": "no-at-sign"},
])
def test_bad_claims_rejected(client, cf, overrides):
    assert_login_redirect(client, make_jwt(**overrides))


def test_missing_exp_rejected(client, cf):
    token = make_jwt()
    head, body, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    del claims["exp"]
    body = b64(json.dumps(claims).encode())
    signing = f"{head}.{body}".encode()
    sig = b64(KEY.sign(signing, padding.PKCS1v15(), hashes.SHA256()))
    assert_login_redirect(client, f"{head}.{body}.{sig}")


def test_string_aud_matching_is_accepted(client, cf):
    assert_in(client, make_jwt(aud=AUD))


def test_bad_signature_rejected(client, cf):
    assert_login_redirect(client, make_jwt(key=OTHER_KEY))


def test_tampered_payload_rejected(client, cf):
    head, body, sig = make_jwt().split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    claims["email"] = "attacker@example.org"
    assert_login_redirect(client, f"{head}.{b64(json.dumps(claims).encode())}.{sig}")


@pytest.mark.parametrize("alg", ["none", "HS256"])
def test_other_algorithms_rejected(client, cf, alg):
    assert_login_redirect(client, make_jwt(alg=alg))


def test_hs256_signed_with_public_key_rejected(client, cf):
    import hashlib
    import hmac

    head = b64(json.dumps({"alg": "HS256", "kid": KID}).encode())
    body = b64(json.dumps({"aud": [AUD], "iss": f"https://{TEAM}", "email": "a@example.org",
                           "exp": time.time() + 600}).encode())
    sig = b64(hmac.new(json.dumps(jwk(KEY)).encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    assert_login_redirect(client, f"{head}.{body}.{sig}")


def test_garbage_token_rejected(client, cf):
    for token in ("garbage", "a.b.c", "..", "a.b.c.d"):
        assert_login_redirect(client, token)


def test_allowed_email_domains(client, cf, monkeypatch):
    monkeypatch.setenv("CF_ACCESS_ALLOWED_EMAIL_DOMAINS", " Example.ORG, other.com")
    assert_login_redirect(client, make_jwt(email="x@evil.com"))
    assert_login_redirect(client, make_jwt(email="x@sub.example.org"))
    assert_in(client, make_jwt(email="Pastor@EXAMPLE.org"))


def test_unknown_kid_rejected_and_refetch_is_throttled(client, cf):
    assert_login_redirect(client, make_jwt(kid="rotated"))
    assert_login_redirect(client, make_jwt(kid="rotated"))
    assert len(cf) == 1


def test_unknown_kid_refetches_once_when_cache_is_old(client, cf, monkeypatch):
    assert_in(client, make_jwt())
    new = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(cf_access, "fetch_jwks", lambda team: {"keys": [jwk(KEY), jwk(new, "rotated")]})
    monkeypatch.setattr(cf_access, "_fetched_at", time.monotonic() - cf_access.MIN_REFETCH - 1)
    client.cookies.clear()
    assert_in(client, make_jwt(key=new, kid="rotated"))


def test_jwks_fetch_failure_falls_back_to_login(client, cf, monkeypatch):
    def boom(team):
        raise OSError("network down")

    monkeypatch.setattr(cf_access, "fetch_jwks", boom)
    assert_login_redirect(client, make_jwt())
    assert client.get("/login").status_code == 200


def test_jwks_is_cached(client, cf):
    assert_in(client, make_jwt())
    client.cookies.clear()
    assert_in(client, make_jwt())
    assert len(cf) == 1


def test_no_users_means_no_login(client, app, cf):
    from app.db import SessionLocal
    from app.models import User

    db = SessionLocal()
    try:
        db.query(User).delete()
        db.commit()
    finally:
        db.close()
    assert_login_redirect(client, make_jwt())


def test_public_paths_unchanged(client, cf):
    assert client.get("/livez", headers={HEADERS: make_jwt()}).status_code == 200
    assert client.get("/healthz", headers={HEADERS: "junk"}).status_code == 200
