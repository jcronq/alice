"""One page as something to listen to: its sentences, its headings, its sound and how far somebody has come.

The page's button (:mod:`.routes`) and a conversation with Alice (:mod:`..playing.pages`) both go through this,
so they have the same sounds and the same place. Who may have a page is asked in :mod:`.pages`, for a session,
every time.

A place names the sentence, and the heading it stands under, by their hashes. So it survives a change of the
page: the same sentence, else the beginning of the same section, else the beginning.
"""
from __future__ import annotations

import asyncio
import importlib.util
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import voice as _voice
from ..playing.places import Places
from . import sounds as _s
from . import text as _text
from .pages import Page, Pages
from .voice import BYTES_S, Voice

FEWEST = 8                       # words: less than that isn't worth a button


def possible() -> bool:
    need = ("av", "numpy", *(("kokoro_onnx",) if _voice.VOICE_BACKEND == "local" else ()))
    return _voice.VOICE_BACKEND != "off" and all(importlib.util.find_spec(m) for m in need)


def sounding() -> str:
    """The voice, and the words it has been taught to say (scripts/say-as.sh): then other sounds."""
    try:
        taught = "#" + _s._h(_voice.SETTINGS_FILE.with_name("say-as.json").read_text())[:12]
    except (OSError, ValueError):
        taught = ""
    return _voice.current_voice() + taught


@dataclass(frozen=True)
class Script:
    """A page as it is now, in the voice of now."""

    name: str
    page: Page
    said: list[tuple[str, float]] = field(default_factory=list)
    heads: list[tuple[int, str]] = field(default_factory=list)
    voice: str = ""

    @property
    def key(self) -> str:
        return self.page.sound or _s.key_of(self.said, self.voice)

    @property
    def readable(self) -> bool:
        return bool(self.page.sound) or sum(len(t.split()) for t, _ in self.said) >= FEWEST

    def mark(self, i: int) -> str:
        return _s.mark(self.said[i][0], self.voice)

    def head(self, i: int) -> int:
        """The sentence that is the heading above sentence ``i``; -1: there is none."""
        return max((at for at, _ in self.heads if at <= i), default=-1)

    def find(self, name: str, near: float = 0) -> int | None:
        """The sentence with this mark; if it is said several times, the one nearest to ``near``."""
        return min((i for i in range(len(self.said)) if self.mark(i) == name), key=lambda i: abs(i - near), default=None) if name else None


class Reader:
    def __init__(self, pages: Pages, folder: Callable[[], Path], voice: Any = None) -> None:
        self.pages, self._folder = pages, folder
        self._says = voice or Voice()
        self._stores: dict[Path, _s.Sounds] = {}
        self._texts: dict[str, Any] = {}
        self._writing = threading.Lock()

    @property
    def folder(self) -> Path:
        return self._folder()

    @property
    def sounds(self) -> _s.Sounds:
        at = self.folder
        if at not in self._stores:
            self._stores[at] = _s.Sounds(at, self._says)
        return self._stores[at]

    async def script(self, name: str, session: dict[str, Any], page: Page | None = None) -> Script:
        """Raises what the page's own route raises."""
        page = page or await self.pages.get(name, session)
        if page.sound or not possible():
            return Script(name, page)
        text = _s._h(page.text)
        if text not in self._texts:
            while len(self._texts) >= 16:
                self._texts.pop(next(iter(self._texts)))
            self._texts[text] = await asyncio.to_thread(_text.with_headings, page.text)
        said, heads = self._texts[text]
        return Script(name, page, said, heads, sounding())

    # ── how far they have come ──

    def place(self, script: Script, person: str) -> tuple[dict[str, Any], int, float]:
        """(what was kept, the sentence they are at, so many seconds into it). Blocks."""
        p = Places(self.folder, person).get(script.name)
        into = float(p.get("into") or 0)
        near = int(p.get("i") or 0)
        if (i := script.find(str(p.get("mark") or ""), near)) is not None:
            return p, i, into
        if (i := script.find(str(p.get("head") or ""), near)) is not None:
            return p, i, 0.0
        return p, 0, 0.0

    def keep(self, script: Script, person: str, i: int, into: float) -> None:
        """They have come to ``into`` seconds of sentence ``i``. Blocks."""
        now = {"key": "", "at": 0.0, **self.marks_of(script, i), "into": round(into, 2)}
        marks = self.sounds.marks(script.key)
        if i < len(marks):                         # else nobody knows yet when that is
            now |= {"key": script.key, "at": round(marks[i][1] / BYTES_S + into, 2)}
        elif i or into:
            now["at"] = round(_text.length_s(script.said[:i]) + into, 2)
        self.save(person, script.name, now)

    @staticmethod
    def marks_of(script: Script, i: int) -> dict[str, Any]:
        head = script.head(i)
        return {"mark": script.mark(i), "i": i, **({"head": script.mark(head)} if head >= 0 else {})}

    def save(self, person: str, name: str, now: dict[str, Any]) -> None:
        with self._writing:                        # the page and a call may do so at the same time
            Places(self.folder, person).save(name, now)

    def close(self) -> None:
        for x in self._stores.values():
            x.close()
        if hasattr(self._says, "close"):
            self._says.close()
