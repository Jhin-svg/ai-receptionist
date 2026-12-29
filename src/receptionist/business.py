"""The business's rules: what it offers and when it is open."""

import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from importlib.resources import files
from zoneinfo import ZoneInfo

# Appointments start on a 15-minute grid and fill whole blocks of it.
# The double-booking guard in store.py claims these blocks one by one.
BLOCK = timedelta(minutes=15)
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


@dataclass(frozen=True)
class Business:
    name: str
    timezone: ZoneInfo
    opens: time
    closes: time
    open_days: frozenset[int]
    closed_dates: frozenset[date]
    services: dict[str, timedelta]

    def hours_on(self, day: date) -> tuple[datetime, datetime] | None:
        """Opening and closing time on a day, in UTC, or None if closed.

        Opening hours are local wall-clock times, but everything else in the
        app works in UTC. Converting here, per day, is what keeps 9:00 at 9:00
        when the clocks change.
        """
        if day.weekday() not in self.open_days or day in self.closed_dates:
            return None
        opens = datetime.combine(day, self.opens, self.timezone)
        closes = datetime.combine(day, self.closes, self.timezone)
        return opens.astimezone(UTC), closes.astimezone(UTC)

    def at(self, day: str, clock: str) -> datetime:
        """A local time written as YYYY-MM-DD and HH:MM."""
        start = datetime.combine(date.fromisoformat(day), time.fromisoformat(clock))
        if start.tzinfo is not None:
            raise ValueError("Give the time as HH:MM, without a time zone.")
        return start.replace(tzinfo=self.timezone)


def load_business(text: str | None = None) -> Business:
    if text is None:
        text = files("receptionist").joinpath("business.toml").read_text("utf-8")
    raw = tomllib.loads(text)
    services = {
        name.lower(): timedelta(minutes=minutes)
        for name, minutes in raw["services"].items()
    }
    for name, length in services.items():
        if length <= timedelta(0) or length % BLOCK:
            raise ValueError(f"{name}: length must be a multiple of 15 minutes")
    return Business(
        name=raw["name"],
        timezone=ZoneInfo(raw["timezone"]),
        opens=time.fromisoformat(raw["opens"]),
        closes=time.fromisoformat(raw["closes"]),
        open_days=frozenset(DAYS.index(day) for day in raw["open_days"]),
        closed_dates=frozenset(raw.get("closed_dates", [])),
        services=services,
    )
