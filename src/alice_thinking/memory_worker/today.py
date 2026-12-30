"""What the memory worker may do only so often a day.

It files and tidies with plain code. Two things cost something: asking a model (:mod:`.stage_d`), and
a file in ``inner/surface/``, which is a full turn of Alice's, paid like an answer to her owner. Both
are counted here, before they happen, so that a run that breaks off doesn't get another try for free.
"""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Optional

#: As many as there are runs in a day, one each half hour.
MODEL_CALLS = 48
#: Turns of Alice's for what was found while tidying.
TURNS = 1

FILE = pathlib.Path("inner/state/memory-worker-today.json")


def take(mind: pathlib.Path, what: str, limit: int, *, today: Optional[datetime.date] = None) -> bool:
    """One more of ``what`` today? ``False`` if there have been ``limit``, or if it can't be counted."""
    path, day = mind / FILE, (today or datetime.date.today()).isoformat()
    try:
        count = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        count = {}
    if not isinstance(count, dict) or count.get("day") != day:
        count = {"day": day}
    done = count.get(what)
    done = done if isinstance(done, int) else 0
    if done >= limit:
        return False
    count[what] = done + 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(count) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    return True
