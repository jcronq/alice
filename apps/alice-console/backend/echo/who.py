"""Whose voice it is, and what that allows.

On a call the phone says who it is. Here only the voice does, so it decides more. The
judging is the console's own, the same as for a voice message (speaker.py): nothing here
has a threshold.

* A voice that is surely one of the people in the settings: a normal turn of Alice's.
* "Yes" and other short words: too little to tell. They count as the same person's if that
  person has just been recognised and nobody else has spoken since (``speaker._inherited``).
  Only the short ones: whoever says enough to be told apart isn't taken for somebody else.
* Everybody else, "probably" somebody included: a chat and nothing more (guest.py).
"""
from __future__ import annotations

import uuid
from typing import Any, Callable, Iterable

from .. import speaker

MULTIPLE = "multiple"


class RoomVoices:
    """In place of :class:`..calls.voices.Voices`, which goes by whose phone it is."""

    def __init__(self, people: Iterable[str]) -> None:
        self._people = frozenset(people)
        self._sure = ""                        # the last clip of somebody who was recognised

    def who(self, tokens: list[dict[str, Any]], text: str, turn: int = 0) -> dict[str, str]:
        """``speaker``: as in any voice message. ``may``: on whose behalf it counts, or ""."""
        marked, unsure, all_known = [], False, False
        before = self._sure
        for t in tokens:
            res = speaker.consume_token(t.get("token"))
            if res is None:
                marked.append({"token": None})
                unsure = True
                continue
            clip = f"room-{uuid.uuid4().hex}"
            short = res["speaker"] == "short"
            marked.append({"token": speaker.issue_token({**res, "clip_id": clip}),
                           **({"inherit": before} if short and before else {})})
            if res["speaker"] in speaker.enrolled():
                self._sure = before = clip
            unsure |= not short and res["speaker"] not in speaker.enrolled()
            all_known = res["speaker"] == MULTIPLE and len(tokens) == 1 and self._all_ours(res)
        verdict = str(speaker.chat_voice_multi(True, marked, text)[0] or "unknown") if marked else "unknown"
        name = verdict.removeprefix("probably:")
        if verdict == MULTIPLE:
            may = MULTIPLE if all_known else ""
        elif name not in self._people or (name != verdict and unsure):
            may = ""
        else:
            may = name
        return {"speaker": verdict, "may": may}

    def _all_ours(self, res: dict[str, Any]) -> bool:
        """Several people in one sentence, and every line of it from one of ours."""
        lines = res.get("turns") or []
        return bool(lines) and all(t.get("speaker") in self._people for t in lines)

    # What a call asks besides, and a room has no use for.

    def owner(self) -> str:
        return ""

    def alarm(self) -> str:
        return ""

    def guess(self, *, brief: bool) -> dict[str, str]:
        return {}

    def likely(self, verdict: "str | None", text: str) -> dict[str, str]:
        return {}

    def learn(self, turn: int, *, stop: bool = False) -> dict[str, Any]:
        return {"ok": False, "error": "not_now"}

    def mind(self, say: Callable[[str], Any]) -> None:
        pass

    def answered(self) -> None:
        pass

    def forget(self) -> None:
        self._sure = ""
