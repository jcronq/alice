"""What she has looked at already, so that she doesn't go in circles. Outside the box: it can't get lost or be tidied away."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
from typing import Any

#: After that long a subject may have changed on its own.
FRESH_DAYS = 30


def _plain(topic: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"\w+", topic.lower()) if len(w) > 2)


class Looked:
    def __init__(self, path: pathlib.Path) -> None:
        self._path = path

    def entries(self) -> list[dict[str, Any]]:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in lines if line.strip()]

    def same(self, topic: str, today: dt.date | None = None) -> dict[str, Any] | None:
        """The last entry that is about the same: most of the words are."""
        today, words = today or dt.date.today(), _plain(topic)
        for entry in reversed(self.entries()):
            other = _plain(entry["topic"])
            if (today - dt.date.fromisoformat(entry["day"])).days > FRESH_DAYS:
                return None
            if words and len(words & other) >= 0.75 * max(len(words), len(other)):
                return entry
        return None

    def add(self, topic: str, outcome: str, today: dt.date | None = None) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"day": (today or dt.date.today()).isoformat(), "topic": " ".join(topic.split())[:200],
                                 "outcome": " ".join(outcome.split())[:300]}, ensure_ascii=False) + "\n")

    def text(self, last: int = 40) -> str:
        return "\n".join(f"- {e['day']} {e['topic']}: {e['outcome']}" for e in self.entries()[-last:]) or "- nothing yet"
