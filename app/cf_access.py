"""Optional Cloudflare Access trusted login (see README, "Cloudflare Access").

Validates the Cf-Access-Jwt-Assertion header: RS256 only, signature checked
against the team's published keys, plus exp/nbf, audience, issuer and an
email claim. Returns the email or None; any failure means "not signed in via
Access", and the normal login applies."""

import base64
import json
import logging
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import config, http

log = logging.getLogger(__name__)

HEADER = "Cf-Access-Jwt-Assertion"
JWKS_TTL = 3600.0
MIN_REFETCH = 30.0  # unknown kids can't make us hit Cloudflare more often than this

_lock = threading.Lock()
_keys: dict[str, dict] = {}
_fetched_at = 0.0


def fetch_jwks(team_domain: str) -> dict:
    with http.make_client(timeout=5.0) as client:
        r = client.get(f"https://{team_domain}/cdn-cgi/access/certs")
        r.raise_for_status()
        return r.json()


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _refresh(team_domain: str) -> None:
    global _keys, _fetched_at
    _fetched_at = time.monotonic()  # also throttles retries after a failure
    _keys = {k["kid"]: k for k in fetch_jwks(team_domain).get("keys", []) if k.get("kid")}


def _key_for(kid: str, team_domain: str) -> dict | None:
    with _lock:
        age = time.monotonic() - _fetched_at
        if _fetched_at == 0.0 or age > JWKS_TTL:
            _refresh(team_domain)
        elif kid not in _keys and age > MIN_REFETCH:
            _refresh(team_domain)
        return _keys.get(kid)


def _public_key(jwk: dict) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise ValueError("not an RSA key")
    n, e = (int.from_bytes(_b64(jwk[f]), "big") for f in ("n", "e"))
    return rsa.RSAPublicNumbers(e, n).public_key()


def verified_email(token: str) -> str | None:
    """The email in a valid Access JWT, else None."""
    team, aud = config.cf_access_team_domain(), config.cf_access_aud()
    if not (team and aud):
        return None
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(head_b64))
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            return None
        jwk = _key_for(header["kid"], team)
        if jwk is None:
            return None
        _public_key(jwk).verify(
            _b64(sig_b64), f"{head_b64}.{body_b64}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        claims = json.loads(_b64(body_b64))
        now = time.time()
        if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= now:
            return None
        if "nbf" in claims and (not isinstance(claims["nbf"], (int, float)) or claims["nbf"] > now):
            return None
        claim_aud = claims.get("aud")
        if aud not in (claim_aud if isinstance(claim_aud, list) else [claim_aud]):
            return None
        if claims.get("iss") != f"https://{team}":
            return None
        email = claims.get("email")
        if not isinstance(email, str) or email.count("@") != 1 or not email.split("@")[0]:
            return None
        allowed = config.cf_access_allowed_email_domains()
        if allowed and email.rsplit("@", 1)[1].lower() not in allowed:
            return None
        return email
    except InvalidSignature:
        return None
    except Exception as exc:  # malformed token, unreachable/odd JWKS, ...
        log.warning("Cloudflare Access JWT not accepted: %s", type(exc).__name__)
        return None
