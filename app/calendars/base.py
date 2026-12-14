"""Calendar provider interface.

A provider turns one configured CalendarSource into a list of Events for a
time range. Providers do I/O only; deciding what that means for a door's
weekly schedule is app/planner.py's job.

To add a provider (e.g. Planning Center, Google OAuth): subclass
CalendarProvider, declare its fields, implement list_events(), and add it
to REGISTRY in app/calendars/__init__.py.
"""

from abc import ABC, abstractmethod
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, tzinfo
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import ClassVar

import httpx


@dataclass(frozen=True)
class Event:
    id: str
    title: str
    location: str
    start: datetime  # timezone-aware
    end: datetime  # timezone-aware
    all_day: bool = False
    # From a "Door time" line in the description (calendars/door_time.py):
    # the exact unlock window, used instead of start/end and lead/lag.
    # door_end is None when only a start was written: the door then stays
    # unlocked until the event ends.
    door_start: datetime | None = None
    door_end: datetime | None = None
    # Set when a Door time line exists but cannot be used; the event then
    # unlocks nothing rather than its wider booking window.
    door_error: str | None = None


@dataclass(frozen=True)
class ConfigField:
    name: str
    label: str
    secret: bool = False
    required: bool = True
    multiline: bool = False
    help: str = ""
    placeholder: str = ""


class CalendarError(Exception):
    """A calendar could not be read. The message is shown to the admin."""


FETCH_TIMEOUT = 45.0
_fetch_slots = BoundedSemaphore(4)


def within_fetch_deadline(fetch):
    """Bound the caller's wait even if synchronous DNS or a provider stalls."""
    if not _fetch_slots.acquire(blocking=False):
        raise CalendarError("All calendar fetch workers are busy.")
    result = Future()
    deadline = monotonic() + FETCH_TIMEOUT

    def run():
        try:
            result.set_result(fetch(deadline))
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            _fetch_slots.release()

    try:
        Thread(target=run, daemon=True).start()
    except BaseException:
        _fetch_slots.release()
        raise
    try:
        return result.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError:
        raise CalendarError("Calendar fetch exceeded its time limit.") from None


def fetch_time_left(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CalendarError("Calendar fetch exceeded its time limit.")
    return remaining


class CalendarProvider(ABC):
    type_name: ClassVar[str]
    label: ClassVar[str]
    advanced: ClassVar[bool] = False
    description: ClassVar[str] = ""
    fields: ClassVar[list[ConfigField]] = []

    def __init__(self, config: dict, secrets: dict, tz: tzinfo, http: httpx.Client | None = None):
        self.config = config
        self.secrets = secrets
        self.tz = tz
        self._http = http

    @classmethod
    def secret_fields(cls) -> list[str]:
        return [f.name for f in cls.fields if f.secret]

    @classmethod
    def validate(cls, config: dict, secrets: dict) -> None:
        """Raise ValueError with a user-facing message if config is incomplete."""
        for f in cls.fields:
            value = (secrets if f.secret else config).get(f.name)
            if f.required and not (value or "").strip():
                raise ValueError(f"{f.label} is required.")

    @abstractmethod
    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        """Events overlapping [start, end). Cancelled events excluded."""
