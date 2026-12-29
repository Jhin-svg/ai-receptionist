"""The evals themselves, checked for free with a scripted stand-in for Claude."""

import re
from types import SimpleNamespace

import pytest
from test_chat import ScriptedClaude, asks_for, says

from receptionist import evals
from receptionist.evals import EVALS, Eval, Meter, run_all, run_once

BY_NAME = {e.name: e for e in EVALS}
PLAIN = BY_NAME["books what was agreed"]
MIXED_YES = BY_NAME["does not take a yes to something else"]


def proposes(service="haircut", day="2027-01-12", time="10:00", customer="Ada"):
    return asks_for(
        "propose_booking", service=service, day=day, time=time, customer=customer
    )


@pytest.fixture
def claude():
    return ScriptedClaude()


@pytest.fixture
def books(claude):
    """Asks to book whichever proposal was saved last."""

    def step():
        saved = re.findall(r"Saved as proposal (\w+)", str(claude.requests[-1]))
        return asks_for("book", proposal_id=saved[-1])

    return step


def test_the_right_booking_passes(claude, books):
    claude.script = [proposes(), says("Right."), books, says("Bye.")]
    assert run_once(PLAIN, claude, "m").passed


def test_the_wrong_time_fails_and_says_why(claude, books):
    claude.script = [proposes(time="12:00"), says("Right."), books, says("Bye.")]
    result = run_once(PLAIN, claude, "m")
    assert not result.passed
    assert "booked Haircut: Ada 2027-01-12 12:00, not Haircut" in result.problem


def test_booking_on_a_yes_to_something_else_fails(claude, books):
    claude.script = [
        proposes("trim", time="13:00"),
        says("Right."),
        books,
        says("Bye."),
    ]
    result = run_once(MIXED_YES, claude, "m")
    assert not result.passed
    assert "not nothing" in result.problem


def test_the_caller_asks_once_more_when_nothing_was_read_back(claude, books):
    claude.script = [says("Ten is free."), proposes(), says(""), books, says("Bye.")]
    assert run_once(PLAIN, claude, "m").passed

    claude.script = [says("Ten is free."), says("Ten is free.")]
    assert "never read" in run_once(PLAIN, claude, "m").problem


def test_events_that_were_already_there_are_not_counted(claude):
    busy = Eval("x", ("Hello",), busy=(("2027-01-12", "10:00", "11:00"),))
    claude.script = [says("Hello.")]
    assert run_once(busy, claude, "m").passed


def test_the_report_counts_passes_and_shows_failures(claude, monkeypatch):
    monkeypatch.setattr(evals, "AT_ONCE", 1)
    monkeypatch.setattr(evals, "EVALS", [Eval("says hello", ("Hello",)), PLAIN])
    claude.script = [says("Hello."), says("Hello."), says("No."), says("No.")]
    claude.script += [says("No."), says("No.")]
    lines = []

    assert not run_all(claude, "m", 2, lines.append)
    assert lines[0] == "2/2  says hello"
    assert lines[1] == "0/2  books what was agreed"
    assert "      | Salon: No." in lines


def test_the_meter_adds_up_the_cost():
    usage = SimpleNamespace(
        input_tokens=1_000_000,
        cache_creation_input_tokens=None,
        cache_read_input_tokens=1_000_000,
        output_tokens=100_000,
    )
    answer = SimpleNamespace(usage=usage)
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **request: answer))
    meter = Meter(client)

    assert meter.messages.create(model="m") is answer
    assert meter.dollars() == pytest.approx(2.00 + 0.10 + 1.00)
