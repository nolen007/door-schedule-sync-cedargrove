"""Pure schedule computation: no database, no network.

The result is the weekly grid (Sunday..Saturday, times of day) written to a
door's UNLOCK schedule in UniFi Access: when the door is unlocked for free
entry. Badges work at all times regardless; nothing here touches who may
badge in.

Inputs for a door:

  * its baseline (weekly hours when the door is always unlocked),
  * events from every calendar mapped to it (optionally filtered by text),
    widened by the door's lead/lag minutes,
  * its ad-hoc windows that haven't been cancelled.

Dated things (events, ad-hoc windows) only count if they fall inside a
horizon that starts at local midnight today and lasts at most 7 days, so
every weekday column represents exactly one date. Anchoring at midnight (not
"now") matters: a window ending at now+7d would let next week's occurrence
of today's weekday leak into today's column. `lookahead_until` shortens the
horizon further (see UNLOCK_LOOKAHEAD_HOURS): UniFi repeats the grid every
week, so anything written ahead would repeat if this app stopped.

Anything that has already ended is left out, so a one-off event is removed
from the grid as soon as it is over (the next sync after it ends).

Anything crossing midnight is split into two weekday slots. Times are wall
clock times in the configured timezone; on DST change days an interval is
split at the offset change so it maps onto the wall clock correctly.
Overlapping or touching slots on the same day are merged.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from .calendars.base import Event

DOW_FIELDS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
DAY_SECONDS = 24 * 60 * 60
HORIZON_DAYS = 7


def dow_of(d: date) -> str:
    # isoweekday(): Monday=1..Sunday=7; %7 maps Sunday to index 0.
    return DOW_FIELDS[d.isoweekday() % 7]


@dataclass(frozen=True)
class CalendarInput:
    """Events from one calendar mapped to the door."""

    name: str
    events: Sequence[Event]
    filter_text: str | None = None
    # Identifies the calendar in Plan.calendar_intervals (for the per-door cache).
    key: str | None = None
    # Instead of events: already-widened intervals from the last good fetch,
    # used while this calendar is failing. Ended ones drop out like any other.
    cached: Sequence["CachedInterval"] = ()


@dataclass(frozen=True)
class CachedInterval:
    start: datetime  # aware, lead/lag already applied
    end: datetime
    label: str


@dataclass(frozen=True)
class AdHocInput:
    start: datetime  # aware
    end: datetime  # aware
    label: str = ""


@dataclass(frozen=True)
class PlanItem:
    source: str  # "baseline" | "calendar" | "adhoc"
    label: str
    day: str
    date: date | None
    start: str
    end: str


@dataclass(frozen=True)
class Skipped:
    source: str
    label: str
    reason: str


@dataclass
class Plan:
    week: dict[str, list[dict]]
    window_start: datetime
    window_end: datetime
    day_dates: dict[str, date]
    items: list[PlanItem] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    # Things the admin should know about this plan (shown in preview and
    # in the sync message).
    warnings: list[str] = field(default_factory=list)
    # {CalendarInput.key: [CachedInterval]} for calendars read in this plan,
    # only intervals that haven't ended. Stored per door after each sync.
    calendar_intervals: dict[str, list[CachedInterval]] = field(default_factory=dict)

    @property
    def slot_count(self) -> int:
        return sum(len(v) for v in self.week.values())


# --- helpers ----------------------------------------------------------


def horizon(now: datetime, tz: ZoneInfo, days: int = HORIZON_DAYS) -> tuple[datetime, datetime]:
    days = max(1, min(days, HORIZON_DAYS))
    today = now.astimezone(tz).date()
    start = datetime.combine(today, time(0), tzinfo=tz)
    end = datetime.combine(today + timedelta(days=days), time(0), tzinfo=tz)
    return start, end


def parse_hms(value: str) -> int:
    parts = [int(p) for p in value.split(":")]
    while len(parts) < 3:
        parts.append(0)
    h, m, s = parts[:3]
    if h == 24 and m == 0 and s == 0:
        return DAY_SECONDS
    return h * 3600 + m * 60 + s


def fmt_hms(seconds: int) -> str:
    if seconds >= DAY_SECONDS:
        return "23:59:59"  # end of day; UniFi has no 24:00
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _offset(t: datetime, tz: ZoneInfo):
    return t.astimezone(tz).utcoffset()


def _split_at_offset_changes(start: datetime, end: datetime, tz: ZoneInfo) -> list[tuple[datetime, datetime]]:
    """Split [start, end) (aware) into pieces with a constant UTC offset."""
    pieces = []
    cur = start
    tiny = timedelta(microseconds=1)
    while cur < end:
        off = _offset(cur, tz)
        if _offset(end - tiny, tz) == off:
            pieces.append((cur, end))
            break
        lo, hi = cur, end - tiny  # offset(lo) == off, offset(hi) != off
        while hi - lo > tiny:
            mid = lo + (hi - lo) / 2
            if _offset(mid, tz) == off:
                lo = mid
            else:
                hi = mid
        pieces.append((cur, hi))
        cur = hi
    return pieces


def wall_segments(start: datetime, end: datetime, tz: ZoneInfo) -> list[tuple[date, int, int]]:
    """Map an absolute interval onto local wall-clock (date, start_sec,
    end_sec) segments, split at local midnight. end_sec may be 86400."""
    out: list[tuple[date, int, int]] = []
    s_utc, e_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    for ps, pe in _split_at_offset_changes(s_utc, e_utc, tz):
        ws = ps.astimezone(tz).replace(tzinfo=None)
        we = ws + (pe - ps)  # constant offset within the piece
        while ws < we:
            next_midnight = datetime.combine(ws.date() + timedelta(days=1), time(0))
            seg_end = min(we, next_midnight)
            start_sec = ws.hour * 3600 + ws.minute * 60 + ws.second
            end_sec = DAY_SECONDS if seg_end == next_midnight else (
                seg_end.hour * 3600 + seg_end.minute * 60 + seg_end.second
            )
            if end_sec > start_sec:
                out.append((ws.date(), start_sec, end_sec))
            ws = seg_end
    return out


def merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def matches_filter(event: Event, filter_text: str | None) -> bool:
    if not filter_text or not filter_text.strip():
        return True
    needle = filter_text.strip().casefold()
    return needle in (event.title or "").casefold() or needle in (event.location or "").casefold()


# --- main entry point ----------------------------------------------------


def _widen_in_utc(instant: datetime, delta: timedelta) -> datetime:
    # Apply the UTC offset and lead/lag together so even a local time at a
    # datetime boundary can be widened without overflowing an intermediate.
    adjustment = delta - instant.utcoffset()
    try:
        return instant.replace(tzinfo=timezone.utc) + adjustment
    except OverflowError:
        limit = datetime.min if adjustment < timedelta(0) else datetime.max
        return limit.replace(tzinfo=timezone.utc)


def plan_door(
    *,
    baseline: dict | None,
    calendars: Sequence[CalendarInput] = (),
    adhoc: Sequence[AdHocInput] = (),
    now: datetime,
    tz: ZoneInfo,
    lead_minutes: int = 0,
    lag_minutes: int = 0,
    horizon_days: int = HORIZON_DAYS,
    lookahead_until: datetime | None = None,
) -> Plan:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    window_start, window_end = horizon(now, tz, horizon_days)
    if lookahead_until is not None:
        window_end = max(min(window_end, lookahead_until.astimezone(tz)), now.astimezone(tz))
    today = window_start.date()
    day_dates = {dow_of(today + timedelta(days=i)): today + timedelta(days=i) for i in range(HORIZON_DAYS)}

    slots: dict[str, list[tuple[int, int]]] = {d: [] for d in DOW_FIELDS}
    items: list[PlanItem] = []
    skipped: list[Skipped] = []

    # 1. Baseline: applies every week, no dates.
    for day in DOW_FIELDS:
        for w in (baseline or {}).get(day, []) or []:
            try:
                s, e = parse_hms(w["start_time"]), parse_hms(w["end_time"])
            except (KeyError, ValueError, TypeError):
                skipped.append(Skipped("baseline", f"{day} {w!r}", "unreadable time"))
                continue
            if e <= s:
                skipped.append(Skipped("baseline", f"{day} {w.get('start_time')}-{w.get('end_time')}",
                                       "end is not after start"))
                continue
            slots[day].append((s, e))
            items.append(PlanItem("baseline", "Baseline hours", day, None, fmt_hms(s), fmt_hms(e)))

    # Compare in UTC: Python compares two datetimes sharing a tzinfo by wall
    # clock and ignores `fold`, which is wrong around a DST fall-back.
    now_utc = now.astimezone(timezone.utc)
    win_start_utc, win_end_utc = window_start.astimezone(timezone.utc), window_end.astimezone(timezone.utc)

    repeated: dict[date, tuple[int, int]] = {}
    warnings = []
    pieces = _split_at_offset_changes(win_start_utc - timedelta(days=1),
                                    win_end_utc + timedelta(days=1), tz)
    for (_, transition), (after, _) in zip(pieces, pieces[1:]):
        old_offset = _offset(transition - timedelta(microseconds=1), tz)
        new_offset = _offset(after, tz)
        if old_offset > new_offset:
            local = after.astimezone(tz)
            start = local.hour * 3600 + local.minute * 60 + local.second
            end = start + int((old_offset - new_offset).total_seconds())
            repeated[local.date()] = (start, min(DAY_SECONDS, end))
            if end > DAY_SECONDS:
                repeated[local.date() + timedelta(days=1)] = (0, end - DAY_SECONDS)

    def add_interval(source: str, label: str, start: datetime, end: datetime) -> None:
        start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if end <= now_utc:
            return  # already over; keep it out of the grid
        clipped_start, clipped_end = max(start, win_start_utc), min(end, win_end_utc)
        if clipped_end <= clipped_start:
            skipped.append(Skipped(source, label, "not yet: added to the schedule when it comes within the look-ahead"
                                   if start >= win_end_utc and lookahead_until is not None else
                                   "outside the 7-day window"))
            return
        for d, s, e in wall_segments(clipped_start, clipped_end, tz):
            day = dow_of(d)
            segments = [(s, e)]
            if d in repeated:
                first, last = repeated[d]
                if s < last and e > first:
                    segments = [(s, min(first, e)), (max(last, s), e)]
                    warning = f"Dated access was clipped during the repeated fall-back hour on {d}."
                    if warning not in warnings:
                        warnings.append(warning)
            for first, last in segments:
                if first < last:
                    slots[day].append((first, last))
                    items.append(PlanItem(source, label, day, d, fmt_hms(first), fmt_hms(last)))

    # 2. Calendar events.
    lead, lag = timedelta(minutes=max(0, lead_minutes or 0)), timedelta(minutes=max(0, lag_minutes or 0))
    calendar_intervals: dict[str, list[CachedInterval]] = {}
    for cal in calendars:
        for c in cal.cached:
            add_interval("calendar", f"{c.label} (last known)", c.start, c.end)
        if cal.cached:
            continue
        kept = calendar_intervals.setdefault(cal.key, []) if cal.key else None
        seen: set[str] = set()
        for ev in cal.events:
            label = f"{cal.name}: {ev.title or '(no title)'}"
            if ev.id in seen:
                continue
            seen.add(ev.id)
            if not matches_filter(ev, cal.filter_text):
                continue
            if ev.door_error:
                skipped.append(Skipped("calendar", label, ev.door_error))
                continue
            if ev.door_start is not None:
                # A Door time line is explicit, like an ad-hoc window: no lead/lag,
                # and it gives an all-day booking the times it otherwise lacks.
                start = ev.door_start
                end = ev.door_end or (None if ev.all_day else ev.end)
                if end is None or end <= start:
                    skipped.append(Skipped("calendar", label, "Door time has no end it can use"))
                    continue
                label += " (door time)"
            elif ev.all_day:
                skipped.append(Skipped("calendar", label, "all-day event (no times)"))
                continue
            else:
                # Arithmetic in UTC: aware + timedelta drops `fold` (DST fall-back).
                start, end = _widen_in_utc(ev.start, -lead), _widen_in_utc(ev.end, lag)
            if kept is not None and end > now_utc:
                kept.append(CachedInterval(start, end, label))
            add_interval("calendar", label, start, end)

    # 3. Ad-hoc windows (no lead/lag: their times are explicit).
    for w in adhoc:
        add_interval("adhoc", f"Ad-hoc: {w.label or 'access'}", w.start, w.end)

    week = {
        day: [{"start_time": fmt_hms(s), "end_time": fmt_hms(e)} for s, e in merge_intervals(slots[day])]
        for day in DOW_FIELDS
    }
    items.sort(key=lambda i: (i.date or date.min, DOW_FIELDS.index(i.day), i.start))
    return Plan(
        week=week,
        window_start=window_start,
        window_end=window_end,
        day_dates=day_dates,
        items=items,
        skipped=skipped,
        warnings=warnings,
        calendar_intervals=calendar_intervals,
    )


def baseline_week(baseline: dict | None) -> dict[str, list[dict]]:
    """Merged weekly grid of just the baseline."""
    slots = {d: [] for d in DOW_FIELDS}
    for day in DOW_FIELDS:
        for w in (baseline or {}).get(day, []) or []:
            try:
                s, e = parse_hms(w["start_time"]), parse_hms(w["end_time"])
            except (KeyError, ValueError, TypeError):
                continue
            if e > s:
                slots[day].append((s, e))
    return {
        day: [{"start_time": fmt_hms(s), "end_time": fmt_hms(e)} for s, e in merge_intervals(slots[day])]
        for day in DOW_FIELDS
    }


def unlock_grid(*, baseline: dict | None, calendar_intervals: Iterable[CachedInterval] = (),
                adhoc: Sequence[AdHocInput] = (), now: datetime, tz: ZoneInfo,
                lookahead_until: datetime | None = None) -> dict[str, list[dict]]:
    """The weekly grid to write right now, from already-widened calendar
    intervals (no calendar I/O; see sync_service)."""
    intervals = tuple(calendar_intervals)
    cals = [CalendarInput("calendar", (), cached=intervals)] if intervals else []
    return plan_door(baseline=baseline, calendars=cals, adhoc=adhoc, now=now, tz=tz,
                     lookahead_until=lookahead_until).week
