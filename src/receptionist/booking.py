"""The booking tools. Every rule that must not be broken is enforced here.

A language model asks for these by name. It can ask for anything;
this code decides what actually happens.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from . import store as status
from .business import BLOCK, Business
from .calendar_api import Calendar, CalendarError, Event, WriteUncertain
from .store import Proposal, Store

# How long an unfinished attempt is left alone before another may resume it.
# It must be longer than one whole attempt, network timeouts included.
STALE_AFTER = timedelta(minutes=3)


class BookingRefused(Exception):
    """A rule was broken. The message is safe to read to the caller."""


class SlotTaken(BookingRefused):
    """Someone else has that time."""


class BookingUncertain(Exception):
    """The calendar did not answer. The time stays held until we find out."""


@dataclass(frozen=True)
class Booked:
    proposal: Proposal
    # Events someone added by hand at the same moment. See book().
    clashes: tuple[Event, ...] = ()


class BookingDesk:
    def __init__(
        self,
        business: Business,
        calendar: Calendar,
        store: Store,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.business = business
        self._calendar = calendar
        self._store = store
        self.now = now

    # --- The three tools -------------------------------------------------

    def find_times(self, service: str, day: date) -> list[datetime]:
        """Start times on a day when this service fits, in UTC."""
        length = self._length(service)
        hours = self.business.hours_on(day)
        if hours is None:
            return []
        opens, closes = hours
        busy = self._busy(opens, closes)
        now = self.now()
        times = []
        start = opens
        while start + length <= closes:
            end = start + length
            if start > now and not any(b < end and start < e for b, e in busy):
                times.append(start)
            start += BLOCK
        return times

    def propose(self, service: str, start: datetime, customer: str) -> Proposal:
        """Write down exactly what will be read back. This books nothing."""
        length = self._length(service)
        customer = " ".join(customer.split())
        if not customer or len(customer) > 100:
            raise BookingRefused("I need a name for the booking.")
        if start.tzinfo is None:
            raise ValueError("start needs a time zone")
        start = start.astimezone(UTC)
        self._check_hours(start, start + length)
        if self._calendar.events_between(start, start + length):
            raise SlotTaken("That time is already taken.")
        # The calendar event carries this ID too, so we can recognise it later.
        proposal = Proposal(
            id=uuid.uuid4().hex,
            service=service.lower(),
            customer=customer,
            start=start,
            end=start + length,
        )
        self._store.add(proposal)
        return proposal

    def book(self, proposal_id: str) -> Booked:
        """Book a confirmed proposal, once, however often this is called."""
        p = self._proposal(proposal_id)
        if p.status == status.BOOKED:
            return Booked(p)
        if p.status == status.PROPOSED:
            raise BookingRefused("The caller has not said yes to this yet.")
        if p.status == status.CANCELLED:
            raise BookingRefused("That booking was cancelled.")
        if p.status == status.BOOKING:
            return self._resume(p)

        if p.start <= self.now():
            raise BookingRefused("That time has already passed.")
        self._claim(p)
        return self._write(p)

    # --- Called by the app, never offered to the model -------------------

    def confirm(self, proposal_id: str) -> Proposal:
        """Record that the caller heard the details and said yes."""
        p = self._proposal(proposal_id)
        self._store.move(p.id, status.PROPOSED, status.CONFIRMED)
        return self._proposal(p.id)

    def look_up(self, proposal_id: str) -> Proposal:
        """The proposal as it is saved now."""
        return self._proposal(proposal_id)

    def describe(self, p: Proposal) -> str:
        """The details in words, always built from what is saved."""
        start = p.start.astimezone(self.business.timezone)
        minutes = int((p.end - p.start).total_seconds() // 60)
        return (
            f"{p.service} for {p.customer}, {start:%A} {start.day} {start:%B %Y}"
            f" at {start:%H:%M}, {minutes} minutes"
        )

    # --- How a booking is made safe --------------------------------------

    def _claim(self, p: Proposal) -> None:
        """Take the blocks in our own database before touching the calendar."""
        if self._store.claim(p, self.now()):
            return
        # The blocks may belong to a booking that someone has since deleted or
        # moved in the calendar itself. If so, free them and try once more.
        for holder in self._store.holders(p.start, p.end):
            if holder.status == status.BOOKED:
                if not self._in_calendar(holder):
                    self._store.release(holder.id, status.BOOKED, status.CANCELLED)
        if not self._store.claim(p, self.now()):
            raise SlotTaken("Someone has just taken that time.")

    def _resume(self, p: Proposal) -> Booked:
        """Finish an attempt that crashed or lost its connection."""
        if self.now() - p.started_at < STALE_AFTER:
            raise BookingUncertain(
                "This booking is still being made. Try again in a few minutes."
            )
        if not self._store.take_over(p, self.now()):
            raise BookingUncertain("This booking is being checked elsewhere.")
        if self._in_calendar(p):
            return self._finish(p)
        if p.start <= self.now():
            self._store.release(p.id, status.BOOKING, status.CONFIRMED)
            raise BookingRefused("That time has already passed.")
        return self._write(p)

    def _write(self, p: Proposal) -> Booked:
        """Recheck the calendar and create the event. We hold the claim."""
        try:
            # The claim stops other receptionists. This catches an event that
            # a person added by hand since the caller was offered the time.
            there = self._calendar.events_between(p.start, p.end)
            if any(event.id == p.id for event in there):
                return self._finish(p)  # an earlier attempt arrived late
            if there:
                raise SlotTaken("Someone has just taken that time.")
            title = f"{p.service.capitalize()}: {p.customer}"
            self._calendar.create(Event(p.id, p.start, p.end, title))
        except (SlotTaken, CalendarError):
            # Definitely not booked, so let the time go.
            self._store.release(p.id, status.BOOKING, status.CONFIRMED)
            raise
        except WriteUncertain:
            if not self._arrived(p):
                raise BookingUncertain(
                    "The calendar did not answer, so I can't say yet whether"
                    " this is booked. The time is held; try again in a few minutes."
                ) from None
        return self._finish(p)

    def _finish(self, p: Proposal) -> Booked:
        self._store.move(p.id, status.BOOKING, status.BOOKED)
        # Google offers no way to lock a calendar, so a person could still add
        # an event between our recheck and our write. We can't prevent that,
        # but we can notice it and say so.
        try:
            clashes = self._calendar.events_between(p.start, p.end)
        except CalendarError:
            clashes = []
        ours = next((event for event in clashes if event.id == p.id), None)
        if ours:
            clashes.remove(ours)  # just the one: a second copy is a clash
        return Booked(self._proposal(p.id), tuple(clashes))

    def _in_calendar(self, p: Proposal) -> bool:
        """Whether this booking's event is there, at the time we booked."""
        return any(
            (event.id, event.start, event.end) == (p.id, p.start, p.end)
            for event in self._calendar.events_between(p.start, p.end)
        )

    def _arrived(self, p: Proposal) -> bool:
        try:
            return self._in_calendar(p)
        except CalendarError:
            return False

    # --- Small helpers ---------------------------------------------------

    def _proposal(self, proposal_id: str) -> Proposal:
        p = self._store.get(proposal_id)
        if p is None:
            raise BookingRefused("I can't find that proposal.")
        return p

    def _length(self, service: str) -> timedelta:
        try:
            return self.business.services[service.lower()]
        except KeyError:
            offered = ", ".join(self.business.services)
            raise BookingRefused(
                f"We don't offer {service!r}. We offer: {offered}."
            ) from None

    def _check_hours(self, start: datetime, end: datetime) -> None:
        if start <= self.now():
            raise BookingRefused("That time has already passed.")
        hours = self.business.hours_on(start.astimezone(self.business.timezone).date())
        if hours is None:
            raise BookingRefused("We're closed that day.")
        opens, closes = hours
        if start < opens or end > closes:
            raise BookingRefused("That's outside our opening hours.")
        if (start - opens) % BLOCK:
            raise BookingRefused("Appointments start every 15 minutes.")

    def _busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        busy = [(e.start, e.end) for e in self._calendar.events_between(start, end)]
        # Bookings that are still being written are not in the calendar yet.
        busy += [
            (p.start, p.end)
            for p in self._store.holders(start, end)
            if p.status == status.BOOKING
        ]
        return busy
