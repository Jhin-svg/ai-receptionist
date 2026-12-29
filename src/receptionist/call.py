"""A spoken call: listen, reply, listen again."""

import time
from collections.abc import Callable


class Call:
    """Takes turns with the caller, and prints everything that is said.

    If speaking fails, the error ends the call. It must: the caller may not have
    heard the read-back, so nothing they say next can count as a yes to it.
    """

    def __init__(self, name: str, ears, voice, show: Callable[[str], None] = print):
        self._name = name
        self._ears = ears
        self._voice = voice
        self._show = show
        self._heard_at: float | None = None

    def run(self, reply: Callable[[str], str]) -> None:
        self.say(f"{self._name}, hello. How can I help?")
        while said := self._ears.listen():
            self._heard_at = time.monotonic()
            self._show(f"You: {said}")
            self.say(reply(said))
        self.say("I can't hear anyone, so I'll hang up now. Goodbye.")

    def say(self, words: str) -> None:
        if not words.strip():
            return
        # Printed first, so it is on record even if the sound fails.
        self._show(f"{self._name}: {words}")
        started = self._voice.say(words)
        if self._heard_at is not None:
            self._show(f"  (replied after {started - self._heard_at:.1f} s)")
            self._heard_at = None
