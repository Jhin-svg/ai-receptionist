"""GoogleCalendar against a small MCP server on this computer.

The real MCP client and real HTTP are used, so lost connections, timeouts and
error codes behave as they would with Google. Only the answers are made up.
"""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from receptionist.calendar_api import (
    CalendarError,
    Event,
    SignInNeeded,
    WriteUncertain,
)
from receptionist.google_calendar import GoogleCalendar, GoogleTools, find_calendar

LONDON = ZoneInfo("Europe/London")
START = datetime(2027, 6, 1, 9, 0, tzinfo=UTC)  # 10:00 in London
END = START + timedelta(hours=8)
ID = "0123456789abcdef0123456789abcdef"
NEW = Event(ID, START, START + timedelta(minutes=45), "Haircut: Ada")


class SignedIn:
    valid = True
    token = "test-token"


class FakeGoogle:
    """Answers tool calls from a list, and remembers what it was asked."""

    def __init__(self):
        self.answers: list = []
        self.calls: list[tuple[str, dict]] = []
        self.tokens: set[str | None] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.handle(self, json.loads(body))

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/mcp"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def handle(self, http, message):
        self.tokens.add(http.headers["Authorization"])
        if message["method"] == "initialize":
            return self._send(
                http,
                message,
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake", "version": "1"},
                },
            )
        if message["method"] == "notifications/initialized":
            http.send_response(202)
            http.send_header("Content-Length", "0")
            return http.end_headers()
        if message["method"] != "tools/call":
            return self._send(http, message, None)

        self.calls.append((message["params"]["name"], message["params"]["arguments"]))
        answer = self.answers.pop(0)
        if answer == "hang up":
            return http.connection.close()
        if answer == "too slow":
            return time.sleep(1.5)
        if isinstance(answer, int):
            return self._send(http, message, None, answer)
        failed = isinstance(answer, str)
        result = {
            "content": [{"type": "text", "text": answer if failed else ""}],
            "isError": failed,
        }
        if not failed:
            result["structuredContent"] = answer
        self._send(http, message, result)

    def _send(self, http, message, result, status=200):
        reply = {"jsonrpc": "2.0", "id": message.get("id")}
        if result is None:
            reply["error"] = {"code": -32601, "message": "no"}
        else:
            reply["result"] = result
        body = json.dumps(reply).encode()
        http.send_response(status)
        http.send_header("Content-Type", "application/json")
        http.send_header("Content-Length", str(len(body)))
        http.end_headers()
        http.wfile.write(body)


@pytest.fixture
def google():
    fake = FakeGoogle()
    yield fake
    fake.close()


@pytest.fixture
def tools(google):
    return GoogleTools(SignedIn(), google.url, timeout=1)


@pytest.fixture
def calendar(tools):
    return GoogleCalendar(tools, "test-calendar", LONDON)


def item(event_id: str, **extra) -> dict:
    return {
        "id": event_id,
        "start": {"dateTime": "2027-06-01T10:00:00+01:00"},
        "end": {"dateTime": "2027-06-01T10:45:00+01:00"},
        **extra,
    }


def test_events_between_reads_every_page(google, calendar):
    google.answers = [
        {"events": [item("one")], "nextPageToken": "page-2"},
        {"events": [item("two")]},
    ]

    assert [e.id for e in calendar.events_between(START, END)] == ["one", "two"]
    (tool, first), (_, second) = google.calls
    assert tool == "list_events"
    assert first["calendarId"] == "test-calendar"
    assert first["timeZone"] == "Europe/London"
    assert first["startTime"] == "2027-05-31T10:00:00"  # local, a day early
    assert "pageToken" not in first
    assert second["pageToken"] == "page-2"
    assert google.tokens == {"Bearer test-token"}


def test_events_between_skips_cancelled_free_and_outside_events(google, calendar):
    before = {"dateTime": "2027-06-01T09:00:00+01:00"}
    until_start = {"dateTime": "2027-06-01T10:00:00+01:00"}
    events = [
        item("gone", status="cancelled"),
        item("free", availability="AVAILABILITY_FREE"),
        item("ends as we start", start=before, end=until_start),
        item("already running", start=before),
        item("busy", summary="Lunch"),
    ]
    google.answers = [{"events": events}]

    found = calendar.events_between(START, END)

    assert [(e.id, e.title) for e in found] == [
        ("already running", ""),
        ("busy", "Lunch"),
    ]


def test_an_all_day_event_runs_from_local_midnight_to_local_midnight(google, calendar):
    day = {"start": {"date": "2027-06-01"}, "end": {"date": "2027-06-02"}}
    google.answers = [{"events": [{"id": "holiday", **day}]}]

    (event,) = calendar.events_between(START, END)

    # British Summer Time: local midnight is 23:00 UTC the day before.
    assert event.start == datetime(2027, 5, 31, 23, tzinfo=UTC)
    assert event.end == datetime(2027, 6, 1, 23, tzinfo=UTC)


def test_our_own_event_is_known_by_the_id_in_its_description(google, calendar):
    google.answers = [{"id": "chosen-by-google"}]
    calendar.create(NEW)
    ((tool, sent),) = google.calls
    assert tool == "create_event"
    assert sent == {
        "calendarId": "test-calendar",
        "summary": "Haircut: Ada",
        "description": f"Booking ID: {ID}",
        "startTime": "2027-06-01T10:00:00",
        "endTime": "2027-06-01T10:45:00",
        "timeZone": "Europe/London",
    }

    google.answers = [{"events": [item("x", description=sent["description"])]}]
    assert calendar.events_between(START, END)[0].id == ID


@pytest.mark.parametrize("trouble", ["hang up", "too slow", 500, "Internal error"])
def test_a_booking_with_no_clear_answer_is_uncertain_and_sent_once(
    google, calendar, trouble
):
    google.answers = [trouble]

    with pytest.raises(WriteUncertain):
        calendar.create(NEW)

    assert len(google.calls) == 1


@pytest.mark.parametrize("trouble", ["hang up", 500, "Internal error"])
def test_a_failed_read_is_a_plain_calendar_error(google, calendar, trouble):
    google.answers = [trouble]

    with pytest.raises(CalendarError):
        calendar.events_between(START, END)


@pytest.mark.parametrize("status, error", [(401, SignInNeeded), (403, CalendarError)])
def test_a_booking_google_refuses_is_definitely_not_made(
    google, calendar, status, error
):
    google.answers = [status]

    with pytest.raises(error):
        calendar.create(NEW)


def test_a_booking_that_never_left_is_definitely_not_made(google, calendar):
    google.close()

    with pytest.raises(CalendarError):
        calendar.create(NEW)


def test_find_calendar_needs_exactly_one_with_the_name(google, tools):
    ours, other = {"id": "a", "summary": "Test"}, {"id": "b", "summary": "Home"}

    google.answers = [{"calendars": [other, ours]}]
    assert find_calendar(tools, "Test") == "a"

    google.answers = [{"calendars": [other]}]
    with pytest.raises(CalendarError, match="no calendar called"):
        find_calendar(tools, "Test")

    google.answers = [{"calendars": [ours, ours]}]
    with pytest.raises(CalendarError, match="2 calendars"):
        find_calendar(tools, "Test")
