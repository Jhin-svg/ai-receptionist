import re
from types import SimpleNamespace

import httpx2
import pytest
from helpers import FakeCalendar

from receptionist import cli


@pytest.fixture
def calendar(monkeypatch, tmp_path):
    calendar = FakeCalendar()
    monkeypatch.setenv("RECEPTIONIST_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "open_calendar", lambda home, timezone: calendar)
    return calendar


@pytest.fixture
def type_in(monkeypatch):
    def run(*words):
        monkeypatch.setattr("sys.argv", ["receptionist", *words])
        return cli.main()

    return run


def test_a_booking_can_be_made_with_typed_commands(calendar, type_in, capsys):
    # A Tuesday far enough ahead that this test does not expire.
    day = "2090-01-10"
    assert type_in("propose", "trim", day, "10:00", "Sam Example") == 0
    said = capsys.readouterr().out
    assert "trim for Sam Example, Tuesday 10 January 2090 at 10:00" in said
    proposal = re.search(r"confirm (\w+)", said)[1]

    assert type_in("book", proposal) == 1
    assert "not said yes" in capsys.readouterr().err

    assert type_in("confirm", proposal) == 0
    assert type_in("book", proposal) == 0
    assert list(calendar.events) == [proposal]


def test_the_race_command_books_one_of_two_callers(calendar, type_in, capsys):
    assert type_in("race") == 0
    out = capsys.readouterr().out
    assert out.count(": booked") == 1
    assert out.count("Someone has just taken that time") == 1
    assert len(calendar.events) == 1


def test_talk_asks_for_a_deepgram_key(calendar, type_in, capsys, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    assert type_in("talk") == 1
    assert "DEEPGRAM_API_KEY" in capsys.readouterr().err


def test_a_refused_claude_key_is_named_as_the_problem():
    def reply(said):
        response = httpx2.Response(401, request=httpx2.Request("POST", "http://x"))
        raise cli.anthropic.AuthenticationError("no", response=response, body=None)

    with pytest.raises(cli.ChatEnded, match="refused your API key"):
        cli.answer(SimpleNamespace(reply=reply), "hello")


def test_chat_says_how_to_sign_in_when_claude_has_no_credentials(
    calendar, type_in, capsys, monkeypatch
):
    nobody = SimpleNamespace(api_key=None, auth_token=None, credentials=None)
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: nobody)
    assert type_in("chat") == 1
    assert "ant auth login" in capsys.readouterr().err
