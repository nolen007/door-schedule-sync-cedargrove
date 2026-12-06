"""A cancel and the ad-hoc lifecycle job working on the same window at once."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app import db as app_db
from app import scheduler, sync_service
from app.db import SessionLocal
from app.models import AdHocStatus, AdHocWindow
from app.routes.adhoc import cancel_window

from .conftest import add_door


def _add_window(status: str, start: timedelta, end: timedelta) -> int:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    door_id = add_door(managed=True)
    with SessionLocal() as db:
        window = AdHocWindow(door_id=door_id, start_time=now + start, end_time=now + end, status=status)
        db.add(window)
        db.commit()
        return window.id


@pytest.mark.parametrize(("status", "end"), [
    (AdHocStatus.pending.value, timedelta(hours=1)),      # about to become applied
    (AdHocStatus.pending.value, timedelta(minutes=-1)),   # about to become reverted
    (AdHocStatus.applied.value, timedelta(minutes=-1)),   # about to become reverted
])
def test_cancel_between_lifecycle_read_and_write_wins(admin, monkeypatch, status, end):
    window_id = _add_window(status, timedelta(hours=-1), end)
    checks = []
    monkeypatch.setattr(sync_service, "check_doors", lambda *args, **kwargs: checks.append(kwargs))
    cancelled = []

    def cancel_first(conn, cursor, statement, parameters, context, executemany):
        # Runs after the lifecycle job has read the window, just before its
        # first write: cancel the window from another session.
        if cancelled or not statement.startswith("UPDATE adhoc_windows"):
            return
        cancelled.append(None)  # set first: the cancel is an UPDATE too
        with SessionLocal() as other:
            cancelled[0] = cancel_window(other, other.get(AdHocWindow, window_id))

    event.listen(app_db.engine, "before_cursor_execute", cancel_first)
    try:
        changed = scheduler.process_adhoc_lifecycle()
    finally:
        event.remove(app_db.engine, "before_cursor_execute", cancel_first)

    assert cancelled == [True]
    with SessionLocal() as db:
        assert db.get(AdHocWindow, window_id).status == AdHocStatus.cancelled.value
    assert changed == set()
    assert checks == []


def test_cancel_with_stale_window_leaves_a_finished_one_alone(admin):
    window_id = _add_window(AdHocStatus.applied.value, timedelta(hours=-1), timedelta(hours=1))
    with SessionLocal() as db:
        stale = db.get(AdHocWindow, window_id)
        with SessionLocal() as other:
            other.get(AdHocWindow, window_id).status = AdHocStatus.reverted.value
            other.commit()
        assert cancel_window(db, stale) is False
        assert stale.status == AdHocStatus.reverted.value
    with SessionLocal() as db:
        assert db.get(AdHocWindow, window_id).status == AdHocStatus.reverted.value
