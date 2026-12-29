"""The web page's side of a call. The page itself only draws what it is sent."""

import json
import time
from contextlib import contextmanager

import pytest
from helpers import NOW, SALON, FakeCalendar, at
from starlette.testclient import TestClient
from test_chat import ScriptedClaude, asks_for, proposes, says

from receptionist import web
from receptionist.booking import BookingDesk
from receptionist.business import load_business
from receptionist.calendar_api import CalendarError, Event
from receptionist.chat import Receptionist
from receptionist.speech import SpeechError
from receptionist.store import Store

BUSINESS = load_business(SALON)
OURS = {"origin": "http://127.0.0.1"}


def wait_for(check):
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.01)


class Salon:
    """A phone and a board, with a scripted caller and a scripted Claude."""

    def __init__(self, folder):
        self.folder = folder
        self.calendar = FakeCalendar()
        self.claude = ScriptedClaude()
        self.board = web.Board("Salon")
        self.diary = web.Diary(self.board, BUSINESS, self.calendar, lambda: NOW)
        self.words = []  # what the caller says, or something to do instead
        self.on_say = lambda words: None
        self.seen = []  # the board, each time the caller could speak
        self.phone = web.Phone(
            self.board,
            self.diary,
            BUSINESS,
            lambda stop: (self, self),
            self.receptionist,
            lambda receptionist, said: receptionist.reply(said),
        )

    def receptionist(self, announce):
        desk = BookingDesk(
            BUSINESS, self.calendar, Store(self.folder / "b.db"), lambda: NOW
        )
        return Receptionist(desk, self.claude, "a-model", NOW, announce)

    def listen(self):
        self.seen.append(json.loads(self.board.as_json()[1]))
        said = self.words.pop(0) if self.words else ""
        return said() if callable(said) else said

    def say(self, words):
        self.on_say(words)
        return 0.0

    def call(self):
        assert self.phone.start()
        self.phone.wait(5)
        assert self.board["status"] == "ended"

    def book(self):
        """Claude asks to book whatever was proposed."""
        return asks_for("book", proposal_id=self.board["booking"]["id"])


@pytest.fixture
def salon(tmp_path):
    return Salon(tmp_path)


def test_a_booking_is_pencilled_in_and_then_booked(salon):
    salon.words = ["a haircut on Tuesday at ten, I'm Ada", "yes please"]
    salon.claude.script = [
        proposes(),
        says("Let me check."),
        salon.book,
        says("See you then."),
    ]

    salon.call()

    before, answering, after = (seen["booking"] for seen in salon.seen)
    assert before is None
    assert answering["state"] == "waiting"
    assert (answering["title"], answering["from"]) == ("Haircut: Ada", 600)
    assert after["state"] == "booked"
    assert [line["who"] for line in salon.board["lines"]][:3] == [
        "salon",
        "caller",
        "salon",
    ]
    wait_for(lambda: salon.board["diary"]["entries"])
    assert salon.board["diary"]["day"] == "Tuesday 12 January"
    assert salon.board["diary"]["entries"][0]["title"] == "Haircut: Ada"


def test_a_booking_nobody_agreed_to_is_rubbed_out(salon):
    salon.words = ["a haircut on Tuesday at ten, I'm Ada"]
    salon.claude.script = [proposes(), says("Let me check.")]

    salon.call()

    assert salon.seen[1]["booking"]["state"] == "waiting"
    assert salon.board["booking"] is None


def test_a_booking_the_calendar_never_answered_is_not_called_booked(salon):
    salon.words = ["a haircut on Tuesday at ten, I'm Ada", "yes please"]
    salon.claude.script = [proposes(), says("Hm."), salon.book, says("Not sure.")]
    salon.calendar.fail_with = "lost request"

    salon.call()

    assert salon.board["booking"]["state"] == "unknown"


def test_hanging_up_during_the_read_back_books_nothing(salon):
    salon.words = ["a haircut on Tuesday at ten, I'm Ada", "yes please"]
    salon.claude.script = [proposes(), says("Let me check.")]
    salon.on_say = lambda words: "Shall I book" in words and salon.phone.hang_up()

    salon.call()

    assert salon.words == ["yes please"]
    assert not salon.calendar.events
    assert salon.board["problem"] is None


def test_a_yes_cut_short_by_hanging_up_is_not_a_yes(salon):
    def yes_but():
        salon.phone.hang_up()
        return "yes"

    salon.words = ["a haircut on Tuesday at ten, I'm Ada", yes_but]
    salon.claude.script = [proposes(), says("Let me check.")]

    salon.call()

    assert not salon.calendar.events


def test_only_one_call_at_a_time(salon):
    def try_another():
        assert not salon.phone.start()
        return ""

    salon.words = [try_another]
    salon.call()
    assert salon.board["problem"] is None

    salon.call()  # and the line is free again afterwards


def test_a_problem_is_shown_and_ends_the_call(salon):
    def no_microphone():
        raise SpeechError("The microphone is sending only silence.")

    salon.words = [no_microphone]
    salon.call()

    assert "microphone" in salon.board["problem"]


def test_the_diary_can_fail_without_the_page(salon):
    wait_for(lambda: salon.board["diary"])

    def broken(start, end):
        raise CalendarError("no answer")

    salon.calendar.events_between = broken
    salon.diary.show(at(9).date())
    wait_for(lambda: salon.board["diary"]["problem"])
    assert "no answer" in salon.board["diary"]["problem"]


def test_the_diary_shows_local_times(salon, tmp_path):
    summer = at(9).replace(month=7, day=13)  # London is an hour ahead of UTC
    salon.calendar.create(Event("x", summer, summer.replace(hour=10), "Colour"))
    salon.diary.show(summer.date())
    wait_for(lambda: salon.board["diary"] and salon.board["diary"]["entries"])
    entry = salon.board["diary"]["entries"][0]
    assert (entry["from"], entry["to"]) == (600, 660)


def test_hanging_up_stops_the_microphone_and_the_speaker():
    stop = web.threading.Event()
    played = []

    @contextmanager
    def microphone():
        yield iter(lambda: b"\1\1", None)

    with web.until(stop, microphone)() as chunks:
        assert next(chunks)
        stop.set()
        assert list(chunks) == []
    web.play_until(stop, lambda sound: played.extend(sound))([b"\1\1"])
    assert played == []


@pytest.fixture
def browser(salon):
    app = web.make_app(salon.board, salon.phone)
    return TestClient(app, base_url="http://127.0.0.1")


def test_the_page_can_start_a_call(salon, browser):
    assert browser.get("/").status_code == 200
    assert browser.post("/start", headers=OURS).json() == {"started": True}
    salon.phone.wait(5)
    assert salon.board["status"] == "ended"


@pytest.mark.parametrize("headers", [{}, {"origin": "https://example.com"}])
def test_other_websites_cannot_start_a_call(salon, browser, headers):
    assert browser.post("/start", headers=headers).status_code == 403
    assert browser.post("/hang-up", headers=headers).status_code == 403
    assert salon.board["status"] == "ready"


def test_other_names_for_this_computer_are_refused(browser):
    # A website can point its own name at 127.0.0.1 to look like our page.
    headers = {"host": "example.com", "origin": "http://example.com"}
    assert browser.post("/start", headers=headers).status_code == 400
