"""The conversation loop: Claude talks, and this code decides what happens.

Claude cannot run anything. It can only ask for a tool by name. Each request
comes here, we run it or refuse it, and Claude is told the result.
"""

from collections.abc import Callable
from datetime import date, datetime

from .booking import BookingDesk, BookingRefused, BookingUncertain
from .business import DAYS, Business
from .calendar_api import CalendarError
from .store import Proposal

MODEL = "claude-sonnet-5-6"
# A caller's message normally needs two or three rounds of tools. The cap stops
# a confused model from looping, and spending, for ever.
MAX_ROUNDS = 10


class ChatEnded(Exception):
    """The conversation cannot go on."""


def instructions(business: Business, now: datetime) -> str:
    today = now.astimezone(business.timezone)
    services = ", ".join(
        f"{name} ({int(length.total_seconds() // 60)} minutes)"
        for name, length in business.services.items()
    )
    days = ", ".join(DAYS[day] for day in sorted(business.open_days))
    closed = ", ".join(
        f"{day.day} {day:%B %Y}"
        for day in sorted(business.closed_dates)
        if day >= today.date()
    )
    return f"""\
You are the receptionist at {business.name}, a hair salon. You help callers book
an appointment. Your words will be read aloud, so keep replies to one or two
short, friendly sentences, with no lists or symbols.

Today is {today:%A} {today.day} {today:%B %Y}.
Services: {services}.
Open {days}, {business.opens:%H:%M} to {business.closes:%H:%M}.
Closed for holidays: {closed or "none planned"}.

To book, you need a service, a day, a time and the caller's name. Ask for what is
missing. The caller may be speaking, so words can reach you misheard. If a name
is unclear, ask them to spell it. Look up free times before you offer any, and
offer at most three.

When you have all four, use propose_booking. The app then reads the saved
details to the caller and asks for a yes, straight after your reply, so don't
repeat the details yourself. If the caller's next message clearly agrees, use
book. If they change anything, make a new proposal. If their answer is unclear,
ask.

Only say that something is booked after book reports success. You can't change
or cancel existing bookings, or see who else has booked."""


def tool_list(business: Business) -> list[dict]:
    service = {"type": "string", "enum": list(business.services)}
    day = {"type": "string", "description": "YYYY-MM-DD"}

    def tool(name: str, description: str, **properties: dict) -> dict:
        return {
            "name": name,
            "description": description,
            "strict": True,  # the arguments must match this schema
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            },
        }

    return [
        tool(
            "find_times",
            "List the free start times for a service on one day.",
            service=service,
            day=day,
        ),
        tool(
            "propose_booking",
            "Save the details to be read back to the caller. This books nothing,"
            " and it replaces any earlier proposal.",
            service=service,
            day=day,
            time={"type": "string", "description": "24-hour HH:MM"},
            customer={"type": "string", "description": "The caller's name"},
        ),
        tool(
            "book",
            "Book the proposal that was read back, once the caller has agreed.",
            proposal_id={"type": "string"},
        ),
    ]


class Receptionist:
    """One conversation with one caller."""

    def __init__(
        self,
        desk: BookingDesk,
        client,
        model: str,
        now: datetime,
        announce: Callable[[str], None],
    ):
        self._desk = desk
        # Tells the caller about a booking at once, in our own words. It must
        # reach them even if Claude is cut off before it can reply.
        self._announce = announce
        self._client = client
        self._model = model
        self._instructions = instructions(desk.business, now)
        self._tools = tool_list(desk.business)
        # The whole conversation. The model remembers nothing between requests,
        # so we send all of it every time.
        self._messages: list[dict] = []

        # The yes rule. A proposal made in this turn waits in _proposed. Once
        # its details have been read out it moves to _read_out. When the caller
        # next speaks it moves to _answered, the only one that can be booked.
        self._proposed: Proposal | None = None
        self._read_out: Proposal | None = None
        self._answered: Proposal | None = None

    def reply(self, said: str) -> str:
        """Take what the caller said and return what to say back."""
        if self._read_out is not None:
            self._answered, self._read_out = self._read_out, None
        self._messages.append({"role": "user", "content": said})

        words = self._run_model()

        if self._proposed is None:
            return words
        self._read_out, self._proposed = self._proposed, None
        return f"{words} {self._read_back(self._read_out)}".strip()

    @property
    def pending(self) -> Proposal | None:
        """The booking under discussion, if there is one. For showing only."""
        p = self._proposed or self._read_out or self._answered
        return self._desk.look_up(p.id) if p else None

    def _run_model(self) -> str:
        """Ask Claude, run the tools it asks for, and repeat until it speaks."""
        for _ in range(MAX_ROUNDS):
            answer = self._client.messages.create(
                model=self._model,
                max_tokens=4000,
                system=self._instructions,
                tools=self._tools,
                messages=self._messages,
                output_config={"effort": "low"},  # quick answers suit a call
                cache_control={"type": "ephemeral"},  # cheaper repeated history
            )
            if answer.stop_reason == "schema_enforcement_failed":
                continue  # a malformed tool request: drop it and ask again
            if answer.stop_reason not in ("end_turn", "tool_use"):
                raise ChatEnded(
                    f"Claude stopped early ({answer.stop_reason}). Please start again."
                )
            self._messages.append({"role": "assistant", "content": answer.content})
            if answer.stop_reason == "end_turn":
                return " ".join(b.text for b in answer.content if b.type == "text")
            results = [
                self._run_tool(block)
                for block in answer.content
                if block.type == "tool_use"
            ]
            self._messages.append({"role": "user", "content": results})
        raise ChatEnded("Claude kept asking for tools. Please start again.")

    def _run_tool(self, request) -> dict:
        tools = {
            "find_times": self._find_times,
            "propose_booking": self._propose_booking,
            "book": self._book,
        }
        failed = False
        try:
            text = tools[request.name](**request.input)
        except (BookingRefused, BookingUncertain, CalendarError, ValueError) as error:
            # Claude sees the reason, so it can explain it or try another way.
            text, failed = str(error), True
        return {
            "type": "tool_result",
            "tool_use_id": request.id,
            "content": text,
            "is_error": failed,
        }

    def _find_times(self, service: str, day: str) -> str:
        wanted = date.fromisoformat(day)
        times = self._desk.find_times(service, wanted)
        zone = self._desk.business.timezone
        listed = ", ".join(f"{t.astimezone(zone):%H:%M}" for t in times)
        return f"{wanted:%A} {day}: {listed or self._why_no_times(wanted)}"

    def _why_no_times(self, day: date) -> str:
        hours = self._desk.business.hours_on(day)
        if hours is None:
            return "closed all day"
        if self._desk.now() >= hours[1]:
            return "already closed, so it is too late to book for this day"
        return "nothing free"

    def _propose_booking(self, service: str, day: str, time: str, customer: str) -> str:
        # Whatever was agreed before no longer counts, even if this one fails.
        self._answered = self._proposed = None
        start = self._desk.business.at(day, time)
        self._proposed = self._desk.propose(service, start, customer)
        return (
            f"Saved as proposal {self._proposed.id}. After your reply the app will"
            f" say: {self._read_back(self._proposed)}"
        )

    def _book(self, proposal_id: str) -> str:
        p = self._answered
        if p is None or p.id != proposal_id:
            raise BookingRefused(
                "Refused: the caller has not answered a read-back of this proposal."
            )
        self._desk.confirm(p.id)
        try:
            result = self._desk.book(p.id)
        except BookingRefused:
            self._answered = None  # that time is gone, so the yes is spent
            raise
        self._answered = None
        booked = f"Booked: {self._desk.describe(p)}."
        self._announce(booked)
        if result.clashes:
            self._announce("Staff: please check this, another event overlaps it.")
        return f"{booked} The app has told the caller this."

    def _read_back(self, p: Proposal) -> str:
        return f"That's a {self._desk.describe(p)}. Shall I book it?"
