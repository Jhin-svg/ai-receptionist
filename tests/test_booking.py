from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier

import pytest
from helpers import NOW, SALON, FakeCalendar, at

from receptionist.booking import (
    STALE_AFTER,
    BookingDesk,
    BookingRefused,
    BookingUncertain,
    SlotTaken,
)
from receptionist.business import load_business
from receptionist.calendar_api import CalendarError, Event
from receptionist.store import Store

TUESDAY = date(2027, 1, 12)
TEN = at(10)


class Clock:
    now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def calendar():
    return FakeCalendar()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def new_desk(tmp_path, calendar, clock):
    """Makes desks that share one database file, like separate programs."""
    return lambda: BookingDesk(
        load_business(SALON), calendar, Store(tmp_path / "bookings.db"), clock
    )


@pytest.fixture
def desk(new_desk):
    return new_desk()


def confirmed(desk, service="haircut", start=TEN, name="Ada"):
    return desk.confirm(desk.propose(service, start, name).id)


# --- Finding times


def test_an_empty_day_offers_every_start_that_fits(desk):
    times = desk.find_times("colour", TUESDAY)
    assert times[0] == at(9)
    assert times[-1] == at(16)


def test_busy_periods_are_left_out_but_back_to_back_is_allowed(desk, calendar):
    calendar.events["x"] = Event("x", at(10), at(11))
    times = desk.find_times("trim", TUESDAY)
    assert at(9, 30) in times
    assert at(9, 45) not in times
    assert at(10, 45) not in times
    assert at(11) in times


def test_closed_days_have_no_times(desk):
    assert desk.find_times("trim", date(2027, 1, 11)) == []


def test_times_that_have_passed_are_left_out(desk, clock):
    clock.now = at(15)
    assert desk.find_times("trim", TUESDAY)[0] == at(15, 15)


def test_opening_time_stays_at_nine_when_the_clocks_change(desk):
    # London is an hour ahead of UTC in summer.
    summer = desk.find_times("trim", date(2027, 7, 6))
    assert summer[0] == datetime(2027, 7, 6, 8, tzinfo=UTC)


# --- Proposing


@pytest.mark.parametrize(
    "service, start",
    [
        ("shave", at(10)),
        ("trim", at(8, 45)),
        ("trim", at(16, 45)),
        ("trim", at(10, 5)),
        ("trim", at(10, day=17)),
        ("trim", at(10, day=8)),
    ],
    ids=["unknown service", "early", "late", "off the grid", "Sunday", "past"],
)
def test_impossible_requests_are_refused(desk, service, start):
    with pytest.raises(BookingRefused):
        desk.propose(service, start, "Ada")


def test_a_proposal_writes_nothing_to_the_calendar(desk, calendar):
    desk.propose("trim", at(10), "Ada")
    assert calendar.events == {}


# --- Booking


def test_nothing_is_booked_without_a_yes(desk, calendar):
    p = desk.propose("trim", at(10), "Ada")
    with pytest.raises(BookingRefused, match="not said yes"):
        desk.book(p.id)
    assert calendar.events == {}


def test_a_confirmed_proposal_is_booked_as_read_back(desk, calendar):
    p = confirmed(desk)
    desk.book(p.id)
    assert calendar.events[p.id] == Event(p.id, at(10), at(10, 45), "Haircut: Ada")


def test_booking_twice_makes_one_event(desk, calendar):
    p = confirmed(desk)
    desk.book(p.id)
    desk.book(p.id)
    assert len(calendar.events) == 1


def test_an_event_added_by_hand_after_the_offer_wins(desk, calendar):
    p = confirmed(desk)
    calendar.events["x"] = Event("x", at(10, 30), at(11))
    with pytest.raises(SlotTaken):
        desk.book(p.id)
    assert list(calendar.events) == ["x"]


def test_an_event_added_by_hand_during_the_write_is_reported(desk, calendar):
    p = confirmed(desk)
    by_hand = Event("x", at(10), at(11))
    calendar.before_create = lambda: calendar.events.update(x=by_hand)
    assert desk.book(p.id).clashes == (by_hand,)


# --- Two callers at once


def test_overlapping_bookings_at_the_same_moment_give_one_winner(new_desk, calendar):
    first = confirmed(new_desk(), start=at(10), name="Ada")
    second = confirmed(new_desk(), start=at(10, 30), name="Grace")
    # Both must have passed every earlier check before either one claims.
    barrier = Barrier(2)

    def attempt(p):
        desk = new_desk()
        claim = desk._claim

        def claim_together(proposal):
            barrier.wait(timeout=5)
            claim(proposal)

        desk._claim = claim_together
        try:
            desk.book(p.id)
            return "booked"
        except SlotTaken:
            return "refused"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, [first, second]))
    assert sorted(results) == ["booked", "refused"]
    assert len(calendar.events) == 1


def test_the_claim_alone_stops_a_booking_the_calendar_cannot_see_yet(
    new_desk, calendar
):
    first, second = (confirmed(new_desk(), name=n) for n in ("Ada", "Grace"))

    def second_caller_arrives():
        calendar.before_create = lambda: None
        with pytest.raises(SlotTaken):
            new_desk().book(second.id)

    calendar.before_create = second_caller_arrives
    new_desk().book(first.id)
    assert list(calendar.events) == [first.id]


# --- When the calendar fails


def test_a_refused_write_frees_the_time(desk, calendar):
    p, other = confirmed(desk), confirmed(desk, name="Grace")
    calendar.fail_with = "refused"
    with pytest.raises(CalendarError):
        desk.book(p.id)
    calendar.fail_with = None
    desk.book(other.id)
    assert list(calendar.events) == [other.id]


def test_a_lost_reply_is_still_recognised_as_booked(desk, calendar):
    p = confirmed(desk)
    calendar.fail_with = "lost reply"
    assert desk.book(p.id).proposal.status == "booked"


def test_an_unanswered_write_holds_the_time_then_can_be_resumed(desk, calendar, clock):
    p, other = confirmed(desk), confirmed(desk, name="Grace")
    calendar.fail_with = "lost request"
    with pytest.raises(BookingUncertain):
        desk.book(p.id)
    calendar.fail_with = None

    with pytest.raises(SlotTaken):
        desk.book(other.id)
    assert at(10) not in desk.find_times("haircut", TUESDAY)
    with pytest.raises(BookingUncertain):
        desk.book(p.id)  # too soon: the first attempt may still be running

    clock.now += STALE_AFTER + timedelta(seconds=1)
    desk.book(p.id)
    assert list(calendar.events) == [p.id]


def test_deleting_an_event_in_the_calendar_frees_its_time(desk, calendar):
    p = confirmed(desk)
    desk.book(p.id)
    calendar.delete(p.id)
    again = confirmed(desk, name="Grace")
    desk.book(again.id)
    assert list(calendar.events) == [again.id]


def test_a_crash_before_the_write_is_resumed_and_booked_once(desk, calendar, clock):
    p = confirmed(desk)
    assert desk._store.claim(p, clock.now)  # then the program crashes
    clock.now += STALE_AFTER

    desk.book(p.id)
    desk.book(p.id)
    assert list(calendar.events) == [p.id]


def test_a_write_that_lands_late_is_recognised_not_repeated(desk, calendar, clock):
    p = confirmed(desk)
    assert desk._store.claim(p, clock.now)
    clock.now += STALE_AFTER
    look, looks = calendar.events_between, []

    def lands_after_the_first_look(start, end):
        found = look(start, end)
        if not looks:
            calendar.events["g1"] = Event(p.id, p.start, p.end)
        looks.append(found)
        return found

    calendar.events_between = lands_after_the_first_look
    assert desk.book(p.id).clashes == ()
    assert list(calendar.events) == ["g1"]


def test_a_second_copy_of_our_own_event_is_reported(desk, calendar):
    p = confirmed(desk)
    copy = Event(p.id, p.start, p.end, "copy")
    create = calendar.create

    def create_twice(event):
        create(event)
        calendar.events["copy"] = copy

    calendar.create = create_twice
    assert len(desk.book(p.id).clashes) == 1


def test_a_holiday_on_an_open_weekday_is_closed(desk):
    friday = date(2027, 1, 15)
    assert desk.find_times("trim", friday) == []
    with pytest.raises(BookingRefused, match="closed"):
        desk.propose("trim", at(10, day=15), "Ada")
