"""Shared Jinja2 environment."""

import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .security import csrf_token, plain_http_exposed

_HERE = os.path.dirname(__file__)
templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))


def static_url(path: str) -> str:
    """/static/<path>?v=<mtime>, so a CSS change is never hidden behind a
    browser's cached copy."""
    full_path = os.path.join(_HERE, "static", path)
    try:
        version = int(os.path.getmtime(full_path))
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


def csrf_input(request) -> Markup:
    return Markup(f'<input type="hidden" name="csrf_token" value="{escape(csrf_token(request))}" />')


def short_id(value: str | None, n: int = 8) -> str:
    if not value:
        return "-"
    return value if len(value) <= n else value[:n] + "…"


def local_time(value: datetime | None, tz_name: str | None = None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Stored timestamps are naive UTC; show them in the configured zone."""
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    if tz_name:
        try:
            value = value.astimezone(ZoneInfo(tz_name))
        except Exception:  # noqa: BLE001
            pass
    return value.strftime(fmt)


templates.env.globals["static_url"] = static_url
templates.env.globals["csrf_input"] = csrf_input
templates.env.filters["short_id"] = short_id
templates.env.globals["local_time"] = local_time


def render(request, name: str, context: dict | None = None, status_code: int = 200):
    from .settings_store import get_settings

    ctx = {"user": getattr(request.state, "user", None), "settings": get_settings(),
           "plain_http_exposed": plain_http_exposed(request)}
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
