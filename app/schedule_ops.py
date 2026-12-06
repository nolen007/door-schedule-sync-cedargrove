"""Writing a door's unlock schedule in UniFi Access, with safety checks
and read-back. The same mechanism as the original door-schedule-sync
(main branch, sync_service.reconcile -> UnifiClient.update_schedule): PUT
the schedule's whole weekly grid, recomputed from scratch.

Safety rules, checked before every write:

  * the schedule must exist and must not be a built-in default
    ("Always Access" and the like);
  * no access policy may use it. A schedule a policy uses decides when
    badges work; this app must never change that. If one does, nothing is
    written and the door is flagged;
  * only the schedule chosen for this door may be written (the client
    refuses any other ID, see UnifiClient.allow_schedule_writes);
  * only "name" (unchanged) and "week_schedule" are sent: holiday group and
    holiday hours stay exactly as set in UniFi Access.

Every write is read back and compared (to the minute: UniFi's own app
stores end times like 17:00:59).
"""

import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .models import Door, utcnow
from .planner import DOW_FIELDS
from .schedule_format import parse_grid
from .unifi_client import UnifiClient, UnifiError, valid_id

DEFAULT_LOOKAHEAD_HOURS = 24
MAX_LOOKAHEAD_HOURS = 7 * 24


def lookahead_hours() -> int:
    try:
        value = int(os.getenv("UNLOCK_LOOKAHEAD_HOURS", DEFAULT_LOOKAHEAD_HOURS))
    except ValueError:
        value = DEFAULT_LOOKAHEAD_HOURS
    return max(0, min(MAX_LOOKAHEAD_HOURS, value))


def lookahead_until(now: datetime, tz: ZoneInfo, hours: int | None = None) -> datetime:
    """Dated unlocks (events, ad-hoc) are written to the weekly grid only
    once they start before this time: local midnight at or after
    now + UNLOCK_LOOKAHEAD_HOURS. (Rounded to midnight so the grid doesn't
    change every minute; the planner caps it at 7 days from today.)"""
    hours = lookahead_hours() if hours is None else hours
    target = (now + timedelta(hours=hours)).astimezone(tz)
    midnight = datetime.combine(target.date(), time(0), tzinfo=tz)
    if midnight < target:
        midnight = datetime.combine(target.date() + timedelta(days=1), time(0), tzinfo=tz)
    return midnight


def _minutes(value) -> str:
    return str(value or "")[:5]


def comparable(week) -> dict[str, list[tuple[str, str]]]:
    """Weekly grid in a form that compares equal when UniFi would unlock at
    the same minutes."""
    out = {}
    for day in DOW_FIELDS:
        slots = (week or {}).get(day) or []
        out[day] = sorted((_minutes(s.get("start_time")), _minutes(s.get("end_time")))
                          for s in slots if isinstance(s, dict))
    return out


def same_grid(a, b) -> bool:
    return comparable(a) == comparable(b)


def policies_using(unifi: UnifiClient, schedule_id: str) -> list[str]:
    return [str(p.get("name") or p.get("id")) for p in unifi.list_policies() if p.get("schedule_id") == schedule_id]


def safety_problem(schedule: dict, policy_names: list[str]) -> str | None:
    if schedule.get("is_default"):
        return (f"'{schedule.get('name')}' is a built-in UniFi Access schedule. Choose or create a schedule used only "
                "as this door's unlock schedule.")
    if policy_names:
        return (f"Access polic{'y' if len(policy_names) == 1 else 'ies'} {', '.join(repr(n) for n in policy_names)} "
                f"use{'s' if len(policy_names) == 1 else ''} the schedule '{schedule.get('name')}', so changing it "
                "would change when badges work. This app only changes door unlock schedules: choose a schedule no "
                "access policy uses.")
    return None


def read_checked(unifi: UnifiClient, schedule_id: str) -> dict:
    """GET the schedule and run the safety checks; raises UnifiError("unsafe")."""
    try:
        schedule = unifi.get_schedule(schedule_id)
    except UnifiError as exc:
        if exc.kind == "not_found":
            raise UnifiError("missing", f"The unlock schedule {schedule_id} no longer exists in UniFi Access. "
                                        "Choose another one on the door's page.") from exc
        raise
    problem = safety_problem(schedule, policies_using(unifi, schedule_id))
    if problem:
        raise UnifiError("unsafe", problem)
    return schedule


def sync_schedule(unifi: UnifiClient, door: Door, week: dict, *, db: Session) -> str:
    """Make the door's unlock schedule in UniFi equal `week`. Reads it (and
    the policy list) first, writes only if it differs, reads it back.
    Returns "unchanged" or "written". A write can succeed before read-back fails.
    Persist that possibility before the PUT."""
    sid = door.unlock_schedule_id
    if not valid_id(sid):
        raise UnifiError("config", "No unlock schedule chosen for this door.")
    current = read_checked(unifi, sid)
    door.unlock_schedule_name = current.get("name") or door.unlock_schedule_name
    if same_grid(read_grid(current), week):
        _record(door, week)
        return "unchanged"
    unifi.allow_schedule_writes(sid)
    door.schedule_write_attempted = True
    door.last_pushed_week = None
    db.commit()
    unifi.update_schedule(sid, current.get("name") or door.unlock_schedule_name, week)
    after = unifi.get_schedule(sid)
    if not same_grid(read_grid(after), week):
        raise UnifiError("api", f"The unlock schedule '{door.unlock_schedule_name}' was written but reading it back "
                                "gave different times. The controller may not have applied it.")
    _record(door, week)
    return "written"


def _record(door: Door, week: dict) -> None:
    door.last_pushed_week = week
    door.last_verified_push_at = utcnow()
    door.last_state_check_at = utcnow()


def read_grid(schedule: dict) -> dict:
    try:
        return parse_grid(schedule.get("weekly"))
    except ValueError as exc:
        raise UnifiError("api", "Could not read the unlock schedule hours.") from exc


def describe(week) -> str:
    parts = []
    for day, slots in comparable(week).items():
        if slots:
            parts.append(f"{day[:3].title()} " + ", ".join(f"{s}-{e}" for s, e in slots))
    return "; ".join(parts) or "no unlock times"
