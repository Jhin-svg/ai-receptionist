"""Google Calendar, reached through Google's MCP server.

MCP (Model Context Protocol) is a standard way for AI apps to use outside
tools. Google requires it for apps where a model drives the calendar. Our code
is the MCP client here: Claude never sees these tools, only the three in chat.py.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from mcp import Client

from .calendar_api import CalendarError, Event, SignInNeeded, WriteUncertain

# This address is for apps that can't show Google's own approval pop-ups. It
# offers only the tools that work without them, so it can't delete events.
SERVER = "https://calendarmcp.googleapis.com/mcp/v1self"

# calendar.events covers every calendar on
# the account. That is why the README asks for a spare Google account.
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
]
TIMEOUT_SECONDS = 20
SIGN_IN_AGAIN = "Google needs you to sign in again. Run: receptionist login"

# Google picks the event's ID, so we write our own ID into its description.
TAG = re.compile(r"Booking ID: ([0-9a-f]{32})")

log = logging.getLogger(__name__)


def _write_private(path: Path, text: str) -> None:
    """Write a file that only this user can read."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(text)
    path.chmod(0o600)


def login(home: Path, calendar_name: str) -> None:
    """Sign in through the browser and find the test calendar by its name."""
    client = home / "credentials.json"
    if not client.exists():
        raise SignInNeeded(
            f"Save your Google OAuth client file as {client}, then try again."
            " The README shows how to get it."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES)
    try:
        creds = flow.run_local_server(port=0)
    except Warning as error:  # how the library reports an unticked permission
        raise SignInNeeded(
            "The app needs both calendar permissions. Run login again and tick both."
        ) from error
    calendar_id = find_calendar(GoogleTools(creds), calendar_name)
    # Saved together, and only now, so they always belong to the same account.
    _write_private(home / "token.json", creds.to_json())
    _write_private(home / "calendar.json", json.dumps({"id": calendar_id}))


def find_calendar(tools: "GoogleTools", name: str) -> str:
    found = [
        item["id"]
        for item in tools.read_all("list_calendars", {}, "calendars")
        if item.get("summary") == name
    ]
    if len(found) == 1:
        return found[0]
    if found:
        raise CalendarError(f"This account has {len(found)} calendars called {name!r}.")
    raise CalendarError(
        f"This account has no calendar called {name!r}. Create it in Google"
        " Calendar with exactly that name, then run login again."
    )


def open_calendar(home: Path, timezone: ZoneInfo) -> "GoogleCalendar":
    """Connect with the saved sign-in."""
    token, saved = home / "token.json", home / "calendar.json"
    if not token.exists() or not saved.exists():
        raise SignInNeeded("You're not signed in yet. Run: receptionist login")
    creds = Credentials.from_authorized_user_file(str(token))
    if not set(SCOPES) <= set(creds.scopes or []):
        raise SignInNeeded(SIGN_IN_AGAIN)  # saved with an older permission
    calendar_id = json.loads(saved.read_text())["id"]
    return GoogleCalendar(GoogleTools(creds), calendar_id, timezone)


class _Bearer(httpx2.Auth):
    """Adds our access token to each request, and notes how it was answered.

    The MCP library reports every HTTP error the same way. The status tells us
    whether Google refused the request or broke while handling it.
    """

    def __init__(self, token: str):
        self._token = token
        self.status: int | None = None

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        self.status = None
        response = yield request
        self.status = response.status_code


class GoogleTools:
    """Calls one tool at a time on Google's MCP server."""

    def __init__(
        self, creds: Credentials, server: str = SERVER, timeout: float = TIMEOUT_SECONDS
    ):
        self._creds = creds
        self._server = server
        self._timeout = timeout

    def read(self, tool: str, arguments: dict) -> dict:
        try:
            return self.write(tool, arguments)
        except WriteUncertain as error:
            # Nothing changes when we read, so "no answer" is a plain failure.
            raise CalendarError("Could not read Google Calendar.") from error

    def read_all(self, tool: str, arguments: dict, key: str) -> list[dict]:
        """Every item under `key`, however many pages it takes."""
        items: list[dict] = []
        page: dict = {}
        while True:
            answer = self.read(tool, {**arguments, "pageSize": 250, **page})
            items += answer.get(key, [])
            if not answer.get("nextPageToken"):
                return items
            page = {"pageToken": answer["nextPageToken"]}

    def write(self, tool: str, arguments: dict) -> dict:
        """Call a tool once. Never retries: that is for the booking code."""
        return asyncio.run(self._call(tool, arguments, _Bearer(self._token())))

    def _token(self) -> str:
        if not self._creds.valid:
            try:
                self._creds.refresh(Request())
            except RefreshError as error:
                raise SignInNeeded(SIGN_IN_AGAIN) from error
            except TransportError as error:
                raise CalendarError("Could not reach Google.") from error
        return self._creds.token

    async def _call(self, tool: str, arguments: dict, auth: _Bearer) -> dict:
        asked, result = False, None
        try:
            async with Client(
                self._server,
                auth=auth,
                read_timeout_seconds=self._timeout,
                validate_tool_results=False,  # we read the few fields we need
            ) as client:
                asked = True
                result = await client.call_tool(tool, arguments)
        except Exception as error:
            # If we already have the answer, trouble hanging up doesn't matter.
            if result is None:
                if auth.status == 401:
                    raise SignInNeeded(SIGN_IN_AGAIN) from error
                if auth.status == 403:
                    raise CalendarError(
                        "Google refused access. Check that both Calendar APIs are"
                        " enabled, as the README describes."
                    ) from error
                if not asked:
                    raise CalendarError("Could not reach Google Calendar.") from error
                raise WriteUncertain(f"No answer to {tool}") from error
        if result.is_error:
            # Google sends its reason as text only, so we can't tell for certain
            # whether it stopped before or after doing the work.
            reason = " ".join(getattr(part, "text", "") for part in result.content)
            log.warning("Google Calendar said: %s", reason)
            raise WriteUncertain(reason)
        return result.structured_content or {}


class GoogleCalendar:
    def __init__(self, tools: GoogleTools, calendar_id: str, timezone: ZoneInfo):
        self._tools = tools
        self._calendar_id = calendar_id
        self._timezone = timezone

    def events_between(self, start: datetime, end: datetime) -> list[Event]:
        # Google doesn't say whether an event that began before startTime is
        # included, so ask for a day more on each side and check for ourselves.
        day = timedelta(days=1)
        items = self._tools.read_all(
            "list_events",
            {
                "calendarId": self._calendar_id,
                "startTime": self._local(start - day),
                "endTime": self._local(end + day),
                "timeZone": str(self._timezone),
            },
            "events",
        )
        events = [
            self._event(item)
            for item in items
            if item.get("status") != "cancelled"
            and item.get("availability") != "AVAILABILITY_FREE"
        ]
        return [e for e in events if e.start < end and start < e.end]

    def create(self, event: Event) -> None:
        self._tools.write(
            "create_event",
            {
                "calendarId": self._calendar_id,
                "summary": event.title,
                "description": f"Booking ID: {event.id}",
                "startTime": self._local(event.start),
                "endTime": self._local(event.end),
                "timeZone": str(self._timezone),
            },
        )

    def _local(self, moment: datetime) -> str:
        """Google's tools want the local time, with the zone given separately."""
        return moment.astimezone(self._timezone).strftime("%Y-%m-%dT%H:%M:%S")

    def _event(self, item: dict) -> Event:
        tag = TAG.search(item.get("description", ""))
        return Event(
            id=tag[1] if tag else item["id"],
            start=self._moment(item["start"]),
            end=self._moment(item["end"]),
            title=item.get("summary", ""),
        )

    def _moment(self, value: dict) -> datetime:
        # An all-day event has a date only, meaning midnight in local time.
        moment = datetime.fromisoformat(value.get("dateTime") or value["date"])
        return moment if moment.tzinfo else moment.replace(tzinfo=self._timezone)
