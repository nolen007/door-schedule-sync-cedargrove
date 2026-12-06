"""UniFi connection test + certificate trust, shared by the setup wizard
(/setup/unifi) and the Settings page (/settings/unifi).

Certificate setup is two steps, so the API
token never reaches a server the admin hasn't confirmed:

  A. Test: connect WITHOUT credentials, read the leaf certificate and show
     its fingerprint. The token is kept server-side (encrypted) and a
     confirmation is created that is bound to this browser session, the
     exact origin and that fingerprint, and expires after 10 minutes.
  B. Confirm: only now is the token sent (GET /doors), over a connection
     pinned to the confirmed fingerprint. If the server presents anything
     else, the TLS handshake fails before any HTTP is sent.

Re-testing the same origin whose certificate is already trusted skips the
confirmation and keeps the pin. A different certificate for the same
origin needs the explicit "trust the new certificate" box. The stored
token is only reused for the same origin; a new address needs the token
to be entered again.

CA and system modes additionally verify the certificate chain and hostname.
"""

import hashlib
import hmac
import secrets
import ssl
import time
from datetime import timedelta

from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import or_, update

from .. import crypto, tls
from ..db import SessionLocal
from ..models import AppSettings, utcnow
from ..settings_store import get_settings, update_settings
from ..templating import render
from ..unifi_client import normalize_base_url, probe

TLS_MODES = ("pin", "ca", "system")
CONFIRM_TTL = timedelta(minutes=10)
SESSION_KEY = "unifi_confirm"

_CLEAR_PENDING = dict(
    pending_unifi_url=None,
    pending_unifi_token_enc=None,
    pending_tls_mode=None,
    pending_ca_pem=None,
    pending_cert_sha256=None,
    pending_cert_subject=None,
    pending_nonce_hash=None,
    pending_expires_at=None,
    pending_seq=None,
)

NEWER_SAVED = ("A newer connection test was saved while this one was running, so this one was not applied. "
               "Check the connection below and test again if needed.")


def _next_seq() -> int:
    return time.time_ns()


def _nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def _ctx(base: str, wizard: bool, **extra) -> dict:
    s = get_settings()
    ctx = {
        "base": base,
        "wizard": wizard,
        "step": 2,
        "has_token": bool(s.unifi_api_token_enc),
        "values": {
            "url": s.unifi_base_url or "",
            "tls_mode": s.unifi_tls_mode or "pin",
            "ca_pem": s.unifi_ca_pem or "",
        },
        "current": s,
        "error": None,
    }
    ctx.update(extra)
    return ctx


def show_form(request: Request, base: str, wizard: bool, **extra):
    return render(request, "unifi_connect.html", _ctx(base, wizard, **extra))


def _save(seq: int, url: str, token: str, tls_mode: str, ca_pem: str | None = None,
          cert_sha256: str | None = None, cert_subject: str | None = None) -> bool:
    """Save the connection unless a newer test (higher seq) already saved
    one. Clears a pending confirmation only if it isn't newer than this."""
    with SessionLocal() as db:
        saved = db.execute(update(AppSettings).where(
            AppSettings.id == 1,
            or_(AppSettings.unifi_saved_seq.is_(None), AppSettings.unifi_saved_seq < seq),
        ).values(
            unifi_base_url=url,
            unifi_api_token_enc=crypto.encrypt(token),
            unifi_tls_mode=tls_mode,
            unifi_ca_pem=ca_pem if tls_mode == "ca" else None,
            unifi_cert_sha256=cert_sha256,
            unifi_cert_subject=cert_subject,
            unifi_saved_seq=seq,
        )).rowcount
        if saved:
            db.execute(update(AppSettings).where(
                AppSettings.id == 1,
                or_(AppSettings.pending_seq.is_(None), AppSettings.pending_seq <= seq),
            ).values(**_CLEAR_PENDING))
        db.commit()
    return bool(saved)


def test_connection(request: Request, base: str, wizard: bool, next_url: str, url: str, token: str,
                    tls_mode: str, ca_pem: str, fetch_cert=None):
    seq = _next_seq()
    s = get_settings()
    values = {"url": url.strip(), "tls_mode": tls_mode, "ca_pem": ca_pem}
    request.session.pop(SESSION_KEY, None)

    def fail(message: str, **extra):
        return render(request, "unifi_connect.html", _ctx(base, wizard, values=values, error=message, **extra),
                      status_code=400)

    if tls_mode not in TLS_MODES:
        return fail("Choose how to verify the controller's certificate.")
    try:
        url = normalize_base_url(url)
    except ValueError as exc:
        return fail(str(exc))
    values["url"] = url

    token = token.strip()
    if not token and s.unifi_api_token_enc:
        if s.unifi_base_url != url:
            return fail("Enter the API token. The saved token is only reused for the same controller address.")
        try:
            token = crypto.decrypt(s.unifi_api_token_enc)
        except crypto.SecretUnreadable as exc:
            return fail(str(exc))
    if not token:
        return fail("Enter the API token.")

    ca_pem = (ca_pem or "").strip()
    if tls_mode == "ca":
        if not ca_pem:
            return fail("Paste the CA certificate (PEM) to verify against.")
        try:
            ssl.create_default_context(cadata=ca_pem)
        except (ssl.SSLError, ValueError) as exc:
            return fail(f"That CA certificate could not be read: {exc}")

    # Step A: certificate only, no credentials.
    fetch_cert = fetch_cert or tls.fetch_leaf_certificate
    try:
        host, port = tls.host_port(url)
        cert = fetch_cert(host, port)
    except (OSError, ValueError) as exc:
        return fail(f"Could not connect to {url} to read its certificate: {exc}. Check the address and that port "
                    "12445 is reachable from this server.")

    same_origin_pinned = s.unifi_base_url == url and bool(s.unifi_cert_sha256)
    same_cert = same_origin_pinned and hmac.compare_digest(s.unifi_cert_sha256, cert.sha256)
    same_verification = s.unifi_tls_mode == tls_mode and (tls_mode != "ca" or s.unifi_ca_pem == ca_pem)
    if same_cert and same_verification:
        result = probe(url, token, tls_mode, ca_pem or None, s.unifi_cert_sha256)
        if not result.ok:
            return fail(result.message, cert=cert)
        if not _save(seq, url, token, tls_mode, ca_pem or None, s.unifi_cert_sha256, cert.subject):
            return show_form(request, base, wizard, error=NEWER_SAVED)
        return RedirectResponse(next_url, status_code=303)

    nonce = secrets.token_urlsafe(24)
    update_settings(
        pending_unifi_url=url,
        pending_unifi_token_enc=crypto.encrypt(token),
        pending_tls_mode=tls_mode,
        pending_ca_pem=ca_pem or None,
        pending_cert_sha256=cert.sha256,
        pending_cert_subject=cert.subject,
        pending_nonce_hash=_nonce_hash(nonce),
        pending_expires_at=utcnow() + CONFIRM_TTL,
        pending_seq=seq,
    )
    request.session[SESSION_KEY] = nonce
    return render(request, "unifi_confirm.html", {
        "base": base, "wizard": wizard, "step": 2, "url": url, "cert": cert,
        "changed": same_origin_pinned and not same_cert, "previous": s.unifi_cert_sha256 if same_origin_pinned else None,
        "new_origin": bool(s.unifi_base_url) and s.unifi_base_url != url, "previous_url": s.unifi_base_url,
        "error": None,
    })


def confirm(request: Request, base: str, wizard: bool, next_url: str, fingerprint: str, trust_new: bool = False):
    s = get_settings()
    nonce = request.session.pop(SESSION_KEY, None)

    def expired():
        return show_form(request, base, wizard,
                         error="The connection test expired, was started elsewhere, or the certificate changed. "
                               "Test the connection again.")

    if (
        not isinstance(nonce, str)
        or not s.pending_nonce_hash
        or not hmac.compare_digest(_nonce_hash(nonce).encode(), s.pending_nonce_hash.encode())
        or not s.pending_expires_at
        or s.pending_expires_at < utcnow()
        or not s.pending_cert_sha256
        or not s.pending_unifi_url
        or not hmac.compare_digest(tls.normalize_fingerprint(fingerprint or "").encode(),
                                   s.pending_cert_sha256.encode())
    ):
        return expired()

    replacing = (s.unifi_base_url == s.pending_unifi_url
                 and bool(s.unifi_cert_sha256) and s.unifi_cert_sha256 != s.pending_cert_sha256)
    if replacing and not trust_new:
        return show_form(request, base, wizard,
                         error="The certificate is different from the one trusted before. Test again and tick "
                               "'trust the new certificate' if it was replaced on purpose. The trusted certificate "
                               "was not changed.")
    with SessionLocal() as db:
        consumed = db.execute(update(AppSettings).where(
            AppSettings.id == 1,
            AppSettings.pending_nonce_hash == s.pending_nonce_hash,
            AppSettings.pending_expires_at >= utcnow(),
        ).values(**_CLEAR_PENDING)).rowcount
        db.commit()
    if not consumed:
        return expired()
    try:
        token = crypto.decrypt(s.pending_unifi_token_enc)
    except crypto.SecretUnreadable:
        return expired()

    # Step B: the token's first trip, pinned to the confirmed certificate.
    result = probe(s.pending_unifi_url, token, s.pending_tls_mode, s.pending_ca_pem, s.pending_cert_sha256)
    if not result.ok:
        return show_form(request, base, wizard, error=result.message)
    switched = bool(s.unifi_base_url) and s.unifi_base_url != s.pending_unifi_url
    if not _save(s.pending_seq or 0, s.pending_unifi_url, token, s.pending_tls_mode, s.pending_ca_pem,
                 s.pending_cert_sha256, s.pending_cert_subject):
        return show_form(request, base, wizard, error=NEWER_SAVED)
    if switched:
        flag_doors_for_new_controller()
    return RedirectResponse(next_url, status_code=303)


PREVIOUS_CONTROLLER_NOTE = (
    "This door was recorded under a previous UniFi controller. Discover doors on the new controller. "
    "Nothing was changed on the previous controller: its door unlock schedules keep the hours this app last "
    "wrote, so check them there if that controller is still in use."
)


def flag_doors_for_new_controller() -> int:
    """Leave doors unmanaged locally after the controller address changes.

    Does not contact the previous controller. The next discovery against the
    new controller is required before any door is managed again.
    """
    from ..models import Door

    with SessionLocal() as db:
        doors = db.query(Door).all()
        for door in doors:
            door.managed = False
            door.source_failure_streak = 0
            door.present_in_unifi = False
            # The unlock schedule lives on the previous controller; forget it
            # there (not contacted).
            door.unlock_schedule_id = None
            door.unlock_schedule_original = None
            door.last_pushed_week = None
            door.attention = PREVIOUS_CONTROLLER_NOTE
        db.commit()
        return len(doors)
