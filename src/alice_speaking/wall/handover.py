"""What crosses the wall. A record that code makes from what the session knows, never from what a text says.

* **Admin → Public** (:class:`HandOver`): these words go to that person or group. Nothing else crosses.
* **Public → Admin** (:class:`HomeRequest`): what a home admin wrote in a group, word for word.
* **The yes** (:class:`Drafts`): a text that may have something private in it is shown to whoever asked, alone, and goes
  out when they put a 👍 on it or answer *yes*. Exactly that text, and only once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import pathlib
import re
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Optional

log = logging.getLogger(__name__)

SEND = "messages.send"
#: How long a draft can be let out.
DRAFT_S = 24 * 3600.0
#: How long something waits for the morning at most.
NIGHT_S = 24 * 3600.0
YES = re.compile(r"(?:(?:yes|yeah|yep|ok|okay|sure|please)[ ,]*)?(?:yes|yeah|yep|ok|okay|sure|send(?: it)?|go(?: ahead)?|do it)(?: please| now)?", re.I)
THUMB = "👍"


@dataclass(frozen=True)
class HandOver:
    """``text`` goes to ``to``. The rest says on whose word."""

    #: Id in the record of people, and how they came in: looked up again before it goes.
    asked_by: str
    way: str
    #: (transport, address)
    to: tuple[str, str]
    text: str
    agent: str = ""
    conversation: str = ""
    permission: str = SEND


@dataclass(frozen=True)
class HomeRequest:
    """A home admin wants something in a group that needs the admin session."""

    asked_by: str
    way: str
    #: The public session it comes from, and what the group is called.
    conversation: str
    group: tuple[str, str]
    label: str
    #: Their own words of this turn, and files they sent with them.
    text: str
    files: tuple[str, ...] = ()
    #: "work" or "private": what has been said about it in the group.
    kind: str = "work"
    #: The message somebody else wrote that this one answers.
    quoted: str = ""
    id: str = field(default_factory=lambda: f"home-{uuid.uuid4().hex[:8]}")


@dataclass
class Waiting:
    """A hand-over that hasn't gone out yet."""

    over: HandOver
    label: str
    #: "draft": for a yes. "night": for the morning.
    why: str
    #: Signal timestamps of the message in which they see it, and whose chat that is (id of a person).
    shown: list[int] = field(default_factory=list)
    shown_to: str = ""
    at: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    #: It answers a guest's question (:mod:`.asking`): which, and the ring the answer gets.
    question: str = ""
    ring: str = ""


class Sealed:
    """A file whose content counts only as this code wrote it."""

    def __init__(self, path: pathlib.Path, key_file: pathlib.Path) -> None:
        self._path, self._key_file = path, key_file

    def _key(self) -> bytes:
        try:
            return self._key_file.read_bytes()
        except FileNotFoundError:
            self._key_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with os.fdopen(os.open(self._key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
                fh.write(secrets.token_bytes(32))
            return self._key_file.read_bytes()

    def _seal(self, body: str) -> str:
        return hmac.new(self._key(), body.encode(), hashlib.sha256).hexdigest()

    def read(self) -> str:
        """"" if there is none. Raises if it isn't as it was written."""
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ""
        if not hmac.compare_digest(self._seal(doc["body"]), doc["seal"]):
            raise ValueError("the seal is broken")
        return doc["body"]

    def write(self, body: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump({"body": body, "seal": self._seal(body)}, fh)
        os.replace(tmp, self._path)


class Drafts:
    """The hand-overs that wait. On disk with a seal, so that what goes out is what was shown, also after a restart."""

    def __init__(self, folder: pathlib.Path) -> None:
        self._file = Sealed(folder / "waiting-to-go.json", folder / "seal")
        self._all: Optional[list[Waiting]] = None

    @property
    def all(self) -> list[Waiting]:
        if self._all is None:
            self._all = []
            try:
                for row in json.loads(self._file.read() or "[]"):
                    over = row.pop("over")
                    self._all.append(Waiting(HandOver(**{**over, "to": tuple(over["to"])}), **row))
            except Exception as exc:  # noqa: BLE001 — then nothing of it goes out
                log.error("hand-overs that waited are dropped: %s", type(exc).__name__)
        now = time.time()
        self._all = [w for w in self._all if now - w.at < (DRAFT_S if w.why == "draft" else NIGHT_S)]
        return self._all

    def _save(self) -> None:
        self._file.write(json.dumps([asdict(w) for w in self.all], ensure_ascii=False))

    def add(self, waiting: Waiting) -> None:
        """A new draft for the same place takes the place of the old one."""
        same = [w for w in self.all if w.why == waiting.why == "draft" and w.question == waiting.question and (w.over.asked_by, w.over.to) == (waiting.over.asked_by, waiting.over.to)]
        self._all = [*(w for w in self.all if w not in same), waiting]
        self._save()

    def take(self, waiting: Waiting) -> bool:
        """It goes out now, and never again. ``False``: it has gone already."""
        if waiting not in self.all:
            return False
        self.all.remove(waiting)
        self._save()
        return True

    def back(self, waiting: Waiting) -> None:
        """It couldn't be sent."""
        self._all = [*self.all, waiting]
        self._save()

    def newest_for(self, person: str) -> int:
        """When this person was last shown one that waits."""
        return max((t for w in self._drafts(person) for t in w.shown), default=0)

    # -- their yes --------------------------------------------------------------

    def reacted(self, person: str, timestamp: int, emoji: str, removed: bool) -> Optional[Waiting]:
        if removed or not emoji.startswith(THUMB):
            return None
        return next((w for w in self._drafts(person) if timestamp in w.shown), None)

    def answered(self, person: str, text: str, quoted: Optional[int], last_sent: int) -> Optional[Waiting]:
        """``last_sent``: timestamp of the last other message they got from her. A bare "yes" to that isn't meant for a draft."""
        if not YES.fullmatch((text or "").strip().rstrip(".!👍 ")):
            return None
        drafts = self._drafts(person)
        if quoted:
            return next((w for w in drafts if quoted in w.shown), None)
        newest = max(drafts, key=lambda w: max(w.shown), default=None)
        return newest if newest is not None and max(newest.shown) >= last_sent else None

    def _drafts(self, person: str) -> list[Waiting]:
        return [w for w in self.all if w.why == "draft" and w.shown and w.shown_to == person]


def shown(text: str, label: str) -> str:
    return f"For {label}, word for word:\n\n{text}\n\n{THUMB} on this, or answer yes, and it goes there."


__all__ = ["Drafts", "HandOver", "HomeRequest", "SEND", "Sealed", "THUMB", "Waiting", "YES", "shown"]
