"""Background jobs (APScheduler, in-process)."""

import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import update

from . import calendars, sync_service
from .db import SessionLocal
from .models import AdHocStatus, AdHocWindow, CalendarSource, CalendarWatch
from .settings_store import get_settings, update_settings

log = logging.getLogger("dss.scheduler")
scheduler: BackgroundScheduler | None = None

ADHOC_CHECK_SECONDS = 60
DOOR_CHECK_SECONDS = 60
WATCH_RENEW_HOURS = 12
_watch_lock = threading.RLock()


def reconcile_all_job(trigger: str = "poll"):
    if get_settings().setup_complete:
        sync_service.reconcile(trigger=trigger)


def process_adhoc_lifecycle(now: datetime | None = None) -> set[int]:
    """Move ad-hoc windows pending -> applied -> reverted (for display) and
    check a door right away when one of its windows starts or ends."""
    settings = get_settings()
    if not settings.setup_complete:
        return set()
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    changed: set[int] = set()
    db = SessionLocal()
    try:
        active = db.query(AdHocWindow).filter(
            AdHocWindow.status.in_([AdHocStatus.pending.value, AdHocStatus.applied.value])
        )
        for w in active.all():
            if now_utc >= w.end_time:
                status = AdHocStatus.reverted.value
            elif w.start_time <= now_utc and w.status == AdHocStatus.pending.value:
                status = AdHocStatus.applied.value
            else:
                continue
            # Only if the status is still the one read: a cancel committed
            # since then must not be overwritten.
            result = db.execute(
                update(AdHocWindow)
                .where(AdHocWindow.id == w.id, AdHocWindow.status == w.status)
                .values(status=status)
            )
            if result.rowcount == 1:
                changed.add(w.door_id)
        db.commit()
    finally:
        db.close()
    if changed:
        sync_service.check_doors(trigger="adhoc", only_door_ids=sorted(changed), wait=True)
    return changed


def door_check_job():
    if get_settings().setup_complete:
        sync_service.check_doors()


def rotate_webhook_token():
    with _watch_lock:
        update_settings(webhook_token=secrets.token_urlsafe(32))
        with SessionLocal() as db:
            db.query(CalendarWatch).delete()
            db.commit()
        renew_calendar_watches()


def renew_calendar_watches():
    with _watch_lock:
        _renew_calendar_watches()


def _renew_calendar_watches():
    """Google push notifications (Advanced). Only when a public base URL is
    set; otherwise polling alone is used."""
    settings = get_settings()
    if not settings.setup_complete or not settings.public_base_url:
        return
    tz = ZoneInfo(settings.timezone or "UTC")
    webhook_url = f"{settings.public_base_url.rstrip('/')}/webhooks/google-calendar"
    soon = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=WATCH_RENEW_HOURS * 2)
    db = SessionLocal()
    try:
        sources = db.query(CalendarSource).filter(
            CalendarSource.type == "google_sa", CalendarSource.enabled.is_(True)
        )
        for src in sources.all():
            watch = db.query(CalendarWatch).filter(CalendarWatch.calendar_source_id == src.id).first()
            if watch and watch.expiration and watch.expiration > soon:
                continue
            try:
                provider = calendars.build_provider(src, tz)
                result = provider.watch(webhook_url, settings.webhook_token)
                channel = result.get("id")
                resource = result.get("resourceId")
                if not all(isinstance(value, str) and value for value in (channel, resource)):
                    raise ValueError("Google returned an incomplete watch.")
                expiration = datetime.fromtimestamp(int(result["expiration"]) / 1000, tz=timezone.utc).replace(
                    tzinfo=None
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("could not register Google push channel for %s: %s", src.name, exc)
                continue
            if watch is None:
                watch = CalendarWatch(calendar_source_id=src.id, channel_id="", resource_id="")
                db.add(watch)
            watch.channel_id = channel
            watch.resource_id = resource
            watch.expiration = expiration
        db.commit()
    finally:
        db.close()


def start():
    global scheduler
    if scheduler is not None:
        return
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        reconcile_all_job,
        "interval",
        minutes=max(1, settings.sync_interval_minutes or 5),
        id="reconcile_all",
        max_instances=1,
        coalesce=True,
    )
    # Right after start: read calendars and check every door (a hold this app
    # set before a restart is recognised, renewed or ended as needed).
    scheduler.add_job(reconcile_all_job, "date", run_date=datetime.now(timezone.utc) + timedelta(seconds=10),
                      args=["startup"], id="startup_cleanup")
    scheduler.add_job(process_adhoc_lifecycle, "interval", seconds=ADHOC_CHECK_SECONDS, id="adhoc_lifecycle",
                      max_instances=1, coalesce=True)
    # Every minute: is each door inside an unlock window right now? Unlocks
    # are short and self-expiring, so this is what keeps them going.
    scheduler.add_job(door_check_job, "interval", seconds=DOOR_CHECK_SECONDS, id="door_check",
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20), max_instances=1,
                      coalesce=True)
    scheduler.add_job(renew_calendar_watches, "interval", hours=WATCH_RENEW_HOURS, id="renew_watches",
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30), max_instances=1,
                      coalesce=True)
    scheduler.start()


def shutdown():
    global scheduler
    if scheduler is not None:
        scheduler.shutdown(wait=False)
        scheduler = None


def apply_interval_changes():
    if scheduler is None:
        return
    minutes = max(1, get_settings().sync_interval_minutes or 5)
    scheduler.reschedule_job("reconcile_all", trigger="interval", minutes=minutes)
