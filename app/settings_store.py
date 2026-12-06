"""Read/write the single app_settings row.

`get_settings()` returns a detached copy; it's re-read from SQLite on every
call (cheap) so a change saved on the Settings page is seen everywhere at
once, including the background scheduler thread.
"""

import os
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .db import SessionLocal
from .models import AppSettings


def ensure_row() -> AppSettings:
    db = SessionLocal()
    try:
        row = db.get(AppSettings, 1)
        if row is None:
            row = AppSettings(
                id=1,
                setup_complete=False,
                timezone=guess_timezone(),
                sync_interval_minutes=5,
                unifi_tls_mode="pin",
                # Random per install: Google echoes it back on every push
                # notification and the webhook rejects anything else.
                webhook_token=secrets.token_urlsafe(32),
                install_id=secrets.token_hex(4),
            )
            db.add(row)
            db.commit()
        db.refresh(row)
        db.expunge(row)
        return row
    finally:
        db.close()


def get_settings() -> AppSettings:
    db = SessionLocal()
    try:
        row = db.get(AppSettings, 1)
        if row is None:
            db.close()
            return ensure_row()
        db.expunge(row)
        return row
    finally:
        db.close()


def update_settings(**values) -> AppSettings:
    db = SessionLocal()
    try:
        row = db.get(AppSettings, 1)
        for key, value in values.items():
            if not hasattr(AppSettings, key):
                raise AttributeError(key)
            setattr(row, key, value)
        db.commit()
        db.refresh(row)
        db.expunge(row)
        return row
    finally:
        db.close()


def is_valid_timezone(name: str) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def timezone_choices() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/"))) + ["UTC"]


def guess_timezone() -> str:
    """Best guess for the server's timezone: TZ env var, /etc/timezone,
    the /etc/localtime symlink, else UTC. (The setup wizard also offers the
    browser's own timezone, which is usually the better guess when the app
    runs in a container.)"""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        with open("/etc/timezone") as fh:
            candidates.append(fh.read().strip())
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for c in candidates:
        if c and is_valid_timezone(c):
            return c
    return "UTC"
