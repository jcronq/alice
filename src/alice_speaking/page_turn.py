"""A comment on a page is a turn: which one it is, and how it went.

The app puts the comment into ``inner/surface/`` (``type: page-comment``, written by
:func:`core.pages.turn_text`). While its turn runs, the page says that she is on it; her
answer, by ``page reply`` or as a suggestion to the comment, settles the message, so that she
needn't do it herself. A turn that ends without a word gets another one, like a chat message, and
after the last the page says "Not answered" and offers to ask again. It says so at once when all she
said is that she is on it (``--working``): doing that turn over would do its work twice. Nothing here
may break a turn.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional

from core.pages import ALICE, Pages

log = logging.getLogger(__name__)

TYPE = "page-comment"
_TYPE = re.compile(rf"^type:\s*{TYPE}\s*$", re.M)
_ABOUT = re.compile(r"^about_page:\s*(\{.*\})\s*$", re.M)


class PageTurn:
    def __init__(self, pages: Pages, page: str, comment: str, blocks: list[str]) -> None:
        self.pages, self.page, self.comment, self.blocks = pages, page, comment, blocks
        self._had: set[str] = set()

    def _said(self) -> dict[str, bool]:
        """What she has said to this comment, in order → whether it is an answer, and not only that she is on it."""
        p, thread = self.pages.load(self.page), self.comment.split(".")[0]
        c = next(c for c in p["comments"] if c["id"] == thread)
        return {**{r["id"]: not r.get("working") for r in c["replies"] if r["by"] == ALICE},
                **{o["id"]: True for o in p["offers"] if o["by"] == ALICE and o.get("comment") == thread}}

    def _new(self) -> list[bool]:
        return [answer for sid, answer in self._said().items() if sid not in self._had]

    def begins(self) -> None:
        try:
            self._had = set(self._said())
            self.pages.turn_begins(self.page, self.comment)
        except Exception as exc:  # noqa: BLE001
            log.warning("the page doesn't show that she is on it: %s", exc)

    def spoke(self) -> bool:
        """She has said something, be it only that she is on it: no second turn for this."""
        try:
            return bool(self._new())
        except Exception:  # noqa: BLE001 — the page is gone: there is nobody to answer
            return True

    def answered(self) -> bool:
        """…and her last word isn't that there is more to come."""
        try:
            return self._new()[-1:] == [True]
        except Exception:  # noqa: BLE001
            return True

    def ends(self, *, again: bool) -> bool:
        """``again``: it gets another turn. Says whether she has answered."""
        answered = self.answered()
        try:
            if answered:
                self.pages.turn_answered(self.page, self.comment)
            else:
                self.pages.turn_ends(self.page, self.comment, again=again)
        except Exception as exc:  # noqa: BLE001
            log.warning("the page doesn't show how the turn went: %s", exc)
        return answered


def of(mind: Path, body: str) -> Optional[PageTurn]:
    """The turn this message starts, or ``None`` if it is another kind."""
    front = body.split("\n---", 1)[0] if body.startswith("---\n") else ""
    found = _ABOUT.search(front) if _TYPE.search(front) else None
    if found is None:
        return None
    try:
        about = json.loads(found.group(1))
        return PageTurn(Pages(mind), str(about["page"]), str(about["comment"]), [str(b) for b in about.get("blocks") or []])
    except (ValueError, KeyError, TypeError):
        return None
