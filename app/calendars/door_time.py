"""The "Door time" line in an event's description.

"Door time: 5:30 PM - 9:30 PM" sets exactly when a door unlocks for the
event, instead of the event's own times widened by the door's lead/lag.
Staff use it when the booking and the door window differ: a booking that
runs 4-9 PM for setup may only need the public door open 5:30-8:15, or an
all-day booking may need the door open for one evening.

The grammar matches the church website's "Public time" line, so one way of
writing times works for both: "6 PM", "6:30pm - 8", "6-8 PM", "11 - 1 PM"
(11 AM to 1 PM), "10 PM - 1 AM" (into the next day), "18:00-20:00".
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime, time, timedelta, tzinfo

# Google descriptions are HTML from its editor: the line may sit between
# <br>s or in its own <div>, its label perhaps bold. Tags become line breaks
# or vanish before matching, so only the text a person typed is read.
_LINE = re.compile(r"^\s*doors?[\s-]*times?\s*:\s*(.*?)\s*$", re.IGNORECASE | re.MULTILINE)
_BREAK = re.compile(r"<br\s*/?>|</?(?:div|p)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_CLOCK = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(?:([ap])\.?\s*m?\.?)?\s*$", re.IGNORECASE)
_RANGE = re.compile(r"\s*(?:-|–|—|\bto\b)\s*", re.IGNORECASE)


def _text(description: str) -> str:
    return html.unescape(_TAG.sub("", _BREAK.sub("\n", description))).replace("\xa0", " ")


def _clock(text: str) -> tuple[int, int, str | None] | None:
    m = _CLOCK.match(text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    meridiem = m.group(3).lower() if m.group(3) else None
    if minute > 59 or hour > 23 or (meridiem and not 1 <= hour <= 12):
        return None
    return hour, minute, meridiem


def _minutes(clock: tuple[int, int, str | None], meridiem: str | None) -> int:
    hour, minute, _ = clock
    if meridiem:
        hour = hour % 12 + (12 if meridiem == "p" else 0)
    return hour * 60 + minute


def parse_range(text: str) -> tuple[int, int | None] | None:
    """Minutes after midnight for a start and optional end, or None.

    A start without am/pm borrows the end's, unless that puts it after the
    end ("11 - 1 PM" is 11 AM to 1 PM).
    """
    parts = _RANGE.split(text.strip())
    if len(parts) > 2:
        return None
    first = _clock(parts[0])
    second = _clock(parts[1]) if len(parts) == 2 else None
    if first is None or (len(parts) == 2 and second is None):
        return None
    if second is None:
        return _minutes(first, first[2]), None
    end = _minutes(second, second[2])
    start = _minutes(first, first[2] or second[2])
    if first[2] is None and second[2] == "p" and start > end:
        start = _minutes(first, "a")
    return start, end


def door_window(description: object, day: date, tz: tzinfo) -> tuple[datetime, datetime | None] | None:
    """The Door time window on `day` in `tz`, or None when there is no
    readable line. The end is None when only a start was written; it may be
    on the next day when the range runs past midnight.
    """
    if not isinstance(description, str) or not description:
        return None
    m = _LINE.search(_text(description))
    if not m:
        return None
    parsed = parse_range(m.group(1))
    if parsed is None:
        return None
    start_min, end_min = parsed
    midnight = datetime.combine(day, time(0))

    def local(minutes: int) -> datetime:
        # Wall-clock arithmetic, then the zone: on a DST change day this is
        # the time on the clock, which is what staff wrote.
        return (midnight + timedelta(minutes=minutes)).replace(tzinfo=tz)

    start = local(start_min)
    if end_min is None:
        return start, None
    return start, local(end_min + (1440 if end_min <= start_min else 0))
