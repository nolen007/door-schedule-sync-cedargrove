"""Reconcile and door checks.

Mechanism (as in the original door-schedule-sync on main): each managed
door's unlock schedule in UniFi Access gets its whole weekly grid rewritten,
recomputed from scratch from the baseline hours, calendar events and ad-hoc
windows. The controller unlocks and locks the door from that schedule by
itself. Badge access (access policies) is never touched.

Two jobs keep each managed door right:

  * reconcile (every sync interval, and right away after a change): reads
    the calendars, caches each calendar's upcoming, already-widened event
    intervals on the door, then checks every door against the controller
    (read, write if different, read back).
  * door check (every minute, see app/scheduler.py): no calendar I/O.
    Recomputes each door's grid from stored data and writes it only if it
    changed (an ad-hoc window started or ended, an event ended, a calendar
    went stale).

Fail-safe toward LOCKED:
  * ended events and ad-hoc windows drop out of the grid at the next check,
    so they don't repeat next week;
  * dated unlocks are only written UNLOCK_LOOKAHEAD_HOURS ahead (default:
    through the end of tomorrow), because UniFi repeats the grid weekly;
  * a calendar that can't be read keeps counting its cached events only for
    CALENDAR_GRACE (max(3 x sync interval, 30 min) by default); after that
    its events are removed from the grid until it recovers;
  * LIMIT: if this app (or its server, or the network to the controller)
    stops, nothing can change the grid any more and UniFi keeps repeating
    the last one every week, including any event slots written for the
    next day or so. /healthz reports this ("stale"); monitor it.

Failure isolation: each calendar is fetched inside its own try, and each
door is checked inside its own try, so one failure never stops the others.
"""

import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, selectinload

from . import calendars, locks, schedule_ops
from .db import SessionLocal
from .models import AdHocStatus, CalendarSource, Door, DoorCalendar, SyncLog, utcnow
from .planner import AdHocInput, CachedInterval, CalendarInput, Plan, horizon, plan_door, unlock_grid
from .settings_store import get_settings
from .unifi_client import UnifiClient, UnifiError

log = logging.getLogger("dss.sync")
_lock = threading.Lock()
_reconcile_lock = threading.Lock()

LOG_RETENTION_DAYS = 30
MIN_CALENDAR_GRACE_MINUTES = 30


@dataclass
class DoorOutcome:
    door: str
    ok: bool
    message: str


def _tz(settings) -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone or "UTC")
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


DOOR_TIME_REACH = timedelta(days=2)


def fetch_sources(sources: list[CalendarSource], tz: ZoneInfo, start: datetime, end: datetime,
                  padding: dict[int, tuple[int, int]]) -> tuple[dict[int, object], dict[int, datetime]]:
    """Return events or exceptions by source ID, plus successful fetch completion times."""
    results: dict[int, object] = {}
    completed_at: dict[int, datetime] = {}
    for src in sources:
        if src.id in results:
            continue
        try:
            provider = calendars.build_provider(src, tz)
            lag, lead = padding[src.id]
            # A Door time line can open the door outside its booking: until
            # 24:00 the day after the booking starts, or from midnight of the
            # day it starts. Fetch far enough either side to see those
            # bookings; the planner drops and clips what falls outside.
            # Only Google calendars read Door time, so only they reach further;
            # an ICS feed's expansion limit is sized for the plain window.
            reach = DOOR_TIME_REACH if getattr(src, "type", None) == "google_sa" else timedelta(0)
            results[src.id] = provider.list_events(
                start.astimezone(timezone.utc) - max(timedelta(minutes=lag), reach),
                end.astimezone(timezone.utc) + max(timedelta(minutes=lead), reach))
            completed_at[src.id] = datetime.now(timezone.utc).replace(tzinfo=None)
        except Exception as exc:  # noqa: BLE001 - isolate every source
            log.warning("calendar %s (%s) failed: %s", src.id, src.name, exc)
            results[src.id] = exc
    return results, completed_at


def _active_links(door: Door) -> list[DoorCalendar]:
    return [link for link in door.calendar_links if link.calendar is not None and link.calendar.enabled]


def source_padding(doors: list[Door]) -> dict[int, tuple[int, int]]:
    padding = {}
    for door in doors:
        for link in _active_links(door):
            lag, lead = padding.get(link.calendar_id, (0, 0))
            padding[link.calendar_id] = (max(lag, door.lag_minutes or 0), max(lead, door.lead_minutes or 0))
    return padding


def adhoc_inputs(door: Door, now: datetime) -> list[AdHocInput]:
    out = []
    for w in door.adhoc_windows:
        if w.status not in (AdHocStatus.pending.value, AdHocStatus.applied.value):
            continue
        start, end = w.start_time.replace(tzinfo=timezone.utc), w.end_time.replace(tzinfo=timezone.utc)
        if end > now:
            out.append(AdHocInput(start, end, w.label or ""))
    return out


def _cached_intervals(door: Door, calendar_id: int) -> list[CachedInterval] | None:
    """The door's last known intervals for a calendar, or None if there are none."""
    rows = (door.calendar_cache or {}).get(str(calendar_id))
    if rows is None:
        return None
    out = []
    for row in rows:
        try:
            start, end, label = row
            out.append(CachedInterval(datetime.fromisoformat(start), datetime.fromisoformat(end), str(label)))
        except (TypeError, ValueError):
            continue
    return out


def update_calendar_cache(door: Door, plan: Plan, now: datetime) -> None:
    """After a sync: replace the cache for calendars read fresh, keep (minus
    ended intervals) the cache of calendars that failed, drop unmapped ones."""
    linked = {str(link.calendar_id) for link in _active_links(door)}
    now_utc = now.astimezone(timezone.utc)
    cache = {}
    for key in linked:
        if key in plan.calendar_intervals:
            rows = plan.calendar_intervals[key]
        else:
            rows = _cached_intervals(door, int(key))
            if rows is None:
                continue
        cache[key] = [[c.start.astimezone(timezone.utc).isoformat(), c.end.astimezone(timezone.utc).isoformat(),
                       c.label] for c in rows if c.end > now_utc]
    door.calendar_cache = cache


def plan_for_door(door: Door, settings, now: datetime | None = None, fetched: dict | None = None):
    """Returns (Plan, [calendar error messages], uncached_failures). A failing
    calendar contributes its cached intervals (ended ones excluded) if the
    door has a cache for it; `uncached_failures` counts those that don't."""
    tz = _tz(settings)
    now = now or datetime.now(tz)
    links = _active_links(door)
    if fetched is None:
        start, end = horizon(now, tz)
        fetched, _ = fetch_sources([link.calendar for link in links], tz, start, end, source_padding([door]))
    errors: list[str] = []
    inputs: list[CalendarInput] = []
    uncached = 0
    for link in links:
        result = fetched.get(link.calendar_id)
        key = str(link.calendar_id)
        if isinstance(result, Exception) or result is None:
            errors.append(f"calendar '{link.calendar.name}' failed: {result}")
            cached = _cached_intervals(door, link.calendar_id)
            if cached is None:
                uncached += 1
            else:
                inputs.append(CalendarInput(link.calendar.name, (), None, key, cached=tuple(cached)))
        else:
            inputs.append(CalendarInput(link.calendar.name, result, link.filter_text, key))
    plan = plan_door(
        baseline=door.baseline,
        calendars=inputs,
        adhoc=adhoc_inputs(door, now),
        now=now,
        tz=tz,
        lead_minutes=door.lead_minutes or 0,
        lag_minutes=door.lag_minutes or 0,
    )
    return plan, errors, uncached


def calendar_grace(settings) -> timedelta:
    """How long a failing calendar's cached events keep unlocking doors."""
    env = os.getenv("CALENDAR_GRACE_MINUTES")
    if env:
        try:
            return timedelta(minutes=max(0, int(env)))
        except ValueError:
            pass
    return timedelta(minutes=max(3 * (settings.sync_interval_minutes or 5), MIN_CALENDAR_GRACE_MINUTES))


def calendar_fresh(source: CalendarSource, settings, now: datetime) -> bool:
    if source.last_ok_at is None:
        return False
    return now.astimezone(timezone.utc).replace(tzinfo=None) - source.last_ok_at <= calendar_grace(settings)


def desired_week(door: Door, settings, now: datetime) -> tuple[dict, list[str]]:
    """The grid the door's unlock schedule should have right now, from stored
    data, and the names of its calendars too stale to count (fail-safe:
    their events are left out)."""
    tz = _tz(settings)
    intervals: list[CachedInterval] = []
    stale: list[str] = []
    for link in _active_links(door):
        if not calendar_fresh(link.calendar, settings, now):
            stale.append(link.calendar.name)
            continue
        intervals.extend(_cached_intervals(door, link.calendar_id) or [])
    week = unlock_grid(baseline=door.baseline, calendar_intervals=intervals, adhoc=adhoc_inputs(door, now),
                       now=now, tz=tz, lookahead_until=schedule_ops.lookahead_until(now, tz))
    return week, stale


def time_formatter(settings):
    tz = _tz(settings)

    def fmt(ts) -> str:
        if isinstance(ts, datetime):
            value = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        else:
            value = datetime.fromtimestamp(ts, tz=timezone.utc)
        local = value.astimezone(tz)
        return local.strftime("%I:%M %p %Z").lstrip("0")

    return fmt


def _mark(door: Door, ok: bool, message: str) -> DoorOutcome:
    door.last_sync_at = utcnow()
    door.last_sync_ok = ok
    door.last_sync_message = message
    return DoorOutcome(door.display_name, ok, message)


def _load_doors(db: Session, only_door_ids: list[int] | None):
    query = (
        db.query(Door)
        .options(selectinload(Door.calendar_links).selectinload(DoorCalendar.calendar),
                 selectinload(Door.adhoc_windows))
        .filter(Door.managed.is_(True))
    )
    if only_door_ids:
        query = query.filter(Door.id.in_(only_door_ids))
    return query.order_by(Door.id).all()


def check_door(db: Session, unifi_factory, door: Door, settings, now: datetime, verify: bool,
               note: str = "") -> tuple[DoorOutcome, str]:
    """Make the door's unlock schedule in UniFi equal its desired grid.
    Without `verify`, the controller is only contacted if the grid changed
    since the last verified write. Returns (outcome, action) with action
    "none" | "unchanged" | "written" | "error"."""
    try:
        week, stale = desired_week(door, settings, now)
        changed = door.last_pushed_week is None or not schedule_ops.same_grid(door.last_pushed_week, week)
        if not verify and not changed and door.last_sync_ok:
            return DoorOutcome(door.display_name, True, door.last_sync_message or ""), "none"
        action = schedule_ops.sync_schedule(unifi_factory(), door, week, db=db)
        what = "updated" if action == "written" else "already up to date"
        message = (f"unlock schedule '{door.unlock_schedule_name}' {what} (read back OK): "
                   f"{schedule_ops.describe(week)}")
        ok = True
        if stale:
            ok = False
            message += (f". Calendar(s) not read successfully for over "
                        f"{int(calendar_grace(settings).total_seconds() // 60)} min, so their events were REMOVED "
                        f"from the schedule: {', '.join(stale)}")
        if note:
            message = f"{note}; {message}"
        return _mark(door, ok, message), action
    except UnifiError as exc:
        if exc.kind in ("unsafe", "missing"):
            door.attention = str(exc)
        msg = f"Nothing written: {exc}" if exc.kind in ("unsafe", "missing", "config") else f"UniFi error: {exc}"
        return _mark(door, False, f"{note}; {msg}" if note else msg), "error"
    except Exception as exc:  # noqa: BLE001
        log.exception("door %s failed", door.id)
        return _mark(door, False, f"Error: {exc}"), "error"


def reconcile(trigger: str = "poll", only_door_ids: list[int] | None = None, now: datetime | None = None) -> str:
    """Serialize calendar refreshes and let door checks run during feed I/O."""
    if not _reconcile_lock.acquire(timeout=300):
        return "Skipped: another sync is still running."
    try:
        return _reconcile(trigger, only_door_ids, now)
    finally:
        _reconcile_lock.release()


def _reconcile(trigger: str, only_door_ids: list[int] | None, now: datetime | None) -> str:
    settings = get_settings()
    if not settings.setup_complete:
        return "Setup is not complete."
    tz = _tz(settings)
    fetch_now = now or datetime.now(tz)
    with SessionLocal() as db:
        doors = _load_doors(db, only_door_ids)
        sources = {link.calendar.id: link.calendar for d in doors for link in _active_links(d)}
        padding = source_padding(doors)
    start, end = horizon(fetch_now, tz)
    fetched, completed_at = fetch_sources(list(sources.values()), tz, start, end, padding)
    with _lock:
        settings = get_settings()
        return _apply_reconcile(trigger, only_door_ids, settings, now or datetime.now(_tz(settings)),
                                tz, sources, padding, fetched, completed_at)


def _apply_reconcile(trigger, only_door_ids, settings, now, fetch_tz, sources, padding, fetched, completed_at) -> str:
    db = SessionLocal()
    lines: list[str] = []
    try:
        doors = _load_doors(db, only_door_ids)
        if not doors:
            if trigger != "poll":
                _write_log(db, trigger, True, "No managed doors.")
            return "No managed doors."

        # Reload the configuration after I/O so concurrent edits or release
        # operations cannot be overwritten by the earlier snapshot.
        current_sources = {link.calendar.id: link.calendar for d in doors for link in _active_links(d)}
        current_padding = source_padding(doors)
        for sid, src in current_sources.items():
            original = sources.get(sid)
            if (original is None or fetch_tz != _tz(settings)
                    or (src.type, src.config, src.secret_enc) != (original.type, original.config, original.secret_enc)
                    or any(current > previous for current, previous in zip(current_padding[sid], padding[sid]))):
                fetched[sid] = calendars.CalendarError("Calendar configuration changed during sync.")
            result = fetched[sid]
            src.last_sync_at = utcnow()
            if isinstance(result, Exception):
                src.last_error = str(result)
                lines.append(f"Calendar '{src.name}': FAILED - {result}")
            else:
                src.last_error = None
                src.last_ok_at = completed_at[sid]
                lines.append(f"Calendar '{src.name}': {len(result)} event(s)")

        # 2. Re-plan each door (overview + calendar cache).
        notes: dict[int, str] = {}
        for door in doors:
            plan, errors, _ = plan_for_door(door, settings, now=now, fetched=fetched)
            update_calendar_cache(door, plan, now)
            door.source_failure_streak = (door.source_failure_streak or 0) + 1 if errors else 0
            if plan.warnings:
                notes[door.id] = " ".join(plan.warnings)
        db.commit()

        # 3. Check each door against the controller.
        outcomes = _check_doors(db, doors, settings, now, verify=True, notes=notes)
        lines.extend(f"{o.door}: {'OK' if o.ok else 'FAILED'} - {o.message}" for o, _ in outcomes)
        success = all(o.ok for o, _ in outcomes) and not any(
            isinstance(fetched[s], Exception) for s in current_sources
        )
        _write_log(db, trigger, success, "\n".join(lines))
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 - never let the scheduler thread die
        log.exception("sync failed")
        db.rollback()
        _write_log(db, trigger, False, "\n".join(lines + [f"ERROR: {exc}"]))
        return f"ERROR: {exc}"
    finally:
        db.close()


def _check_doors(db: Session, doors: list[Door], settings, now: datetime, verify: bool,
                 notes: dict[int, str] | None = None):
    outcomes: list[tuple[DoorOutcome, str]] = []
    notes = notes or {}
    holder: dict[str, UnifiClient] = {}

    def unifi_factory() -> UnifiClient:
        if "client" not in holder:
            holder["client"] = UnifiClient.from_settings(settings, timeout=10.0)
        return holder["client"]

    try:
        for door in doors:
            # Under the door's lock and against a fresh read: an unmanage may
            # have landed meanwhile.
            with locks.door_lock(door.id):
                db.commit()
                refreshed = db.get(Door, door.id, populate_existing=True)
                if refreshed is None or not refreshed.managed:
                    continue
                outcomes.append(check_door(db, unifi_factory, refreshed, settings, now, verify, notes.get(door.id, "")))
                db.commit()
    finally:
        if "client" in holder:
            holder["client"].close()
    return outcomes


def check_doors(trigger: str = "door-check", only_door_ids: list[int] | None = None,
                now: datetime | None = None, wait: bool = False) -> str:
    """The every-minute door check (no calendar reads). Logs only when it
    changed something or a door's result changed."""
    if not _lock.acquire(timeout=60 if wait else 0):
        return "Skipped: a sync is running."
    try:
        settings = get_settings()
        if not settings.setup_complete:
            return "Setup is not complete."
        now = now or datetime.now(_tz(settings))
        db = SessionLocal()
        try:
            doors = _load_doors(db, only_door_ids)
            if not doors:
                return "No managed doors."
            before = {d.id: (d.last_sync_ok, d.last_sync_message) for d in doors}
            outcomes = _check_doors(db, doors, settings, now, verify=trigger != "door-check")
            lines = []
            interesting = trigger != "door-check"
            for o, action in outcomes:
                if action == "none":
                    continue
                lines.append(f"{o.door}: {'OK' if o.ok else 'FAILED'} - {o.message}")
                if action == "written":
                    interesting = True
            for door in doors:
                prev_ok, prev_msg = before.get(door.id, (None, None))
                if door.last_sync_ok is False and (prev_ok is not False or prev_msg != door.last_sync_message):
                    interesting = True
            if interesting:
                _write_log(db, trigger, all(o.ok for o, _ in outcomes), "\n".join(lines))
            return "\n".join(lines)
        finally:
            db.close()
    finally:
        _lock.release()


def _write_log(db: Session, trigger: str, success: bool, detail: str) -> None:
    db.add(SyncLog(trigger=trigger, success=success, detail=detail))
    cutoff = utcnow() - timedelta(days=LOG_RETENTION_DAYS)
    db.query(SyncLog).filter(SyncLog.ran_at < cutoff).delete(synchronize_session=False)
    db.commit()


def preview(door_id: int) -> tuple[Door | None, Plan | None, list[str]]:
    """Plan a door without contacting UniFi (for the Preview page)."""
    settings = get_settings()
    db = SessionLocal()
    try:
        door = (
            db.query(Door)
            .options(selectinload(Door.calendar_links).selectinload(DoorCalendar.calendar),
                     selectinload(Door.adhoc_windows))
            .filter(Door.id == door_id)
            .first()
        )
        if door is None:
            return None, None, []
        plan, errors, _ = plan_for_door(door, settings)
        return door, plan, errors
    finally:
        db.close()


def run_in_background(trigger: str, door_ids: list[int] | None = None) -> None:
    threading.Thread(target=reconcile, args=(trigger, door_ids), daemon=True).start()


def check_in_background(trigger: str, door_ids: list[int] | None = None) -> None:
    threading.Thread(target=check_doors, args=(trigger, door_ids), kwargs={"wait": True}, daemon=True).start()
