"""Google Calendar push notification validation and dispatch."""

import hmac
import logging
import threading
import time

from fastapi import APIRouter, Header, Request, Response

from .. import sync_service
from ..db import SessionLocal
from ..models import CalendarSource, CalendarWatch, DoorCalendar, utcnow
from ..settings_store import get_settings

router = APIRouter(prefix="/webhooks")
log = logging.getLogger("dss.webhooks")
DEBOUNCE_SECONDS = 1.0


class Notifications:
    """One worker batches pending source IDs, including arrivals during a sync."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: set[int] = set()
        self._running = False

    def enqueue(self, source_id: int):
        with self._lock:
            self._pending.add(source_id)
            if not self._running:
                self._running = True
                threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            time.sleep(DEBOUNCE_SECONDS)
            with self._lock:
                if not self._pending:
                    self._running = False
                    return
                pending, self._pending = self._pending, set()
            try:
                with SessionLocal() as db:
                    rows = db.query(DoorCalendar.door_id).join(CalendarSource).filter(
                        DoorCalendar.calendar_id.in_(pending), CalendarSource.enabled.is_(True)
                    ).distinct().all()
                if rows:
                    sync_service.reconcile("webhook", [door_id for (door_id,) in rows])
            except Exception:
                log.exception("Google Calendar notification dispatch failed")


@router.post("/google-calendar")
def google_calendar_webhook(
    request: Request,
    x_goog_channel_token: str | None = Header(default=None),
    x_goog_resource_state: str | None = Header(default=None),
    x_goog_channel_id: str | None = Header(default=None),
    x_goog_resource_id: str | None = Header(default=None),
):
    expected = get_settings().webhook_token or ""
    if not expected or not x_goog_channel_token or not hmac.compare_digest(
        x_goog_channel_token.encode(), expected.encode()
    ):
        return Response(status_code=403)
    if x_goog_resource_state not in {"exists", "not_exists"} or not x_goog_channel_id or not x_goog_resource_id:
        return Response(status_code=200)

    with SessionLocal() as db:
        watch = db.query(CalendarWatch).join(CalendarSource).filter(
            CalendarWatch.channel_id == x_goog_channel_id,
            CalendarWatch.resource_id == x_goog_resource_id,
            CalendarWatch.expiration > utcnow(),
            CalendarSource.enabled.is_(True),
            CalendarSource.type == "google_sa",
        ).first()
        if watch is not None:
            request.app.state.google_notifications.enqueue(watch.calendar_source_id)
    return Response(status_code=200)
