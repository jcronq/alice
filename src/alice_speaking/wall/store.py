"""What is kept of a public session: a folder of its own, outside the mind, that no other session is given.

``box/`` is all its harness can open (its transcript, and ``files/``: copies of what was sent there). ``kept/`` is for
the code: what was said, what still waits for an answer, and which session of the harness it is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Optional

from core import session as session_file

log = logging.getLogger(__name__)

MAX_FILE = 100 * 1024 * 1024

#: Kinds of lines. Somebody's words; hers; what a subject agent answered; nothing said, a reaction.
SAID, HERS, ANSWER, REACTION = "said", "hers", "answer", "reaction"


@dataclass
class Line:
    """One thing that was said there."""

    text: str
    kind: str = SAID
    #: Id in the record of people, "" for a stranger; the name they are shown by, and what they are to the household.
    person: str = ""
    name: str = ""
    who: str = ""
    at: float = field(default_factory=time.time)
    #: How they came in, and from where: to look them up again, and to react.
    way: str = ""
    address: str = ""
    agent: str = ""
    #: Where the answer goes.
    channel: tuple[str, str] = ("", "")
    stamp: int = 0
    quoted: str = ""
    files: list[str] = field(default_factory=list)
    #: As they came, for a home admin's order: the admin session gets these.
    originals: list[str] = field(default_factory=list)
    #: Was it meant for her?
    for_her: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    tries: int = 0
    #: Of an answer: the ring it was made for.
    ring: str = ""


def _write(path: pathlib.Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _lines(path: pathlib.Path) -> list[Line]:
    out = []
    try:
        rows = path.read_text(encoding="utf-8").split("\n")        # not splitlines: some texts hold other line ends
    except OSError:
        return []
    for row in filter(None, rows):
        try:
            doc = json.loads(row)
            doc["channel"] = tuple(doc.get("channel") or ("", ""))
            out.append(Line(**doc))
        except (ValueError, TypeError):
            log.warning("a line of a public session can't be read")
    return out


class Kept:
    """One session's folder."""

    def __init__(self, base: pathlib.Path, session: str) -> None:
        self.session = session
        self.folder = base / hashlib.sha256(session.encode()).hexdigest()[:24]
        self.box, self.kept = self.folder / "box", self.folder / "kept"
        self.files = self.box / "files"
        self._said, self._waiting, self._id = self.kept / "said.jsonl", self.kept / "waiting.jsonl", self.kept / "session.json"

    def make(self) -> None:
        for folder in (self.folder, self.box, self.kept, self.files):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not (name := self.kept / "name").exists():
            _write(name, self.session)

    # -- the harness's session ------------------------------------------------

    @property
    def session_id(self) -> Optional[str]:
        got = session_file.read(self._id)
        return got.session_id if got else None

    @session_id.setter
    def session_id(self, value: Optional[str]) -> None:
        if value:
            session_file.write(self._id, value)
        else:
            session_file.clear(self._id)

    # -- what this session of the harness has been shown out of the notes ---------

    @property
    def shown(self) -> dict[str, Any]:
        """``ids`` of passages, ``news``: which "what's new" it has, ``since``: from when on it knows the chat. Of a new session: nothing."""
        try:
            got = json.loads((self.kept / "shown.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return got if isinstance(got, dict) and got.get("of") == self.session_id else {}

    def keep_shown(self, ids: Iterable[str], news: str, since: float) -> None:
        _write(self.kept / "shown.json", json.dumps({"of": self.session_id, "ids": sorted(set(ids)), "news": news, "since": since}))

    # -- who is in the group, and since when they were seen there --------------------

    @property
    def members(self) -> dict[str, float]:
        try:
            got = json.loads((self.kept / "members.json").read_text(encoding="utf-8"))
            return {str(k): float(v) for k, v in got.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    @members.setter
    def members(self, value: dict[str, float]) -> None:
        _write(self.kept / "members.json", json.dumps(value))

    # -- what was said ----------------------------------------------------------

    def add(self, line: Line) -> None:
        fresh = not self._said.exists()
        with self._said.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(line), ensure_ascii=False) + "\n")
        if fresh:
            self._said.chmod(0o600)

    def said(self, limit: int = 0) -> list[Line]:
        got = _lines(self._said)
        return got[-limit:] if limit else got

    # -- what waits for an answer -------------------------------------------------

    def waiting(self) -> list[Line]:
        return _lines(self._waiting)

    def keep_waiting(self, lines: Iterable[Line]) -> None:
        rows = [json.dumps(asdict(x), ensure_ascii=False) for x in lines]
        if rows:
            _write(self._waiting, "\n".join(rows) + "\n")
        else:
            self._waiting.unlink(missing_ok=True)

    # -- files they sent ------------------------------------------------------------

    def take_file(self, path: str, name: str = "") -> str:
        """A copy the harness can open. "" if that is no plain file."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(fd, "rb") as src:
                st = os.fstat(src.fileno())
                if not os.path.isfile(f"/proc/self/fd/{src.fileno()}") or st.st_size > MAX_FILE:
                    return ""
                clean = re.sub(r"[^\w.-]+", "_", os.path.basename(name or path)).lstrip(".")[-80:] or "file"
                to = self.files / f"{uuid.uuid4().hex[:8]}-{clean}"
                with open(to, "xb") as out:
                    shutil.copyfileobj(src, out)
            to.chmod(0o400)
            return str(to)
        except OSError as exc:
            log.warning("a file for a public session can't be taken: %s", type(exc).__name__)
            return ""


class Store:
    def __init__(self, base: pathlib.Path) -> None:
        self.base = base

    def of(self, session: str) -> Kept:
        return Kept(self.base, session)

    def all(self) -> list[Kept]:
        out = []
        for name in sorted(self.base.glob("*/kept/name")):
            try:
                kept = Kept(self.base, name.read_text(encoding="utf-8"))
            except OSError:
                continue
            if kept.folder == name.parent.parent:
                out.append(kept)
        return out

    def forget(self, session: str) -> None:
        shutil.rmtree(self.of(session).folder, ignore_errors=True)


def as_dict(line: Line) -> dict[str, Any]:
    """What a model is shown of it. JSON, so that no text can pretend to be the frame around it."""
    out: dict[str, Any] = {"from": "you" if line.kind == HERS else line.name or "somebody", "is": line.who,
                           "at": time.strftime("%a %H:%M", time.localtime(line.at)), "text": line.text}
    if line.kind == HERS:
        out.pop("is")
    if line.quoted:
        out["replies_to"] = line.quoted
    if line.files:
        out["files"] = line.files
    return out


__all__ = ["ANSWER", "HERS", "REACTION", "SAID", "Kept", "Line", "Store", "as_dict"]
