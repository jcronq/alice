"""How far somebody has come in what they listen to, and what was read out up to there.

Both lie next to ``voice.json``, in ``audio/``: a file per person, so a place holds on every
device and after a restart, and the words of each book, written down while it played. What was
never played isn't there, so nobody can tell it. The words of a book are the same for
everybody; who gets how many of them is decided by how far they have come themselves.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("alice-console.calls")

MARGIN_S = 1.0


def _name(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


class Places:
    """One person's. A place: ``{"file": number, "name": its name, "at": seconds in it, …}``."""

    def __init__(self, folder: Path, person: str) -> None:
        self._path = folder / f"places-{re.sub(r'[^a-z0-9]', '', person.lower())[:20]}-{_name(person)[:8]}.json"

    def _all(self) -> dict[str, Any]:
        try:
            d = json.loads(self._path.read_text())
            return d if isinstance(d, dict) and isinstance(d.get("items"), dict) else {"items": {}}
        except FileNotFoundError:
            return {"items": {}}
        except (OSError, ValueError):
            log.warning("playing: %s can't be read", self._path.name)
            return {"items": {}}

    def get(self, item: str) -> dict[str, Any]:
        p = self._all()["items"].get(item)
        return p if isinstance(p, dict) else {}

    @property
    def last(self) -> str:
        """What they listened to last, if they haven't finished or stopped it."""
        return str(self._all().get("last") or "")

    def save(self, item: str, place: dict[str, Any], *, last: bool = True) -> None:
        d = self._all()
        d["items"][item] = {**place, "when": round(time.time())}
        d["last"] = item if last else ""
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(d, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)


class Said:
    """The words of one book: stretches ``(file, from, to, text)``."""

    def __init__(self, folder: Path, item: str) -> None:
        self._path = folder / "words" / f"{_name(item)}.jsonl"
        self._parts: list[tuple[int, float, float, str]] = []
        try:
            for line in self._path.read_text(encoding="utf-8").splitlines():
                d = json.loads(line)
                self._parts.append((int(d["file"]), float(d["from"]), float(d["to"]), str(d["text"])))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("playing: some of the words of a book can't be read")

    def covers(self, file: int, at: float) -> float | None:
        """Is this moment written down already? Up to where?"""
        return max((b for f, a, b, _ in self._parts if f == file and a - 0.05 <= at < b - 0.05), default=None)

    def add(self, file: int, a: float, b: float, text: str) -> None:
        self._parts.append((file, a, b, text))
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"file": file, "from": round(a, 2), "to": round(b, 2), "text": text}, ensure_ascii=False) + "\n")

    def up_to(self, file: int, at: float) -> list[tuple[int, float, float, str]]:
        """In the book's order, and nothing that comes after that place."""
        return sorted(p for p in self._parts if p[3] and (p[0] < file or p[0] == file and p[2] <= at + MARGIN_S))
