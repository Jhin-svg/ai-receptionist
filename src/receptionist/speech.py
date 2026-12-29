"""Ears and a voice, from Deepgram.

The rest of the app needs only listen() and say(), so another speech service,
or a model that runs on the Mac, can take the place of either class.
"""

import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, contextmanager

from .audio import CHUNK_SECONDS, MICROPHONE_RATE, SPEAKER_RATE

EARS_MODEL = "flux-general-en"
VOICE_MODEL = "aura-2-thalia-en"

# Give up if nobody has begun to speak. An open microphone costs money.
QUIET_SECONDS = 45
# A real microphone always picks up some noise. When macOS has not given
# permission, it sends perfect silence instead of an error.
BLOCKED_SECONDS = 3
BLOCKED = (
    "The microphone is sending only silence. Open System Settings > Privacy &"
    " Security > Microphone, allow Terminal, then restart Terminal."
)


class SpeechError(Exception):
    """We could not hear or speak, so the call cannot safely go on."""


@contextmanager
def _speech_errors(doing: str):
    """Turn whatever went wrong in a sound or network library into one error."""
    try:
        yield
    except SpeechError:
        raise
    except Exception as error:
        # Two libraries are at work here, and each keeps the status elsewhere.
        answer = getattr(error, "response", error)
        if getattr(answer, "status_code", None) == 401:
            raise SpeechError("Deepgram refused the API key.") from error
        raise SpeechError(f"Something went wrong while {doing}: {error}") from error


class DeepgramEars:
    """Turns what the caller says into text, one turn at a time."""

    def __init__(
        self,
        client,
        microphone: Callable[[], AbstractContextManager[Iterable[bytes]]],
        keyterms: list[str],
    ):
        self._client = client
        self._microphone = microphone
        self._keyterms = keyterms  # words to listen out for

    def listen(self) -> str:
        """Wait for the caller to finish speaking. Empty if they never began.

        The microphone is open only in here. The app never listens while it
        speaks, so it cannot hear itself, and a yes cannot come too early.
        """
        # The microphone opens first, so nothing is lost while we connect.
        with _speech_errors("listening"), self._microphone() as chunks:
            with self._client.listen.v2.connect(
                model=EARS_MODEL,
                encoding="linear16",
                sample_rate=MICROPHONE_RATE,
                keyterm=self._keyterms,
                mip_opt_out="true",  # don't train on this
            ) as socket:
                sender = _Sender(socket, chunks)
                sender.start()
                try:
                    return self._wait_for_turn(socket, sender)
                finally:
                    sender.finished.set()
                    sender.join(timeout=1)

    @staticmethod
    def _wait_for_turn(socket, sender: "_Sender") -> str:
        for message in socket:
            kind = getattr(message, "type", None)
            if kind == "Error":
                raise SpeechError(f"Deepgram stopped: {message.description}")
            if kind != "TurnInfo":
                continue
            if message.transcript.strip():
                sender.heard_words.set()
                if message.event == "EndOfTurn":
                    return message.transcript.strip()
        # The connection has closed. Find out why.
        if sender.problem:
            raise sender.problem
        if sender.gave_up:
            return ""
        raise SpeechError("Deepgram closed the connection.")


class _Sender(threading.Thread):
    """Sends the microphone's sound while the main thread waits for words."""

    def __init__(self, socket, chunks: Iterable[bytes]):
        super().__init__(daemon=True)
        self._socket = socket
        self._chunks = chunks
        self.finished = threading.Event()
        self.heard_words = threading.Event()
        self.gave_up = False
        self.problem: Exception | None = None

    def run(self) -> None:
        try:
            self._send()
            if not self.finished.is_set():
                self._socket.send_close_stream()
        except Exception as error:
            if not self.finished.is_set():
                self.problem = error

    def _send(self) -> None:
        any_sound = False
        for count, chunk in enumerate(self._chunks, start=1):
            if self.finished.is_set():
                return
            seconds = count * CHUNK_SECONDS
            any_sound = any_sound or any(chunk)
            if not any_sound and seconds >= BLOCKED_SECONDS:
                self.problem = SpeechError(BLOCKED)
                return
            if not self.heard_words.is_set() and seconds >= QUIET_SECONDS:
                self.gave_up = True
                return
            self._socket.send_media(chunk)


class DeepgramVoice:
    """Speaks text aloud."""

    def __init__(self, client, play: Callable[[Iterable[bytes]], None]):
        self._client = client
        self._play = play

    def say(self, text: str) -> float:
        """Speak, and return the moment the first sound was ready."""
        started: list[float] = []

        def timed(sound: Iterable[bytes]) -> Iterable[bytes]:
            for piece in sound:
                if not started:
                    started.append(time.monotonic())
                yield piece

        with _speech_errors("speaking"):
            sound = self._client.speak.v1.audio.generate(
                text=text,
                model=VOICE_MODEL,
                encoding="linear16",
                container="none",
                sample_rate=SPEAKER_RATE,
                mip_opt_out=True,
            )
            self._play(timed(sound))
            if not started:
                raise SpeechError("Deepgram sent no sound.")
        return started[0]
