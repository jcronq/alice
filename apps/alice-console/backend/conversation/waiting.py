"""Left on: after some minutes without a word to her, she waits for her name.

``"waiting": {"for": ["<console person>"], "after_min": 3}`` in voice.json; nobody by default.
While she waits, a sentence is only looked through for her name, in this process's memory. It isn't
passed on, written down or logged, no clip is kept and no voice compared. Only a sentence that
begins with her name is compared with the voices she knows. Theirs, it is her next message; surely
somebody else's, it is nothing; if nobody can tell, she says "Yes?" and takes what comes next, but
the conversation is careful from then on, until they say that they are alone.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from .. import voice
from ..calls.called import asks_whether_she_listens, meant, only_called
from ..calls.private import surely_not
from ..calls.session import Call

log = logging.getLogger("alice-console.conversation")

AFTER_MIN = 3.0
CALLED_S = 10.0              # after "Yes?": so long for what they want
YES = "Yes?"
HONEST = "I'm only listening for my name. I don't keep anything else you say."
#: Of what the turn machine wants, this goes on while she waits: it only opens and closes the ears.
_EARS = frozenset({"stream_start", "stream_final", "stream_cancel", "unduck"})


def after_s(person: str) -> tuple[float, tuple[str, ...]]:
    """So long without talk to her, and whose voices call her back; 0: it is off."""
    try:
        want = json.loads(voice.SETTINGS_FILE.read_text())["waiting"]
        people = tuple(str(p) for p in want["for"]) if isinstance(want["for"], list) else ()
        minutes = float(want.get("after_min", AFTER_MIN))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0.0, ()
    return (60 * max(0.5, minutes), people) if person and person in people else (0.0, ())


class Waits(Call):
    """The part of a conversation that can wait. ``person``: as they sign in."""

    person: str

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._after_s, self._for = after_s(self.person)
        if self._after_s and not self._voices.owner():
            log.warning("calls: no waiting for %s: their voice isn't enrolled, so nobody could tell who calls", self.person)
            self._after_s = 0.0
        self.waiting = False
        self._called_at = 0.0                  # she has said "Yes?"
        self._voice = "short"                  # whose it was that said her name
        self._to_her = time.monotonic()        # when she was last talked with
        self._unsure: dict[str, tuple[Any, dict[str, Any]]] = {}     # heard while she waits: for her?

    def _wait_if_quiet(self) -> None:
        now = time.monotonic()
        if self._busy or self._owed or self._writing:
            self._to_her = now
        elif (self._after_s and not self.waiting and now - self._to_her > self._after_s
              and not self._turns.hearing and not self._finals):
            self.waiting, self._called_at = True, 0.0
            self._unsure.clear()
            self.forget_ahead()
            log.info("calls: waiting for her name")

    def wake(self) -> None:
        if self.waiting:
            log.info("calls: in the conversation again")
        self.waiting, self._to_her = False, time.monotonic()

    def _first_sound(self, sp: Any) -> None:
        super()._first_sound(sp)
        if sp.kind == "answer":
            self._to_her = time.monotonic()

    def _idle(self) -> None:
        """She may be left on."""
        self._active_at = time.monotonic()

    @property
    def _called(self) -> bool:
        return time.monotonic() - self._called_at < CALLED_S

    async def _recognise(self, path: Path, sentence: str, heard: int) -> dict[str, Any]:
        if not self.waiting:
            return await super()._recognise(path, sentence, heard)
        sound = path.read_bytes()              # in memory, like the file (session._SHM)
        res = await voice.transcribe_file(path, ".wav", len(sound), '{"mode": "call"}', None)
        if meant(str(res.get("text") or "")) or self._called:
            path.write_bytes(sound)
            res = await super()._recognise(path, sentence, heard)
            self._voice = str((res.get("speaker") or {}).get("speaker") or "short")
        return res

    def _keep_sound(self, sentence: str, sound: Any, res: dict[str, Any]) -> None:
        """While she waits, nothing is kept before it is known to be for her: in memory until then,
        and gone if it isn't."""
        if self.waiting:
            if not self.ended:
                self._unsure[sentence] = sound, res
        else:
            super()._keep_sound(sentence, sound, res)

    async def _do(self, effects: list[dict[str, Any]]) -> None:
        if not self.waiting:
            self._unsure.clear()
            return await super()._do(effects)
        for e in effects:
            if e["do"] in _EARS:
                await super()._do([e])
            elif e["do"] == "check" and not self.ended:      # "Alice, can you hear me?" is no message
                if meant(text := self._heard_text[1]):
                    self._wakes(text if asks_whether_she_listens(text) else "Alice")
                self._heard_text = ("", "")
                self._unsure.clear()
            elif e["do"] == "send" and not self.ended:
                heard, self._unsure = self._unsure, {}
                if self._wakes(e["text"]):
                    self.wake()
                    for sentence in e.get("ids") or ():
                        if sentence in heard:
                            super()._keep_sound(sentence, *heard[sentence])
                    await super()._do([e])
                else:                          # nothing was said, as far as anybody is concerned
                    self._heard_text = ("", "")
                    await self._turns.ask("unsaid", turn=e["turn"])

    def _wakes(self, text: str) -> bool:
        text = text.partition(": ")[2] if self._voice == "multiple" else text
        whose, called, self._voice = self._voice, self._called, "short"
        if asks_whether_she_listens(text):     # whoever wants to know
            self.say(HONEST)
            return False
        # Voice ID takes people it knows for strangers now and then, so that alone is no no.
        unclear = whose in ("short", "unknown")
        if not (meant(text) or called) or not (unclear or any(not surely_not(whose, p) for p in self._for)):
            return False
        if only_called(text) or unclear and not called:
            self._called_at = time.monotonic()      # too little to tell a voice by: what they say next will do
            self.say(YES)
            return False
        if unclear:                            # it may be a visitor who called her
            self.careful("woken by a voice nobody could tell", silent=True)
        return True
