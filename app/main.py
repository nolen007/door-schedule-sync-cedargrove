"""App factory. Run with uvicorn --factory app.main:create_app --no-proxy-headers."""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import PlainTextResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from . import bootstrap, config, db, locks, scheduler, settings_store
from .models import User
from .routes import adhoc, auth, calendars, dashboard, doors, google, health, internal_api, settings, setup, webhook
from .security import (
    AuthGateMiddleware, MultipartGateMiddleware, RateLimiter, SecurityHeadersMiddleware, add_security_headers,
    csrf_protect,
)

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)  # otherwise logs every job run


def create_app(database_path: str | None = None, start_scheduler: bool = True) -> FastAPI:
    path = database_path or config.database_path()
    state = bootstrap.init(path)
    db.init_engine(path)
    current = settings_store.ensure_row()
    bootstrap.state.install_id = current.install_id
    with db.SessionLocal() as session:
        if not current.setup_complete and session.query(User).first() is None:
            bootstrap.announce_setup_code(bootstrap.new_setup_code())

    # One app instance (one scheduler) per data directory.
    guard = locks.instance_guard() if start_scheduler else None

    @asynccontextmanager
    async def lifespan(_app):
        if start_scheduler:
            scheduler.start()
        yield
        if start_scheduler:
            scheduler.shutdown()
        if guard is not None:
            guard.close()

    app = FastAPI(title="Door Schedule Sync", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  max_body_size=1024 * 1024)
    app.state.google_notifications = webhook.Notifications()
    app.state.login_limiter = RateLimiter(max_attempts=5, window=15 * 60)
    app.state.setup_limiter = RateLimiter(max_attempts=10, window=15 * 60)

    # Order matters: the last middleware added runs first, so sessions are
    # loaded before the auth gate looks at them.
    app.add_middleware(MultipartGateMiddleware)
    app.add_middleware(AuthGateMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=state.session_secret,
        session_cookie="dss_session",
        max_age=14 * 24 * 3600,
        same_site="lax",
        # COOKIE_SECURE=1 when the app is reached over HTTPS (see README).
        https_only=config.cookie_secure(),
    )
    # Outside the auth gate and sessions, so the gate's redirects get the headers too.
    app.add_middleware(SecurityHeadersMiddleware)
    proxies = config.trusted_proxies()
    if proxies:
        # Outermost: rewrites client IP and scheme from X-Forwarded-* but
        # only for requests that come from a listed proxy.
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=proxies)

    app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")

    protected = [Depends(csrf_protect)]
    app.include_router(health.router)
    app.include_router(webhook.router)
    if config.internal_api_key():
        # No CSRF dependency: there is no session; the router checks its own key header.
        app.include_router(internal_api.router)
    for module in (auth, setup, dashboard, doors, calendars, google, adhoc, settings):
        app.include_router(module.router, dependencies=protected)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        if exc.status_code == 403 and "CSRF" in str(exc.detail):
            return PlainTextResponse(str(exc.detail), status_code=403)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception):
        # Unhandled errors are answered outside the middleware stack, so add the headers here.
        response = PlainTextResponse("Internal Server Error", status_code=500)
        add_security_headers(response.headers, request.url.scheme == "https")
        return response

    return app
