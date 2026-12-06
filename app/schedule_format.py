"""Parse/format the compact "09:00-12:00, 13:00-17:00" text used to edit a
door's baseline hours."""


def normalize_time(value: str, allow_24: bool = False) -> str:
    parts = value.strip().split(":")
    if len(parts) == 2:
        h, m, s = parts[0], parts[1], "00"
    elif len(parts) == 3:
        h, m, s = parts
    else:
        raise ValueError(f"'{value}' is not a valid time (expected HH:MM or HH:MM:SS)")
    try:
        h, m, s = int(h), int(m), int(s)
    except ValueError:
        raise ValueError(f"'{value}' is not a valid time") from None
    if allow_24 and (h, m, s) == (24, 0, 0):
        return "23:59:59"
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        raise ValueError(f"'{value}' is out of range for a time of day")
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_windows(raw: str) -> list[dict]:
    """'09:00-12:00, 13:00-17:00' -> [{"start_time": "09:00:00", "end_time": "12:00:00"}, ...]

    Use 24:00 (or 23:59) as an end time for "until midnight". A range can't
    cross midnight here; enter it as two days instead."""
    windows = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" not in part:
            raise ValueError(f"'{part}' isn't a start-end range (expected e.g. 09:00-17:00)")
        start_raw, end_raw = (p.strip() for p in part.split("-", 1))
        start = normalize_time(start_raw)
        end = normalize_time(end_raw, allow_24=True)
        if end <= start:
            raise ValueError(
                f"'{part}': end must be after start. For overnight hours, enter e.g. 22:00-24:00 "
                "on one day and 00:00-02:00 on the next."
            )
        windows.append({"start_time": start, "end_time": end})
    return windows


def parse_grid(weekly) -> dict:
    from .planner import DOW_FIELDS

    if not isinstance(weekly, dict) or set(weekly) - set(DOW_FIELDS):
        raise ValueError("The schedule must contain a valid weekly grid.")
    baseline = {}
    for day in DOW_FIELDS:
        slots = weekly.get(day, [])
        if not isinstance(slots, list):
            raise ValueError(f"The schedule has an invalid grid for {day}.")
        baseline[day] = []
        for slot in slots:
            if not isinstance(slot, dict) or not all(isinstance(slot.get(key), str)
                                                    for key in ("start_time", "end_time")):
                raise ValueError(f"The schedule has an invalid time range for {day}.")
            start = normalize_time(slot["start_time"])
            end = normalize_time(slot["end_time"], allow_24=True)
            if end <= start:
                raise ValueError(f"The schedule has an invalid time range for {day}.")
            baseline[day].append({"start_time": start, "end_time": end})
    return baseline


def format_windows(windows: list[dict]) -> str:
    def short(t: str) -> str:
        return "24:00" if t == "23:59:59" else t[:5]

    return ", ".join(f"{w['start_time'][:5]}-{short(w['end_time'])}" for w in windows)
