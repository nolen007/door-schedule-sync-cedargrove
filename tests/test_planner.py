from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.calendars.base import Event
from app.planner import (
    AdHocInput,
    CalendarInput,
    baseline_week,
    horizon,
    merge_intervals,
    plan_door,
    wall_segments,
)

CHI = ZoneInfo("America/Chicago")
# Wednesday 2026-12-02 10:00 local
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=CHI)


def ev(start, end, title="Event", location="", all_day=False, id=None):
    return Event(id=id or f"{title}-{start.isoformat()}", title=title, location=location,
                 start=start, end=end, all_day=all_day)


def at(day, hh, mm=0, tz=CHI):
    return datetime(2026, 12, day, hh, mm, tzinfo=tz)


def plan(events=(), filter_text=None, **kw):
    cals = [CalendarInput("Cal", list(events), filter_text)] if events or filter_text else []
    kw.setdefault("now", NOW)
    kw.setdefault("tz", CHI)
    return plan_door(baseline=kw.pop("baseline", {}), calendars=kw.pop("calendars", cals), **kw)


def slots(p, day):
    return [(s["start_time"], s["end_time"]) for s in p.week[day]]


def test_simple_event_lands_on_its_weekday():
    p = plan([ev(at(3, 18), at(3, 20))])  # Thursday
    assert slots(p, "thursday") == [("18:00:00", "20:00:00")]
    assert sum(len(v) for v in p.week.values()) == 1


def test_lead_and_lag_saturate_at_datetime_limits():
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    latest = datetime.max.replace(tzinfo=timezone.utc)
    calendar = CalendarInput("Cal", [ev(earliest, at(2, 12)), ev(at(3, 18), latest)], key="1")
    p = plan(calendars=[calendar], lead_minutes=30, lag_minutes=30)
    first, second = p.calendar_intervals["1"]
    assert first.start == earliest and second.end == latest
    assert slots(p, "wednesday") == [("00:00:00", "12:30:00")]
    assert slots(p, "thursday") == [("17:30:00", "23:59:59")]


def test_event_crossing_midnight_is_split_into_two_weekdays():
    p = plan([ev(at(4, 22), at(5, 2))])  # Fri 22:00 -> Sat 02:00
    assert slots(p, "friday") == [("22:00:00", "23:59:59")]
    assert slots(p, "saturday") == [("00:00:00", "02:00:00")]


def test_multi_day_event_fills_whole_days():
    p = plan([ev(at(3, 12), at(5, 6))])  # Thu 12:00 -> Sat 06:00
    assert slots(p, "thursday") == [("12:00:00", "23:59:59")]
    assert slots(p, "friday") == [("00:00:00", "23:59:59")]
    assert slots(p, "saturday") == [("00:00:00", "06:00:00")]


def test_overlapping_and_adjacent_slots_are_merged():
    p = plan([
        ev(at(3, 9), at(3, 11), "A"),
        ev(at(3, 10), at(3, 12), "B"),
        ev(at(3, 12), at(3, 13), "C"),  # touches B
        ev(at(3, 15), at(3, 16), "D"),
    ], baseline={"thursday": [{"start_time": "08:00:00", "end_time": "09:00:00"}]})
    assert slots(p, "thursday") == [("08:00:00", "13:00:00"), ("15:00:00", "16:00:00")]


def test_merge_intervals_helper():
    assert merge_intervals([(5, 6), (1, 3), (2, 4), (4, 5)]) == [(1, 6)]
    assert merge_intervals([(1, 2), (3, 4)]) == [(1, 2), (3, 4)]


def test_horizon_is_anchored_at_local_midnight_today():
    start, end = horizon(NOW, CHI)
    assert start == datetime(2026, 12, 2, 0, 0, tzinfo=CHI)
    assert end == datetime(2026, 12, 9, 0, 0, tzinfo=CHI)


def test_next_weeks_same_weekday_is_excluded_even_if_earlier_in_the_day():
    # Next Wednesday 08:00 is < now+7d but >= midnight+7d: must not weld onto today.
    p = plan([ev(at(9, 8), at(9, 9), "Next week")])
    assert slots(p, "wednesday") == []
    assert any("outside" in s.reason for s in p.skipped)


def test_last_day_of_horizon_is_included():
    p = plan([ev(at(8, 19), at(8, 21))])  # Tuesday, 6 days ahead
    assert slots(p, "tuesday") == [("19:00:00", "21:00:00")]


def test_event_running_past_horizon_is_clipped_not_wrapped():
    p = plan([ev(at(8, 23), at(9, 1))])  # Tue 23:00 -> Wed 01:00 (next week)
    assert slots(p, "tuesday") == [("23:00:00", "23:59:59")]
    assert slots(p, "wednesday") == []


def test_events_that_already_ended_are_left_out():
    p = plan([ev(at(2, 7), at(2, 9), "Earlier today"), ev(at(2, 9), at(2, 11), "Ongoing")])
    assert slots(p, "wednesday") == [("09:00:00", "11:00:00")]


def test_lead_and_lag_widen_events_and_can_cross_midnight():
    p = plan([ev(at(4, 0, 15), at(4, 23, 30))], lead_minutes=30, lag_minutes=45)
    assert slots(p, "thursday") == [("23:45:00", "23:59:59")]
    assert slots(p, "friday") == [("00:00:00", "23:59:59")]
    assert slots(p, "saturday") == [("00:00:00", "00:15:00")]


def test_lead_lag_do_not_apply_to_baseline_or_adhoc():
    p = plan(
        baseline={"monday": [{"start_time": "09:00:00", "end_time": "10:00:00"}]},
        adhoc=[AdHocInput(at(3, 14), at(3, 15), "Delivery")],
        lead_minutes=30, lag_minutes=30,
    )
    assert slots(p, "monday") == [("09:00:00", "10:00:00")]
    assert slots(p, "thursday") == [("14:00:00", "15:00:00")]


def test_multiple_calendars_combine():
    cals = [
        CalendarInput("Main", [ev(at(3, 9), at(3, 10), "Staff")]),
        CalendarInput("Rooms", [ev(at(3, 18), at(3, 19), "Choir"), ev(at(5, 8), at(5, 9), "Cleanup")]),
    ]
    p = plan(calendars=cals)
    assert slots(p, "thursday") == [("09:00:00", "10:00:00"), ("18:00:00", "19:00:00")]
    assert slots(p, "saturday") == [("08:00:00", "09:00:00")]
    assert {i.label for i in p.items} == {"Main: Staff", "Rooms: Choir", "Rooms: Cleanup"}


def test_filter_matches_title_or_location_case_insensitively():
    events = [
        ev(at(3, 9), at(3, 10), "Basketball in the GYM"),
        ev(at(3, 11), at(3, 12), "Meeting", location="Gymnasium"),
        ev(at(3, 13), at(3, 14), "Choir", location="Sanctuary"),
    ]
    p = plan(events, filter_text="gym")
    assert slots(p, "thursday") == [("09:00:00", "10:00:00"), ("11:00:00", "12:00:00")]


def test_same_calendar_on_two_doors_with_different_filters():
    events = [ev(at(3, 9), at(3, 10), "Gym"), ev(at(3, 11), at(3, 12), "Office")]
    gym = plan(events, filter_text="gym")
    office = plan(events, filter_text="office")
    assert slots(gym, "thursday") == [("09:00:00", "10:00:00")]
    assert slots(office, "thursday") == [("11:00:00", "12:00:00")]


def test_all_day_events_are_ignored_and_reported():
    p = plan([ev(at(3, 0), at(4, 0), "Holiday", all_day=True)])
    assert all(v == [] for v in p.week.values())
    assert p.skipped and "all-day" in p.skipped[0].reason


def test_baseline_end_of_day_and_invalid_rows():
    p = plan(baseline={
        "sunday": [{"start_time": "20:00:00", "end_time": "23:59:59"}],
        "monday": [{"start_time": "12:00:00", "end_time": "11:00:00"}],
    })
    assert slots(p, "sunday") == [("20:00:00", "23:59:59")]
    assert slots(p, "monday") == []
    assert p.skipped


def test_baseline_merges_with_events_on_same_day():
    p = plan([ev(at(3, 16), at(3, 19))],
             baseline={"thursday": [{"start_time": "09:00:00", "end_time": "17:00:00"}]})
    assert slots(p, "thursday") == [("09:00:00", "19:00:00")]


def test_adhoc_windows_included_and_split():
    p = plan(adhoc=[AdHocInput(at(5, 23), at(6, 1), "Late")])
    assert slots(p, "saturday") == [("23:00:00", "23:59:59")]
    assert slots(p, "sunday") == [("00:00:00", "01:00:00")]


def test_events_in_other_timezones_are_converted():
    utc = ZoneInfo("UTC")
    p = plan([ev(datetime(2026, 12, 4, 0, 30, tzinfo=utc), datetime(2026, 12, 4, 2, 0, tzinfo=utc))])
    # 00:30 UTC Friday = 18:30 Thursday in Chicago (CST, UTC-6)
    assert slots(p, "thursday") == [("18:30:00", "20:00:00")]


def test_day_dates_cover_one_week_from_today():
    p = plan()
    assert p.day_dates["wednesday"].isoformat() == "2026-12-02"
    assert p.day_dates["tuesday"].isoformat() == "2026-12-08"


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        plan_door(baseline={}, now=datetime(2026, 12, 2, 10), tz=CHI)


# --- DST ---------------------------------------------------------------

NY = ZoneInfo("America/New_York")


def test_dst_spring_forward_keeps_wall_clock_times():
    now = datetime(2026, 3, 6, 12, 0, tzinfo=NY)  # Friday before DST starts Sun 2026-03-08
    e = ev(datetime(2026, 3, 8, 1, 30, tzinfo=NY), datetime(2026, 3, 8, 4, 0, tzinfo=NY))
    p = plan_door(baseline={}, calendars=[CalendarInput("c", [e])], now=now, tz=NY)
    # 01:30-02:00 EST then 03:00-04:00 EDT (02:00-03:00 doesn't exist that day)
    assert slots(p, "sunday") == [("01:30:00", "02:00:00"), ("03:00:00", "04:00:00")]
    # A normal event after the change keeps its wall time.
    e2 = ev(datetime(2026, 3, 9, 9, 0, tzinfo=NY), datetime(2026, 3, 9, 10, 0, tzinfo=NY))
    p2 = plan_door(baseline={}, calendars=[CalendarInput("c", [e2])], now=now, tz=NY)
    assert slots(p2, "monday") == [("09:00:00", "10:00:00")]


def test_dst_fall_back_repeated_hour():
    now = datetime(2026, 10, 30, 12, 0, tzinfo=NY)  # DST ends Sun 2026-11-01 02:00
    start = datetime(2026, 11, 1, 1, 30, tzinfo=NY)  # first 01:30 (EDT)
    utc = ZoneInfo("UTC")
    end = (start.astimezone(utc) + timedelta(hours=1)).astimezone(NY)  # absolute +1h = 01:30 EST
    assert end.utcoffset() == timedelta(hours=-5)
    e = ev(start, end)
    p = plan_door(baseline={}, calendars=[CalendarInput("c", [e])], now=now, tz=NY)
    assert slots(p, "sunday") == []
    assert "repeated fall-back hour" in p.warnings[0]


def test_wall_segments_across_midnight_and_dst():
    segs = wall_segments(datetime(2026, 3, 7, 23, 0, tzinfo=NY), datetime(2026, 3, 8, 3, 30, tzinfo=NY), NY)
    assert [(d.isoformat(), s, e) for d, s, e in segs] == [
        ("2026-03-07", 23 * 3600, 86400),
        ("2026-03-08", 0, 2 * 3600),
        ("2026-03-08", 3 * 3600, 3 * 3600 + 1800),
    ]


def test_baseline_week_helper_merges():
    week = baseline_week({"friday": [{"start_time": "09:00:00", "end_time": "12:00:00"},
                                     {"start_time": "11:00:00", "end_time": "13:00:00"}]})
    assert week["friday"] == [{"start_time": "09:00:00", "end_time": "13:00:00"}]
    assert week["monday"] == []


def door(start, end, door_start, door_end=None, title="Booked", all_day=False):
    return Event(id=f"{title}-{start.isoformat()}", title=title, location="", start=start, end=end,
                 all_day=all_day, door_start=door_start, door_end=door_end)


def test_door_time_replaces_the_event_window_without_lead_or_lag():
    p = plan([door(at(3, 16), at(3, 21), at(3, 17, 30), at(3, 20))], lead_minutes=30, lag_minutes=30)
    assert slots(p, "thursday") == [("17:30:00", "20:00:00")]
    assert any(i.label.endswith("(door time)") for i in p.items)


def test_door_time_start_only_runs_to_the_event_end():
    p = plan([door(at(3, 16), at(3, 21), at(3, 18))])
    assert slots(p, "thursday") == [("18:00:00", "21:00:00")]


def test_door_time_gives_an_all_day_booking_hours():
    p = plan([door(at(3, 0), at(4, 0), at(3, 18), at(3, 20), all_day=True)])
    assert slots(p, "thursday") == [("18:00:00", "20:00:00")]
    assert not p.skipped


def test_all_day_door_time_without_an_end_is_reported():
    p = plan([door(at(3, 0), at(4, 0), at(3, 18), all_day=True)])
    assert all(v == [] for v in p.week.values())
    assert p.skipped and "Door time" in p.skipped[0].reason


def test_an_unusable_door_time_unlocks_nothing():
    ev = Event("x", "Typo", "", at(3, 16), at(3, 21), door_error="Door time could not be read: 'soon'")
    p = plan([ev], lead_minutes=30, lag_minutes=30)
    assert not any(p.week.values())
    assert any("could not be read" in s.reason for s in p.skipped)


def test_events_without_door_time_keep_lead_and_lag():
    p = plan([ev(at(3, 18), at(3, 20))], lead_minutes=30, lag_minutes=15)
    assert slots(p, "thursday") == [("17:30:00", "20:15:00")]
