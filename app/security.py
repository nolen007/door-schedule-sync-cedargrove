"""Login, sessions, CSRF and login rate limiting."""

import hmac
import logging
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from urllib.parse import quote

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Request
from python_multipart.multipart import parse_options_header
from sqlalchemy import update
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse

from . import cf_access, config
from .db import SessionLocal
from .models import User, utcnow
from .settings_store import get_settings

log = logging.getLogger(__name__)

_hasher = PasswordHasher()

MIN_PASSWORD_LENGTH = 10


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def burn_password_check(password: str) -> None:
    """Take as long as a real check, so unknown usernames aren't revealed by timing."""
    verify_password(_DUMMY_HASH, password)


def check_new_password(password: str, confirm: str) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if password != confirm:
        return "Passwords don't match."
    return None


# --- sessions -------------------------------------------------------------


def login_session(request: Request, user: User) -> None:
    request.session.clear()
    request.session["uid"] = user.id
    request.session["ver"] = user.session_version
    request.session["csrf"] = secrets.token_urlsafe(32)


def logout_session(request: Request) -> None:
    """End the session. The cookie is signed, not stored server-side, so
    clearing it in this browser isn't enough: a copied cookie would stay
    valid until it expires. Bumping the user's session_version revokes
    every cookie issued before now (this signs the user out everywhere)."""
    uid = request.session.get("uid")
    if uid:
        db = SessionLocal()
        try:
            db.execute(update(User).where(User.id == uid, User.session_version == request.session.get("ver")).values(
                session_version=User.session_version + 1
            ))
            db.commit()
        finally:
            db.close()
    request.session.clear()


def session_user(request: Request) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    db = SessionLocal()
    try:
        user = db.get(User, uid)
        if user is None or user.session_version != request.session.get("ver"):
            return None
        db.expunge(user)
        return user
    finally:
        db.close()


def record_login(user_id: int) -> None:
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user:
            user.last_login_at = utcnow()
            db.commit()
    finally:
        db.close()


# --- CSRF -----------------------------------------------------------------


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def csrf_protect(request: Request) -> None:
    """Router dependency: every state-changing request must carry the
    session's CSRF token, as form field csrf_token or X-CSRF-Token header."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    expected = request.session.get("csrf")
    sent = request.headers.get("x-csrf-token")
    if not sent:
        content_type = request.headers.get("content-type", "")
        if "form" in content_type:
            form = await request.form()
            sent = form.get("csrf_token")
    if not expected or not sent or not hmac.compare_digest(str(sent).encode(), str(expected).encode()):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token. Reload the page and try again.")


# --- rate limiting --------------------------------------------------------


class RateLimiter:
    """Allow `max_attempts` failures per key within `window` seconds."""

    def __init__(self, max_attempts: int = 5, window: float = 15 * 60):
        self.max_attempts = max_attempts
        self.window = window
        self._failures: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()
        self.verifications = threading.BoundedSemaphore(4)

    def _prune(self, key: str, now: float) -> deque:
        q = self._failures[key]
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def retry_after(self, key: str) -> int:
        """Seconds until another attempt is allowed (0 = allowed now)."""
        now = time.monotonic()
        with self._lock:
            q = self._prune(key, now)
            if len(q) < self.max_attempts:
                return 0
            return max(1, int(q[0] + self.window - now))

    def reserve(self, key: str) -> int:
        """Charge an attempt before starting password verification."""
        with self._lock:
            now = time.monotonic()
            for old_key in list(self._failures):
                if not self._prune(old_key, now):
                    del self._failures[old_key]
            attempts = self._failures[key]
            if len(attempts) >= self.max_attempts:
                return max(1, int(attempts[0] + self.window - now))
            attempts.append(now)
            return 0

    def refund(self, key: str) -> None:
        """Give back an attempt reserved by reserve() that never checked a password."""
        with self._lock:
            attempts = self._failures.get(key)
            if attempts:
                attempts.pop()
                if not attempts:
                    del self._failures[key]

    def fail(self, key: str) -> None:
        with self._lock:
            self._failures[key].append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --- gate: setup first, then login ----------------------------------------

PUBLIC_PREFIXES = ("/static/", "/healthz", "/livez", "/webhooks/")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PLAIN_HTTP_REFUSED = (
    "Refused: this page was sent over plain HTTP from another machine, so the password or token in it would "
    "cross the network unencrypted. Open the app through HTTPS (see the README's HTTPS section), or set "
    "ALLOW_PLAIN_HTTP=1 if you accept that risk on a trusted network."
)


def plain_http_exposed(request: Request) -> bool:
    """True when the browser reached the app over plain HTTP by a name
    other than this machine (e.g. http://192.168.1.50:8080)."""
    if request.url.scheme == "https" or config.allow_plain_http():
        return False
    return (request.url.hostname or "").strip("[]").lower() not in LOCAL_HOSTS
SETUP_ALLOWED = ("/setup", "/login", "/logout")


def _is(path: str, prefixes) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in prefixes)


def _cf_access_login(request: Request) -> User | None:
    """With Cloudflare Access on, a valid Access JWT signs in the first
    (admin) user. Only the signed JWT is trusted, never a plain email header."""
    token = request.headers.get(cf_access.HEADER)
    email = cf_access.verified_email(token) if token else None
    if email is None:
        return None
    db = SessionLocal()
    try:
        user = db.query(User).order_by(User.id).first()
        if user is None:
            return None
        db.expunge(user)
    finally:
        db.close()
    login_session(request, user)
    log.info("Cloudflare Access login for %s", email)
    return user


class AuthGateMiddleware(BaseHTTPMiddleware):
    """Until setup is finished every page redirects to /setup. Afterwards
    every page except /login, /healthz, /livez, /static, the webhook and the
    internal API (/internal/, which checks its own key) needs a logged-in
    user."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        request.state.user = None
        if path.startswith("/internal/"):
            # With the API disabled nothing is mounted here, so it's a 404.
            if config.internal_api_key() and not get_settings().setup_complete:
                return JSONResponse({"detail": "setup not complete"}, status_code=503)
            return await call_next(request)
        if request.method == "POST" and not path.startswith("/webhooks/") and plain_http_exposed(request):
            return PlainTextResponse(PLAIN_HTTP_REFUSED, status_code=403)
        if _is(path, PUBLIC_PREFIXES):
            if path.startswith("/webhooks/") and not get_settings().setup_complete:
                return JSONResponse({"detail": "setup not complete"}, status_code=503)
            return await call_next(request)

        settings = get_settings()
        request.state.user = session_user(request)
        if not settings.setup_complete:
            if _is(path, SETUP_ALLOWED):
                return await call_next(request)
            return RedirectResponse("/setup", status_code=303)

        if request.state.user is None and path != "/logout" and config.cf_access_enabled():
            request.state.user = await run_in_threadpool(_cf_access_login, request)

        if path.startswith("/setup"):
            return RedirectResponse("/", status_code=303)
        if path in ("/login", "/logout"):
            return await call_next(request)
        if request.state.user is None:
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query
            if request.method != "GET":
                target = "/"
            return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)
        return await call_next(request)


def safe_next(value: str | None) -> str:
    """Only allow local redirects after login."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


# Only the Google service-account key upload forms use multipart.
_MULTIPART_UPLOAD = re.compile(r"(?:/setup)?/google/(?:new|[0-9]+/settings)")


class MultipartGateMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            content_type, _ = parse_options_header(Headers(scope=scope).get("content-type"))
            if content_type.startswith(b"multipart/") and (
                scope["method"] != "POST" or not _MULTIPART_UPLOAD.fullmatch(scope["path"])
            ):
                await PlainTextResponse("Unsupported Media Type", status_code=415)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# --- browser security headers ---------------------------------------------

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
HSTS = "max-age=31536000"


def add_security_headers(headers: MutableHeaders, https: bool) -> None:
    """Set the browser security headers, leaving any a route set itself."""
    for name, value in SECURITY_HEADERS.items():
        if name not in headers:
            headers[name] = value
    if https and "Strict-Transport-Security" not in headers:
        headers["Strict-Transport-Security"] = HSTS


class SecurityHeadersMiddleware:
    """Pure ASGI, so it covers every response: pages, static files, JSON,
    redirects and errors. Add it inside the proxy-headers middleware so the
    scheme it sees is the one the browser used (HSTS only over HTTPS)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        https = scope.get("scheme") == "https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                add_security_headers(MutableHeaders(scope=message), https)
            await send(message)

        await self.app(scope, receive, send_with_headers)
