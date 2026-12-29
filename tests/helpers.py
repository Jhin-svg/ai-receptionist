"""An in-memory calendar that can be told to misbehave."""

import threading
from datetime import UTC, datetime

from receptionist.calendar_api import CalendarError, Event, WriteUncertain

# The tests' own salon, so that editing business.toml cannot break them.
SALON = """
name = "Test Salon"
timezone = "Europe/London"
opens = "09:00"
closes = "17:00"
open_days = ["Tue", "Wed", "Thu", "Fri", "Sat"]
closed_dates = [2027-01-15]
[services]
trim = 30
haircut = 45
colour = 60
"""

NOW = datetime(2027, 1, 11, 12, 0, tzinfo=UTC)  # a Monday


def at(hour: int, minute: int = 0, day: int = 12) -> datetime:
    """A time in January 2027, when London is on UTC. The 12th is a Tuesday."""
    return datetime(2027, 1, day, hour, minute, tzinfo=UTC)


class FakeCalendar:
    def __init__(self):
        self.events: dict[str, Event] = {}
        self.fail_with: str | None = None
        self.before_create = lambda: None
        self._lock = threading.Lock()

    def events_between(self, start, end):
        with self._lock:
            return [e for e in self.events.values() if e.start < end and start < e.end]

    def delete(self, event_id):
        del self.events[event_id]

    def create(self, event):
        self.before_create()
        if self.fail_with == "refused":
            raise CalendarError("no")
        if self.fail_with == "lost request":
            raise WriteUncertain("timeout")
        with self._lock:
            assert event.id not in self.events
            self.events[event.id] = event
        if self.fail_with == "lost reply":
            raise WriteUncertain("timeout")
