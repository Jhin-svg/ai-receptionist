"""A web page that shows a spoken call as it happens.

The page only shows things and has two buttons. The call itself is the same one
that `talk` makes: this file watches it, and passes on what it sees.
"""

import asyncio
import json
import queue
import socket
import threading
import traceback
import webbrowser
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from importlib.resources import files

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import store as status
from .booking import BookingRefused, BookingUncertain
from .business import Business
from .calendar_api import Calendar, CalendarError
from .call import Call
from .chat import ChatEnded, Receptionist
from .speech import SpeechError
from .store import Proposal

HOST = "127.0.0.1"  # this computer only
EXPLAINED = (BookingRefused, BookingUncertain, CalendarError, ChatEnded, SpeechError)


class HungUp(Exception):
    """Someone pressed the button."""


class Board:
    """Everything the page shows. Several threads write to it."""

    def __init__(self, name: str):
        self._lock = threading.Lock()
        self._shown = {
            "name": name,
            "status": "ready",
            "lines": [],
            "booking": None,
            "diary": None,
            "problem": None,
        }
        self.version = 0

    def update(self, **changes) -> None:
        with self._lock:
            self._shown.update(changes)
            self.version += 1

    def add_line(self, who: str, words: str) -> None:
        with self._lock:
            self._shown["lines"].append({"who": who, "words": words})
            self.version += 1

    def __getitem__(self, key: str):
        with self._lock:
            return self._shown[key]

    def as_json(self) -> tuple[int, str]:
        with self._lock:
            return self.version, json.dumps(self._shown)


class Diary:
    """Keeps one day of the calendar on the board.

    It reads in its own thread, so the caller never waits for the page.
    """

    def __init__(
        self,
        board: Board,
        business: Business,
        calendar: Calendar,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._board = board
        self._business = business
        self._calendar = calendar
        self._wanted: queue.SimpleQueue[date] = queue.SimpleQueue()
        self.show(self._next_open_day(now()))
        threading.Thread(target=self._keep_reading, daemon=True).start()

    def show(self, day: date) -> None:
        """Show this day, freshly read."""
        self._wanted.put(day)

    def _next_open_day(self, now: datetime) -> date:
        day = today = now.astimezone(self._business.timezone).date()
        while day < today + timedelta(days=60):
            hours = self._business.hours_on(day)
            if hours and now < hours[1]:
                return day
            day += timedelta(days=1)
        return today

    def _keep_reading(self) -> None:
        while True:
            day = self._wanted.get()
            try:
                self._board.update(diary=self._read(day))
            except Exception as error:
                # The page can live without the diary. The call goes on.
                shown = self._page(day)
                shown["problem"] = f"Could not read the calendar: {error}"
                self._board.update(diary=shown)

    def _read(self, day: date) -> dict:
        page = self._page(day)
        if hours := self._business.hours_on(day):
            page["entries"] = [
                {"id": event.id, "title": event.title or "Busy"}
                | span(self._business, day, event.start, event.end)
                for event in self._calendar.events_between(*hours)
            ]
        return page

    def _page(self, day: date) -> dict:
        page = {
            "date": day.isoformat(),
            "day": f"{day:%A} {day.day} {day:%B}",
            "entries": [],
            "problem": None,
        }
        if hours := self._business.hours_on(day):
            page |= span(self._business, day, *hours)
        return page


def span(business: Business, day: date, start: datetime, end: datetime) -> dict:
    """Clock times as minutes after midnight, which are easy to draw."""

    def minutes(moment: datetime) -> int:
        local = moment.astimezone(business.timezone)
        days = (local.date() - day).days
        return days * 24 * 60 + local.hour * 60 + local.minute

    return {"from": minutes(start), "to": minutes(end)}


class Phone:
    """Runs one call at a time, in a thread, and reports it to the board."""

    def __init__(
        self,
        board: Board,
        diary: Diary,
        business: Business,
        new_speech: Callable,
        new_receptionist: Callable[[Callable[[str], None]], Receptionist],
        answer: Callable[[Receptionist, str], str],
    ):
        self._board = board
        self._diary = diary
        self._business = business
        self._new_speech = new_speech
        self._new_receptionist = new_receptionist
        self._answer = answer
        self._lock = threading.Lock()
        self._stop: threading.Event | None = None  # set while a call is on
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        with self._lock:
            if self._stop is not None:
                return False
            self._stop = threading.Event()
            self._board.update(
                status="connecting", lines=[], booking=None, problem=None
            )
            self._thread = threading.Thread(
                target=self._run, args=(self._stop,), daemon=True
            )
            self._thread.start()
            return True

    def hang_up(self) -> None:
        with self._lock:
            if self._stop is not None:
                self._stop.set()
                self._board.update(status="hanging up")

    def wait(self, seconds: float) -> None:
        if self._thread is not None:
            self._thread.join(seconds)

    def _run(self, stop: threading.Event) -> None:
        problem = None
        try:
            self._hold_call(stop)
        except HungUp:
            pass
        except EXPLAINED as error:
            # Cutting the sound off makes the speech code complain. Expected.
            if not (stop.is_set() and isinstance(error, SpeechError)):
                problem = str(error)
        except Exception:
            traceback.print_exc()
            problem = "Something went wrong. Terminal shows the details."
        with self._lock:
            self._stop = None
            booking = self._board["booking"]
            if booking and booking["state"] == "waiting":
                booking = None  # nobody said yes
            self._board.update(status="ended", booking=booking, problem=problem)

    def _hold_call(self, stop: threading.Event) -> None:
        ears, voice = self._new_speech(stop)
        line = _Line(self._board, stop, ears, voice)
        call = Call(self._business.name, line, line)

        def announce(words: str) -> None:
            # Only ever called once a booking is in the calendar. Show it
            # before saying it, in case the call is cut off here.
            if booking := self._board["booking"]:
                self._board.update(booking=booking | {"state": "booked"})
                self._diary.show(date.fromisoformat(booking["date"]))
            call.say(words)

        receptionist = self._new_receptionist(announce)

        def reply(said: str) -> str:
            words = self._answer(receptionist, said)
            self._show_booking(receptionist.pending)
            return words

        call.run(reply)

    def _show_booking(self, p: Proposal | None) -> None:
        shown = self._board["booking"]
        if p is None:
            if shown and shown["state"] != "booked":
                self._board.update(booking=None)
            return
        day = p.start.astimezone(self._business.timezone).date()
        # "booking" means that the calendar never answered, so we can't say.
        state = "unknown" if p.status == status.BOOKING else "waiting"
        self._board.update(
            booking={
                "id": p.id,
                "title": f"{p.service.capitalize()}: {p.customer}",
                "date": day.isoformat(),
                "state": state,
            }
            | span(self._business, day, p.start, p.end)
        )
        if not shown or shown["id"] != p.id:
            self._diary.show(day)


class _Line:
    """The call's ears and voice, with the board and the button added."""

    def __init__(self, board: Board, stop: threading.Event, ears, voice):
        self._board = board
        self._stop = stop
        self._ears = ears
        self._voice = voice

    def listen(self) -> str:
        self._now("listening")
        said = self._ears.listen()
        # Hanging up can cut a sentence short. Half a sentence is not an answer.
        self._now("thinking")
        if said:
            self._board.add_line("caller", said)
        return said

    def say(self, words: str) -> float:
        self._now("speaking")
        self._board.add_line("salon", words)
        started = self._voice.say(words)
        self._now("thinking")
        return started

    def _now(self, doing: str) -> None:
        if self._stop.is_set():
            raise HungUp
        self._board.update(status=doing)


def until(stop: threading.Event, microphone: Callable) -> Callable:
    """The same microphone, but it runs dry when someone hangs up."""

    @contextmanager
    def limited():
        with microphone() as chunks:
            yield _cut(stop, chunks)

    return limited


def play_until(stop: threading.Event, play: Callable) -> Callable:
    """The same speaker, but it goes quiet when someone hangs up."""
    return lambda sound: play(_cut(stop, sound))


def _cut(stop: threading.Event, pieces: Iterable[bytes]) -> Iterable[bytes]:
    for piece in pieces:
        if stop.is_set():
            return
        yield piece


# --- The server ----------------------------------------------------------


def make_app(
    board: Board, phone: Phone, closing: Callable[[], bool] = lambda: False
) -> Starlette:
    def page_file(name: str, kind: str) -> Route:
        def send(request: Request) -> Response:
            text = files("receptionist").joinpath("page", name).read_text("utf-8")
            return Response(text, media_type=kind, headers=SAFE)

        return Route("/" if name == "index.html" else f"/{name}", send)

    async def events(request: Request) -> Response:
        return StreamingResponse(
            changes(board, closing), media_type="text/event-stream", headers=SAFE
        )

    def start(request: Request) -> Response:
        if not from_our_page(request):
            return JSONResponse({"error": "not from this page"}, 403)
        return JSONResponse({"started": phone.start()})

    def hang_up(request: Request) -> Response:
        if not from_our_page(request):
            return JSONResponse({"error": "not from this page"}, 403)
        phone.hang_up()
        return JSONResponse({})

    return Starlette(
        routes=[
            page_file("index.html", "text/html"),
            page_file("style.css", "text/css"),
            page_file("page.js", "text/javascript"),
            Route("/events", events),
            Route("/start", start, methods=["POST"]),
            Route("/hang-up", hang_up, methods=["POST"]),
        ],
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=[HOST])],
    )


SAFE = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src data:; frame-ancestors 'none'"
    ),
    "Cache-Control": "no-store",
}


def from_our_page(request: Request) -> bool:
    """Whether our own page sent this.

    Any website open in the same browser can send requests to this computer.
    Without this check, one could switch the microphone on and spend credit.
    Browsers always say which site a POST came from, and sites can't fake it.
    """
    return request.headers.get("origin") == f"http://{request.headers.get('host')}"


async def changes(board: Board, closing: Callable[[], bool]) -> AsyncIterator[str]:
    """Send the whole board now, and again whenever it changes.

    Sending all of it keeps the page simple. A page that was reloaded, or missed
    something, is right again after one message.
    """
    sent = -1
    while not closing():
        if board.version != sent:
            sent, text = board.as_json()
            yield f"data: {text}\n\n"
        await asyncio.sleep(0.05)


def serve(board: Board, phone: Phone, port: int) -> None:
    with socket.socket() as door:
        door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            door.bind((HOST, port))
        except OSError as error:
            raise ValueError(
                f"Port {port} is in use. Close the other program, or add"
                f" --port {port + 1}."
            ) from error
        door.listen()  # so the browser can't arrive too early
        address = f"http://{HOST}:{port}"
        print(f"The page is at {address}. Press Ctrl-C here to stop.")
        webbrowser.open(address)
        # An open page would keep the server waiting, so its updates have to end.
        app = make_app(board, phone, lambda: server.should_exit)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2)
        )
        try:
            server.run(sockets=[door])
        except KeyboardInterrupt:
            pass
        finally:
            phone.hang_up()
            phone.wait(5)
