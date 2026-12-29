"""Typed commands, for trying each booking tool by hand."""

import argparse
import os
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import anthropic
from deepgram import DeepgramClient

from . import web
from .audio import microphone, play
from .booking import BookingDesk, BookingRefused, BookingUncertain
from .business import Business, load_business
from .calendar_api import CalendarError
from .call import Call
from .chat import MODEL, ChatEnded, Receptionist
from .evals import EVALS, Meter, run_all
from .google_calendar import login, open_calendar
from .speech import DeepgramEars, DeepgramVoice, SpeechError
from .store import Proposal, Store

NO_CLAUDE = (
    "Claude needs a key or a sign-in. Set ANTHROPIC_API_KEY, or run: ant auth login"
)
CLAUDE_REFUSED = (
    "Claude refused your API key or sign-in. If you use a key, check that it"
    " starts with sk-ant- and has not been deleted."
)
NO_DEEPGRAM = "Set DEEPGRAM_API_KEY first. The README shows how."


def home() -> Path:
    """Where secrets and local data live: outside the project folder."""
    return Path(
        os.environ.get("RECEPTIONIST_HOME", Path.home() / ".voice-receptionist")
    )


def open_desk(business: Business) -> BookingDesk:
    calendar = open_calendar(home(), business.timezone)
    return BookingDesk(business, calendar, Store(home() / "bookings.db"))


def race(business: Business, service: str) -> int:
    """Two callers say yes to the same time at the same moment."""
    desk = open_desk(business)
    today = datetime.now(business.timezone).date()
    for ahead in range(1, 60):
        times = desk.find_times(service, today + timedelta(days=ahead))
        if times:
            break
    else:
        print("No free time in the next 60 days.")
        return 1

    proposals = [desk.propose(service, times[0], name) for name in ("Ada", "Grace")]
    for p in proposals:
        desk.confirm(p.id)
        print("Said yes to:", desk.describe(p))

    def attempt(p: Proposal) -> str:
        # Each caller gets their own connections, as two programs would.
        try:
            open_desk(business).book(p.id)
            return f"{p.customer}: booked"
        except (BookingRefused, BookingUncertain) as answer:
            return f"{p.customer}: {answer}"

    with ThreadPoolExecutor(2) as pool:
        for line in pool.map(attempt, proposals):
            print(line)
    return 0


def new_claude() -> anthropic.Anthropic:
    client = anthropic.Anthropic()
    if not (client.api_key or client.auth_token or client.credentials):
        raise ChatEnded(NO_CLAUDE)
    return client


def new_receptionist(
    business: Business, model: str, announce: Callable[[str], None]
) -> Receptionist:
    now = datetime.now(UTC)
    return Receptionist(open_desk(business), new_claude(), model, now, announce)


def run_evals(model: str, times: int) -> int:
    """Try the tricky conversations on the real model."""
    meter = Meter(new_claude())
    print(f"{len(EVALS)} conversations, {times} times each. This can take minutes.")
    try:
        with claude_errors():
            passed = run_all(meter, model, times)
    except (anthropic.APIConnectionError, anthropic.InternalServerError) as error:
        raise ChatEnded("Could not reach Claude, so the evals stopped.") from error
    finally:
        if model == MODEL:
            print(f"Claude credit used: about ${meter.dollars():.2f}")
    return 0 if passed else 1


def chat(business: Business, model: str) -> int:
    """Talk to the receptionist by typing."""
    receptionist = new_receptionist(business, model, print)
    print(f"{business.name}: Hello, how can I help? (Ctrl-D to hang up)")
    try:
        while True:
            if said := input("You: ").strip():
                print(f"{business.name}: {answer(receptionist, said)}")
    except (EOFError, KeyboardInterrupt):
        print("\nGoodbye.")
        return 0


def new_speech(
    business: Business, microphone=microphone, play=play
) -> tuple[DeepgramEars, DeepgramVoice]:
    if not os.environ.get("DEEPGRAM_API_KEY"):
        raise ChatEnded(NO_DEEPGRAM)
    deepgram = DeepgramClient(timeout=20)
    ears = DeepgramEars(deepgram, microphone, [business.name, *business.services])
    return ears, DeepgramVoice(deepgram, play)


def talk(business: Business, model: str) -> int:
    """Talk to the receptionist out loud."""
    ears, voice = new_speech(business)
    call = Call(business.name, ears, voice)
    receptionist = new_receptionist(business, model, call.say)
    print("(Speak after the greeting. Press Ctrl-C to hang up.)")
    try:
        call.run(lambda said: answer(receptionist, said))
    except KeyboardInterrupt:
        print("\nGoodbye.")
    return 0


def ui(business: Business, model: str, port: int) -> int:
    """Show calls on a web page that only this computer can open."""
    # Look for every key and sign-in now, not halfway through a call.
    new_speech(business)
    new_claude()
    board = web.Board(business.name)
    diary = web.Diary(board, business, open_calendar(home(), business.timezone))

    def speech(stop):
        return new_speech(
            business, web.until(stop, microphone), web.play_until(stop, play)
        )

    def receptionist(announce):
        return new_receptionist(business, model, announce)

    phone = web.Phone(board, diary, business, speech, receptionist, answer)
    web.serve(board, phone, port)
    return 0


@contextmanager
def claude_errors():
    """Explain the errors that trying again won't fix."""
    try:
        yield
    except anthropic.AuthenticationError as error:
        raise ChatEnded(CLAUDE_REFUSED) from error
    except anthropic.InternalServerError:
        raise
    except anthropic.APIStatusError as error:
        raise ChatEnded(f"Claude refused the request: {error.message}") from error


def answer(receptionist: Receptionist, said: str) -> str:
    try:
        with claude_errors():
            return receptionist.reply(said)
    except (anthropic.APIConnectionError, anthropic.InternalServerError):
        return "Sorry, I lost my connection for a moment. Please say that again."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="receptionist")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="sign in to Google and find the test calendar")
    times = commands.add_parser("times", help="list free times")
    times.add_argument("service")
    times.add_argument("day", help="YYYY-MM-DD")
    propose = commands.add_parser("propose", help="write down a booking to read back")
    propose.add_argument("service")
    propose.add_argument("day", help="YYYY-MM-DD")
    propose.add_argument("time", help="HH:MM")
    propose.add_argument("name")
    confirm = commands.add_parser("confirm", help="record that the caller said yes")
    confirm.add_argument("proposal")
    book = commands.add_parser("book", help="book a confirmed proposal")
    book.add_argument("proposal")
    talk = commands.add_parser("chat", help="book by typing to the receptionist")
    talk.add_argument("--model", default=MODEL, help=f"default: {MODEL}")
    speak = commands.add_parser("talk", help="book by speaking to the receptionist")
    speak.add_argument("--model", default=MODEL, help=f"default: {MODEL}")
    page = commands.add_parser("ui", help="take spoken calls on a web page")
    page.add_argument("--model", default=MODEL, help=f"default: {MODEL}")
    page.add_argument("--port", type=int, default=8765, help="default: 8765")
    check = commands.add_parser("evals", help="test the real model (uses credit)")
    check.add_argument("--times", type=int, default=3, help="default: 3")
    check.add_argument("--model", default=MODEL, help=f"default: {MODEL}")
    demo = commands.add_parser("race", help="two callers book one time at once")
    demo.add_argument("service", nargs="?", default="haircut")
    return parser


def run(args: argparse.Namespace) -> int:
    business = load_business()
    if args.command == "login":
        name = f"{business.name} (test)"
        login(home(), name)
        print(f"Signed in. Bookings will go into {name!r}.")
        return 0
    if args.command == "chat":
        return chat(business, args.model)
    if args.command == "talk":
        return talk(business, args.model)
    if args.command == "ui":
        return ui(business, args.model, args.port)
    if args.command == "evals":
        return run_evals(args.model, args.times)
    if args.command == "race":
        return race(business, args.service)

    desk = open_desk(business)
    if args.command == "times":
        times = desk.find_times(args.service, date.fromisoformat(args.day))
        if not times:
            print("No free times that day.")
        for start in times:
            print(f"{start.astimezone(business.timezone):%H:%M}")
    elif args.command == "propose":
        start = business.at(args.day, args.time)
        p = desk.propose(args.service, start, args.name)
        print(f"Read back: {desk.describe(p)}. Shall I book it?")
        print(f"If yes: receptionist confirm {p.id}")
    elif args.command == "confirm":
        p = desk.confirm(args.proposal)
        print(f"Confirmed: {desk.describe(p)}.")
        print(f"Now: receptionist book {p.id}")
    elif args.command == "book":
        result = desk.book(args.proposal)
        print(f"Booked: {desk.describe(result.proposal)}.")
        for clash in result.clashes:
            print(f"Warning: this overlaps {clash.title!r} in the calendar.")
    return 0


def main() -> int:
    try:
        return run(build_parser().parse_args())
    except (
        BookingRefused,
        BookingUncertain,
        CalendarError,
        ChatEnded,
        SpeechError,
        ValueError,
    ) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
