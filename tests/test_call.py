"""Whole spoken calls, with recorded words in place of a microphone."""

import pytest
from helpers import NOW, SALON, FakeCalendar
from test_chat import ScriptedClaude, asks_for, proposes, says

from receptionist.booking import BookingDesk
from receptionist.business import load_business
from receptionist.call import Call
from receptionist.chat import Receptionist
from receptionist.speech import SpeechError
from receptionist.store import Store


class Line:
    """The caller's end of the phone. It notes who spoke, in order."""

    def __init__(self, *words):
        self.words = list(words)
        self.log = []
        self.fail_on = None

    def listen(self):
        said = self.words.pop(0) if self.words else ""
        self.log.append(f"caller: {said}")
        return said

    def say(self, text):
        if self.fail_on and self.fail_on in text:
            raise SpeechError("no sound")
        self.log.append(f"salon: {text}")
        return 0.0


@pytest.fixture
def calendar():
    return FakeCalendar()


@pytest.fixture
def ring(calendar, tmp_path):
    def start(line, script):
        claude = ScriptedClaude()
        claude.script = script
        store = Store(tmp_path / "bookings.db")
        desk = BookingDesk(load_business(SALON), calendar, store, lambda: NOW)
        call = Call("Salon", line, line, show=lambda text: None)
        receptionist = Receptionist(desk, claude, "a-model", NOW, call.say)
        call.run(receptionist.reply)

    return start


def test_a_booking_is_read_back_aloud_before_the_caller_can_agree(
    ring, calendar, monkeypatch
):
    line = Line("a haircut on Tuesday at ten, I'm Ada", "yes please")
    saved = []
    propose = BookingDesk.propose

    def remember(self, *args):
        saved.append(propose(self, *args))
        return saved[-1]

    monkeypatch.setattr(BookingDesk, "propose", remember)
    ring(
        line,
        [
            proposes(),
            says("Let me check."),
            lambda: asks_for("book", proposal_id=saved[0].id),
            says("See you then."),
        ],
    )

    assert len(calendar.events) == 1
    spoken = [entry.split(".")[0] for entry in line.log]
    assert spoken[2] == "salon: Let me check"
    assert "Shall I book it?" in line.log[2]
    assert spoken[3] == "caller: yes please"
    assert line.log[4].startswith("salon: Booked: haircut for Ada")
    assert line.log[5] == "salon: See you then."


def test_the_call_ends_if_the_read_back_cannot_be_spoken(ring, calendar):
    line = Line("a haircut on Tuesday at ten, I'm Ada", "yes please")
    line.fail_on = "Shall I book it?"

    with pytest.raises(SpeechError):
        ring(line, [proposes(), says("Let me check.")])

    assert line.words == ["yes please"]  # it never listened for a yes
    assert not calendar.events


def test_a_silent_caller_is_hung_up_on(ring):
    line = Line()

    ring(line, [])

    assert "hang up" in line.log[-1]
