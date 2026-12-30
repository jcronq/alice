"""Changes to the people file. Only the console calls this, for the owner after a fresh sign-in
(``apps/alice-console/backend/people_page.py``). Nothing here asks who is calling."""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import pathlib
from typing import Any, Mapping

import yaml

from .record import MODES, Broken, load_doc, mode_of, parse

HEAD = ("# Who is who, and who may do what. Changed in the console, by the owner alone. docs/components/people.md\n"
        "# mode: off (as if this file weren't there), compare (only write down differences), on.\n")
LOG = "changes.jsonl"
#: What can be changed about somebody. The id never, and who the owner is not here.
FIELDS = ("name", "ring", "home_admin", "roles", "ways_in", "agents", "settings", "welcomed", "blocked")


class Changed(Exception):
    """The file isn't the one they were looking at any more."""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def as_text(doc: Mapping[str, Any]) -> str:
    return HEAD + yaml.safe_dump(dict(doc), sort_keys=False, allow_unicode=True, width=120)


def changed(doc: dict[str, Any], what: Mapping[str, Any], today: str) -> list[str]:
    """Do ``what`` to ``doc``. Gives back which fields it was about, for the log."""
    do, pid, given = what.get("do"), what.get("id"), what.get("fields") or {}
    people = doc["people"]
    if do == "mode":
        if what.get("mode") not in MODES:
            raise Broken(f"mode has to be one of {', '.join(MODES)}")
        doc["mode"] = what["mode"]
        return [what["mode"]]
    if do == "takes_over":
        doc["takes_over"] = pid
        return []
    if do not in ("add", "change", "remove") or not isinstance(pid, str) or not isinstance(given, dict):
        raise Broken("that isn't a change there is")
    if wrong := sorted(set(given) - set(FIELDS)):
        raise Broken(f"can't be changed: {', '.join(map(str, wrong))}")
    if do == "add":
        if pid in people:
            raise Broken(f"{pid} is taken" + (", by somebody who was removed. An id is never given again"
                                              if (people[pid] or {}).get("removed") else ""))
        people[pid] = dict(given)
        return sorted(given)
    if pid not in people or (people[pid] or {}).get("removed"):
        raise Broken(f"there is no {pid}")
    if do == "remove":
        if pid == doc.get("owner"):
            raise Broken("the owner can't be removed")
        people[pid] = {"removed": today}                    # only the id stays, so that it is never given again
        if doc.get("takes_over") == pid:
            del doc["takes_over"]
        return []
    people[pid] = {**(people[pid] or {}), **given}
    return sorted(given)


def write(path: pathlib.Path, what: Mapping[str, Any], *, seen: str, by: str) -> str:
    """Change the file and give back its new digest. ``seen``: the digest of the one they had before them.
    Raises :class:`~.record.Broken` or :class:`Changed`; then nothing is written."""
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        text = path.read_text(encoding="utf-8")
        if digest(text) != seen:
            raise Changed
        parse(text)                                     # a broken file is mended by hand
        doc = load_doc(text)
        doc["mode"] = mode_of(doc.get("mode"))
        now = datetime.datetime.now(datetime.timezone.utc)
        about = changed(doc, what, now.date().isoformat())
        new = as_text(doc)
        parse(new)
        tmp = path.with_name(f".{path.name}.new")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(new)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        with os.fdopen(os.open(path.with_name(LOG), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as fh:
            fh.write(json.dumps({"at": now.isoformat(timespec="seconds"), "by": by, "do": what["do"],
                                 "id": what.get("id") or "", "about": about}) + "\n")
        return digest(new)
    finally:
        os.close(fd)
