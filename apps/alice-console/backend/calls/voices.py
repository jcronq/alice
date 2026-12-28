"""Who is talking on a call: from the recogniser's verdicts to what Alice and the chat are told.

The recognition is the console's own (voice.transcribe_file with mode "call",
speaker.py, diarize.py), with bars for phone sound (speaker.PHONE). This only
follows one call: which verdicts belong to a message, and who is new.

A name is a label. What Alice may say and do on a call doesn't depend on it.
"""
from __future__ import annotations

from typing import Any

from .. import speaker


class Voices:
    def __init__(self, *caller: str) -> None:
        self._met = {c.lower() for c in caller}        # the greeting was for them
        self._new: dict[str, None] = {}                # surely here, and not greeted yet
        self._last: dict[str, str] = {}

    def who(self, tokens: list[dict[str, Any]], text: str) -> dict[str, str]:
        """What to say about the voice(s) in a message made of the sentences
        with these voice tokens. Empty: nobody can tell, so it is somebody on
        the caller's phone."""
        if not tokens:
            return {}
        verdict, _clip = speaker.chat_voice_multi(True, tokens, text)
        if verdict in (None, "short"):
            return {}
        self._last = {"speaker": verdict}
        self._new.update(self._unmet(verdict, text))
        return self._label(verdict, self._new)

    def likely(self, verdict: str | None, text: str) -> dict[str, str]:
        """What ``who`` is going to say, from the recogniser's verdict."""
        return {} if verdict in (None, "", "short") else self._label(verdict, {**self._new, **self._unmet(verdict, text)})

    def guess(self, *, brief: bool) -> dict[str, str]:
        """…and before there is one: the same voice as last time. Of a ``brief`` word
        nobody can tell."""
        return {} if brief else self._last

    @staticmethod
    def _label(verdict: str, new: dict[str, None]) -> dict[str, str]:
        return {"speaker": verdict, **({"speaker_new": ",".join(new)} if new else {})}

    def _unmet(self, verdict: str, text: str) -> dict[str, None]:
        return dict.fromkeys(n for n in self._sure(verdict, text) if n not in self._met)

    def answered(self) -> None:
        """They hear her answer. Until then a greeting may have been cut off."""
        self._met.update(self._new)
        self._new.clear()

    @staticmethod
    def _sure(verdict: str, text: str) -> list[str]:
        people = speaker.enrolled()
        if verdict != "multiple":
            return [verdict] if verdict in people else []
        # The recogniser wrote the lines; "Name?:" is a guess.
        heads = {line.partition(":")[0] for line in text.splitlines()}
        return [slug for slug, p in people.items() if (p.get("display") or slug.capitalize()) in heads]
