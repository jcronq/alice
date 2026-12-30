"""What begins later, and whose it is then: reminders, and what a restart cut off.

Each is a file of its own, outside of every box, with the person in it. When it is time the turn is theirs, in the box again; the file goes
when that turn is over, so a restart in between loses nothing. The harness's own timers are no use for this: they belong to the shared
session, and would go off in whoever's turn it is by then.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import pathlib
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .whose import Whose, from_json, to_json

log = logging.getLogger(__name__)

REMINDER, CUT_OFF = "reminder", "cut off"
EVERY = {"day": 1, "week": 7}
#: What was cut off so long ago isn't worth a turn.
TOO_OLD_S = 7 * 86400.0
TRIES = 3


@dataclass
class Later:
    whose: Whose
    text: str
    at: float
    every: str = ""
    kind: str = REMINDER
    #: The way and address it came by, while it isn't known whose it is.
    came_by: tuple[str, str] = ("", "")
    tries: int = 0
    made: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: f"r-{uuid.uuid4().hex[:8]}")


class Laters:
    def __init__(self, folder: pathlib.Path) -> None:
        self._folder = folder
        #: Their turn is waiting or running.
        self._out: set[str] = set()

    def _path(self, id_: str) -> pathlib.Path:
        return self._folder / f"{id_}.json"

    def _save(self, r: Later) -> None:
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._path(r.id).with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump({**asdict(r), "whose": to_json(r.whose)}, fh, ensure_ascii=False)
        os.replace(tmp, self._path(r.id))

    def add(self, whose: Whose, text: str, at: float, *, every: str = "", kind: str = REMINDER, came_by: tuple[str, str] = ("", "")) -> Later:
        r = Later(whose, text, at, every, kind, came_by)
        self._save(r)
        return r

    def _read(self, path: pathlib.Path) -> Optional[Later]:
        try:
            doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            whose, doc["came_by"] = from_json(doc.pop("whose")), tuple(doc.get("came_by") or ("", ""))
            return Later(whose, **doc) if whose is not None and not whose.free else None
        except Exception:  # noqa: BLE001 — whose it is can't be told, so nobody's turn comes of it
            log.exception("%s can't be read; left where it is", path.name)
            return None

    @property
    def all(self) -> list[Later]:
        return sorted((r for p in self._folder.glob("r-*.json") if (r := self._read(p)) is not None), key=lambda r: r.at)

    def of(self, person: str) -> list[Later]:
        return [r for r in self.all if person and r.whose.person == person and r.kind == REMINDER]

    def drop(self, person: str, id_: str) -> bool:
        if not re.fullmatch(r"r-[0-9a-f]{8}", id_) or not any(r.id == id_ for r in self.of(person)):
            return False
        self._path(id_).unlink(missing_ok=True)
        return True

    def due(self) -> list[Later]:
        """Those whose time has come. Each once, until :meth:`over`."""
        now, out = time.time(), []
        for r in self.all:
            if r.at <= now and r.id not in self._out:
                if r.kind == CUT_OFF and now - r.at > TOO_OLD_S:
                    self._path(r.id).unlink(missing_ok=True)
                    continue
                self._out.add(r.id)
                out.append(r)
        return out

    def wait(self, r: Later) -> None:
        """It can't be told now whose it is, or how to reach them: it stays as it is, and is looked at again."""
        self._out.discard(r.id)

    def there(self, r: Later) -> bool:
        return self._path(r.id).is_file()

    def over(self, r: Later, ok: bool) -> None:
        self._out.discard(r.id)
        if not self.there(r):                                    # they have taken it back meanwhile
            return
        if not ok and r.tries + 1 < TRIES:
            r.tries, r.at = r.tries + 1, time.time() + 300.0
        elif r.every in EVERY:
            r.tries = 0
            while r.at <= time.time():
                # By the clock on the wall, so that eight stays eight when the clocks change.
                r.at = (dt.datetime.fromtimestamp(r.at) + dt.timedelta(days=EVERY[r.every])).timestamp()
        else:
            self._path(r.id).unlink(missing_ok=True)
            return
        self._save(r)


__all__ = ["CUT_OFF", "Later", "Laters", "REMINDER"]
