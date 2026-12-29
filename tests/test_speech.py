"""Listening and speaking, against a small Deepgram stand-in on this computer.

The real Deepgram library and real connections are used. The microphone is a list
of chunks, and the speaker is a list that collects what would have been played.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import repeat
from urllib.parse import parse_qs, urlsplit

import pytest
from deepgram import DeepgramClient
from deepgram.environment import DeepgramClientEnvironment
from websockets.sync.server import serve

from receptionist import speech
from receptionist.audio import whole_samples
from receptionist.speech import DeepgramEars, DeepgramVoice, SpeechError

NOISE = b"\x01\x00" * 1280
SILENCE = b"\x00\x00" * 1280


def turn(event, transcript):
    return {
        "type": "TurnInfo",
        "request_id": "r",
        "sequence_id": 1,
        "event": event,
        "turn_index": 0,
        "audio_window_start": 0.0,
        "audio_window_end": 1.0,
        "transcript": transcript,
        "words": [],
        "end_of_turn_confidence": 0.9,
    }


def client_for(url="http://127.0.0.1:9"):
    environment = DeepgramClientEnvironment(
        base=url,
        production=url.replace("http", "ws"),
        agent=url,
        agent_rest=url,
    )
    return DeepgramClient(api_key="test-key", environment=environment, timeout=2)


class FakeFlux:
    """Sends its script once it has heard some sound."""

    def __init__(self):
        self.script = []
        self.received = []
        self.query = {}
        self._server = serve(self._handle, "127.0.0.1", 0)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        port = self._server.socket.getsockname()[1]
        self.client = client_for(f"http://127.0.0.1:{port}")

    def close(self):
        self._server.shutdown()

    def _handle(self, connection):
        self.query = parse_qs(urlsplit(connection.request.path).query)
        for message in connection:
            self.received.append(message)
            if isinstance(message, str):  # CloseStream
                return
            while self.script:
                connection.send(json.dumps(self.script.pop(0)))


@pytest.fixture
def flux():
    fake = FakeFlux()
    yield fake
    fake.close()


def ears(client, sound=NOISE):
    @contextmanager
    def microphone():
        yield repeat(sound)

    return DeepgramEars(client, microphone, ["Fern & Fade", "haircut"])


def test_listen_returns_the_words_once_the_turn_has_ended(flux):
    flux.script = [
        {"type": "Connected", "request_id": "r", "sequence_id": 0},
        turn("StartOfTurn", "A hair"),
        turn("Update", "A haircut on"),
        turn("EndOfTurn", "A haircut on Tuesday. "),
    ]

    assert ears(flux.client).listen() == "A haircut on Tuesday."
    assert flux.received[0] == NOISE
    assert flux.query["model"] == ["flux-general-en"]
    assert flux.query["sample_rate"] == ["16000"]
    assert flux.query["keyterm"] == ["Fern & Fade", "haircut"]
    assert flux.query["mip_opt_out"] == ["true"]


def test_a_turn_without_words_is_ignored(flux):
    flux.script = [turn("EndOfTurn", ""), turn("EndOfTurn", "Yes")]

    assert ears(flux.client).listen() == "Yes"


def test_listen_gives_up_when_nobody_speaks(flux, monkeypatch):
    monkeypatch.setattr(speech, "QUIET_SECONDS", 1)

    assert ears(flux.client).listen() == ""


def test_a_blocked_microphone_is_explained(flux):
    with pytest.raises(SpeechError, match="Privacy"):
        ears(flux.client, SILENCE).listen()


def test_an_error_from_deepgram_ends_the_call(flux):
    flux.script = [
        {"type": "Error", "sequence_id": 1, "code": "X", "description": "too busy"}
    ]

    with pytest.raises(SpeechError, match="too busy"):
        ears(flux.client).listen()


def test_listening_without_a_connection_is_a_speech_error():
    with pytest.raises(SpeechError):
        ears(client_for()).listen()


def test_a_refused_key_is_explained_when_listening():
    def refuse(connection, request):
        return connection.respond(401, "no")

    with serve(lambda c: None, "127.0.0.1", 0, process_request=refuse) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        with pytest.raises(SpeechError, match="refused the API key"):
            ears(client_for(f"http://127.0.0.1:{port}")).listen()
        server.shutdown()


@pytest.fixture
def speak_server():
    seen = {"status": 200, "sound": b"\x01\x02\x03\x04"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["query"] = parse_qs(urlsplit(self.path).query)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen["text"] = json.loads(body)["text"]
            self.send_response(seen["status"])
            self.send_header("Content-Length", str(len(seen["sound"])))
            self.end_headers()
            self.wfile.write(seen["sound"])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen["client"] = client_for(f"http://127.0.0.1:{server.server_port}")
    yield seen
    server.shutdown()
    server.server_close()


def test_say_plays_the_sound_deepgram_sends(speak_server):
    played = []
    voice = DeepgramVoice(speak_server["client"], played.extend)

    voice.say("Hello there")

    assert b"".join(played) == b"\x01\x02\x03\x04"
    assert speak_server["text"] == "Hello there"
    query = speak_server["query"]
    assert query["encoding"] == ["linear16"]
    assert query["container"] == ["none"]
    assert float(query["sample_rate"][0]) == 24000
    assert query["mip_opt_out"] == ["true"]


@pytest.mark.parametrize(
    "status, sound, reason",
    [(401, b"{}", "refused the API key"), (200, b"", "no sound")],
)
def test_say_fails_loudly_when_nothing_was_spoken(speak_server, status, sound, reason):
    speak_server.update(status=status, sound=sound)

    with pytest.raises(SpeechError, match=reason):
        DeepgramVoice(speak_server["client"], lambda s: list(s)).say("Hello")


def test_samples_are_never_split_between_pieces():
    pieces = list(whole_samples([b"\x01", b"\x02\x03", b"\x04\x05\x06"]))

    assert pieces == [b"\x01\x02", b"\x03\x04\x05\x06"]
