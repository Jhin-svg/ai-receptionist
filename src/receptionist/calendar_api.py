"""What the booking code needs from a calendar, whichever one it is.

booking.py depends only on this file. Google sits behind it in
google_calendar.py, and the tests use an in-memory one.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class CalendarError(Exception):
    """The calendar said no, or could not be reached. Nothing was written."""


class SignInNeeded(CalendarError):
    """There is no saved sign-in, or it has expired."""


class WriteUncertain(Exception):
    """We asked for an event and never heard back, so it may or may not exist.

    Deliberately not a CalendarError: treating "don't know" as "failed" is how
    a retry turns into a double booking.
    """


@dataclass(frozen=True)
class Event:
    id: str  # our proposal ID if we made it, otherwise the calendar's own
    start: datetime
    end: datetime
    title: str = ""


class Calendar(Protocol):
    def events_between(self, start: datetime, end: datetime) -> list[Event]:
        """Events that take up time and overlap [start, end)."""

    def create(self, event: Event) -> None:
        """Create an event. Raises CalendarError or WriteUncertain."""
