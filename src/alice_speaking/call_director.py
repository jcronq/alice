"""Alice behind the quick one on a call.

With ``speaking.calls.quick`` a quick model answers on the phone within about a second
(``apps/alice-console/backend/calls/duo.py``). The turn that Alice herself has on the
same words is then not the answer. Nothing she writes in it is heard, except what stands
in ``<say>``. ``<page>`` is what the quick one goes by from now on, ``<hint>`` a word for
its next answers. Nothing at all is fine too, unless something was promised.

A page is read by a model that talks to whoever is on the line. Such a turn already runs
without the notes (voice mode ``call``), but her session remembers other conversations. So
sentences that repeat one of those are taken out here (:func:`without_private`). That
catches copying, not retelling: for that there is only what she is told. In private mode
(:mod:`.call_private`) nothing is taken out: nobody else is listening.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import re
import uuid
from typing import Any, Callable, Iterable, Optional

from .call_answer import CallAnswer

log = logging.getLogger(__name__)

_TAG = re.compile(r"<(say|page|hint)( now)?>(.*?)</\1>", re.S)
_OPEN = re.compile(r"</?(?:say(?: now)?|page|hint)>")
MAX_PAGE = 1500             # characters
RUN = 6                      # this many words in a row, the same as in another conversation
READ_BYTES = 1 << 19         # of each log, from the end


class Direction(CallAnswer):
    op = "direct"
    max_page = MAX_PAGE

    def __init__(self, *, owed: bool, private: Callable[[], set[str]], **about: Any) -> None:
        super().__init__(**about)
        self._owed, self._private = owed, private
        self._passed: set[tuple[str, str]] = set()
        self._says: dict[str, str] = {}        # not known yet what became of them
        self._failed = False
        #: Without what was said in private mode a moment ago (:meth:`.call_private.Private.clean`).
        self.clean: Callable[[str], str] = lambda text: text

    @property
    def answered(self) -> bool:
        """Silence is an answer, a turn that broke off before she said anything isn't."""
        return not self._failed or any(kind == "say" for kind, _ in self._passed)

    def takes_in(self, other: "Direction") -> None:
        """What ``other`` answers has joined this turn."""
        self._owed = self._owed or other._owed
        self.last = other.last

    @property
    def says(self) -> int:
        """How many things she wanted said."""
        return sum(kind == "say" for kind, _ in self._passed)

    # -- what she writes ----------------------------------------------------

    def _say(self, text: str) -> None:
        self._messages[-1] += text
        for kind, now, what in _TAG.findall(self._messages[-1]):
            self._pass_on(kind, " ".join(what.split()) if kind != "page" else what.strip(), now=bool(now))

    def _pass_on(self, kind: str, what: str, *, now: bool = False) -> None:
        if not what or (kind, what) in self._passed:       # a message can be written once more
            return
        self._passed.add((kind, what))
        if self.private:
            self.keep(what)
        if kind == "say":
            self._speak(what, now=now)
        elif not self._elsewhere:              # else it may be about what was typed
            clean = what if self.private else without_private(self.clean(what), self._private())
            if clean.split() != what.split():
                log.warning("calls: part of a %s repeated another conversation and was left out", kind)
            if clean or kind == "page":
                self._send(**{kind: clean[:self.max_page]})

    def _speak(self, text: str, *, now: bool = False) -> None:
        if not self.private and not (text := self.clean(text)):
            log.warning("calls: something to be said repeated what was private and was left out")
            return
        row_id = uuid.uuid4().hex
        if self._elsewhere or self._w is None:
            self._put_in_chat(text, id=row_id)
            return
        self._says[row_id] = text
        self._send(say=text, id=row_id, **({"now": True} if now else {}))

    def close(self, *, failed: bool = False) -> None:
        if not self._ended.is_set():
            self._failed = failed
            plain = _OPEN.sub(" ", _TAG.sub(" ", self.text)).strip()
            if (self._owed and not failed and not self.stopped.is_set()
                    and not any(kind == "say" for kind, _ in self._passed) and re.search(r"\w", plain)):
                self._speak(" ".join(plain.split()))       # they wait, and she forgot how it is done
            self._send(end=True, failed=failed and not self.answered)
            self._ended.set()

    # -- what became of it ----------------------------------------------------

    async def _see_it_through(self) -> None:
        while self._r is not None and not (self._ended.is_set() and not self._says):
            line = await self._next_line()
            if line is None:
                continue
            try:
                m = json.loads(line)
                text = self._says.pop(m["id"], "")
            except (ValueError, KeyError, TypeError):   # b"": the console is gone
                break
            if m.get("why") == "cut":
                self._put_in_chat(str(m.get("heard") or ""), id=m["id"], cut=True)
            elif m.get("why") != "dropped":
                self._put_in_chat(text, id=m["id"])
                if m.get("why") == "over":
                    self._note_unheard(text, str(m.get("heard") or ""))
        await self._ended.wait()
        for row_id, text in self._says.items():
            self._put_in_chat(text, id=row_id)
            self._note_unheard(text, "")
        self._hang_up()

    async def _next_line(self) -> Optional[bytes]:
        """The console's next line; ``None`` when her turn ended first."""
        read = asyncio.ensure_future(self._r.readline())
        ended = asyncio.ensure_future(self._ended.wait())
        try:
            # After the end only what is still to be said counts.
            await asyncio.wait({read} if self._ended.is_set() else {read, ended},
                               return_when=asyncio.FIRST_COMPLETED)
            if not read.done() and self._says:
                await asyncio.wait({read})
            return (b"" if read.exception() else read.result()) if read.done() else None
        finally:
            for t in (read, ended):
                if not t.done():
                    t.cancel()
                    await asyncio.wait({t})


# -- nothing of other conversations --------------------------------------------


def _runs(text: str) -> Iterable[str]:
    words = re.findall(r"\w+", text.lower().replace("'", "").replace("’", ""))
    return (" ".join(words[i:i + RUN]) for i in range(len(words) - RUN + 1))


def _rows(path: Optional[pathlib.Path]) -> list[dict[str, Any]]:
    try:
        with open(path, "rb") as fh:            # type: ignore[arg-type]
            fh.seek(max(0, fh.seek(0, 2) - READ_BYTES))
            lines = fh.read().split(b"\n")
    except (OSError, TypeError):
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass                                 # cut in half
    return [r for r in rows if isinstance(r, dict)]


def private_texts(chat_dir: Optional[pathlib.Path], turn_log: Optional[pathlib.Path]) -> Callable[[], set[str]]:
    """What was written lately in any chat, on any channel, or found in the notes, but not
    what was said on the phone. Read when it is needed, once a turn."""
    found: list[set[str]] = []

    def read() -> set[str]:
        if not found:
            private: set[str] = set()
            spoken: set[str] = set()
            for path in sorted(chat_dir.glob(".chat*.jsonl")) if chat_dir else ():
                rows = _rows(path)
                calls = {r.get("at") for r in rows if r.get("voice_mode") == "call"}
                for r in rows:
                    on_call = r.get("voice_mode") == "call" or (r.get("from") == "alice" and r.get("in_reply_to") in calls)
                    (spoken if on_call else private).update(_runs(str(r.get("text") or "")))
            for r in _rows(turn_log):
                for key in ("inbound", "outbound", "vault_context"):
                    private.update(_runs(str(r.get(key) or "")))
            found.append(private - spoken)
        return found[0]

    return read


def without_private(text: str, private: set[str]) -> str:
    """``text`` without the sentences that repeat something private."""
    if not private:
        return text
    kept = [
        "".join(s for s in re.findall(r".*?(?:[.!?…]+(?=\s)\s*|$)", line) if not private.intersection(_runs(s)))
        for line in text.splitlines()
    ]
    return "\n".join(k.strip() for k in kept if k.strip(" -*•"))
