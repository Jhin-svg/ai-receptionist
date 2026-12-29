"""The Mac's microphone and speakers, as plain streams of bytes.

Sound is a list of numbers, one per sample, saying how far the air has moved.
Here each number is 16 bits, and there is one channel (mono).
"""

import queue
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

# Speech needs less detail than music. 16,000 samples a second is what the
# speech-to-text model prefers.
MICROPHONE_RATE = 16_000
SPEAKER_RATE = 24_000
CHUNK_SECONDS = 0.08  # the piece size Deepgram recommends


@contextmanager
def microphone() -> Iterator[Iterator[bytes]]:
    """Open the microphone and give an endless series of small chunks."""
    import sounddevice  # here, so only `talk` needs working sound

    chunks: queue.SimpleQueue[bytes] = queue.SimpleQueue()
    with sounddevice.RawInputStream(
        samplerate=MICROPHONE_RATE,
        channels=1,
        dtype="int16",
        blocksize=int(MICROPHONE_RATE * CHUNK_SECONDS),
        callback=lambda data, *_: chunks.put(bytes(data)),
    ):
        yield iter(chunks.get, None)


def play(sound: Iterable[bytes]) -> None:
    """Play sound as it arrives, and return once it has all been heard."""
    import sounddevice

    with sounddevice.RawOutputStream(
        samplerate=SPEAKER_RATE, channels=1, dtype="int16"
    ) as speaker:
        for piece in whole_samples(sound):
            speaker.write(piece)
        # Leaving this block waits for the last of the sound to play.


def whole_samples(sound: Iterable[bytes]) -> Iterator[bytes]:
    """Regroup bytes so that no two-byte sample is split between pieces."""
    left = b""
    for piece in sound:
        piece = left + piece
        end = len(piece) - len(piece) % 2
        left = piece[end:]
        if end:
            yield piece[:end]
