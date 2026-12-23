"""The live "what is Alice doing" line, as one viewer may see it.

Reads ``inner/state/activity.json`` (written by the speaking daemon,
``src/alice_speaking/internal/activity.py``) and returns the
``alice.activity`` event that ``<alice-chat>`` renders. Stdlib only: loaded by
alice-console and, by path, by the status site.

Two audiences:

* **detailed**: the owner's own signed-in view. The current line, how long it
  has been going, and the background jobs.
* **generic** (the default): everyone else, and every view that can't tell
  who is looking. Only "Working" / "Idle" / not responding. No times and no
  job count: how long and how much is already about somebody.

The file's mtime is the daemon's heartbeat. Old means the daemon is down, and
then no activity is reported at all, whatever the file still says.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

EVENT_TYPE = "alice.activity"
FILE_NAME = "activity.json"

#: The daemon beats every 5 s; a busy event loop may skip a few.
STALE_S = 30.0
#: A finished step stays up this long before the turn's own line returns, so
#: quick successive tools don't flicker.
STEP_LINGER_S = 4.0
#: Streams re-send an unchanged state this often: proof that it's current.
RESEND_S = 10.0
#: How often a stream looks for a change.
POLL_S = 1.0

OFFLINE = "Alice isn't responding"
STOPPED = "Alice is restarting"
STOPPED_FOR_S = 60.0
NOT_YET = "Live status starts after Alice's next restart"


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _event(state: str, text: str, now: float, since: float | None = None,
           jobs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    ev: dict[str, Any] = {"type": EVENT_TYPE, "state": state, "text": text, "now": round(now, 1)}
    if since:
        ev["since"] = since
    if jobs:
        ev["jobs"] = jobs
    return ev


def _jobs(raw: Any) -> list[dict[str, Any]]:
    return [
        {"text": str(j["text"]), "since": _num(j.get("since"))}
        for j in (raw if isinstance(raw, list) else [])
        if isinstance(j, dict) and j.get("text")
    ]


def build(doc: dict[str, Any] | None, mtime: float | None, *, detailed: bool = False,
          now: float | None = None) -> dict[str, Any]:
    """The event for one viewer. ``doc`` / ``mtime``: the parsed file, or
    ``None`` when there isn't a readable one."""
    now = time.time() if now is None else now
    if doc is None or mtime is None:
        # A daemon from before this feature: say nothing about what she's doing.
        return _event("unknown", NOT_YET if detailed else "", now)
    state = doc.get("state")
    if state == "stopped" and now - mtime < STOPPED_FOR_S:
        return _event("offline", STOPPED, now, mtime if detailed else None)
    if state == "stopped" or now - mtime > STALE_S:
        return _event("offline", OFFLINE, now, mtime if detailed else None)
    if state not in ("working", "idle"):
        return _event("unknown", "", now)
    if not detailed:
        return _event(state, "Working" if state == "working" else "Idle", now)

    jobs = _jobs(doc.get("jobs"))
    turn = doc.get("turn")
    if isinstance(turn, dict):
        text = str(turn.get("base") or "Working")
        ended = _num(turn.get("step_ended_at"))
        if turn.get("step") and (ended is None or now - ended < STEP_LINGER_S):
            text = str(turn["step"])
        return _event("working", text, now, _num(turn.get("since")), jobs)
    if len(jobs) == 1:
        text = jobs[0]["text"]
        if text == "A background job":
            text = "Working on a background job"
        return _event("working", text, now, jobs[0]["since"], jobs)
    if jobs:
        return _event("working", f"Working on {len(jobs)} background jobs", now,
                      jobs[0]["since"], jobs)
    return _event("idle", "Idle", now, _num(doc.get("idle_since")))


def read(path: Path, *, detailed: bool = False, now: float | None = None) -> dict[str, Any]:
    """:func:`build` from the file. Never raises."""
    try:
        path = Path(path)
        # mtime first: a rewrite in between only makes it look older.
        mtime = path.stat().st_mtime
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            doc = None
    except (OSError, ValueError):
        doc, mtime = None, None
    return build(doc, mtime, detailed=detailed, now=now)


class Feed:
    """Change detection for one stream: :meth:`poll` returns the event when it
    differs from the last one sent, or every ``RESEND_S`` as a heartbeat."""

    def __init__(self, path: Path, *, detailed: bool = False) -> None:
        self._path = Path(path)
        self._detailed = detailed
        self._sent: dict[str, Any] | None = None
        self._sent_at = 0.0

    def poll(self) -> dict[str, Any] | None:
        ev = read(self._path, detailed=self._detailed)
        key = {k: v for k, v in ev.items() if k != "now"}
        tick = time.monotonic()
        if key == self._sent and tick - self._sent_at < RESEND_S:
            return None
        self._sent, self._sent_at = key, tick
        return ev
