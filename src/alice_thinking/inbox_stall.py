"""Inbox-drain stall detector — alert when ``inner/notes/`` stops draining.

Speaking's only memory-write path is a note in ``inner/notes/``; thinking's
wake (Step 2) and the memory worker's Stage B are the drains. When both are
broken, notes pile up with no signal anywhere: 2026-12-14 → 12-21 the
inbox grew to 836 notes over seven days before anyone noticed, because the
existing liveness check (``metrics.vault_health`` ``wake-stall``) runs *inside*
a thinking wake — it can't fire while thinking is down.

This module is the out-of-band check. It is called from the
``alice-thinker-watchdog`` tick (every 30s, independent of
``thinking.enabled`` and ``memory_worker.enabled``) and is pure stdlib file
I/O, so it costs one directory listing per tick and no model calls.

Rule: if the oldest drainable note in the inbox is older than
``threshold_seconds`` (default 6h; a healthy drain clears notes within
minutes), drop one ``inbox-drain-stall`` surface for Speaking and append an
``inbox_drain_stalled`` event. A stamp file under the worker state dir
suppresses repeats; the alert re-fires every ``realert_seconds`` (24h) while
the stall persists, and the stamp is cleared — with an
``inbox_drain_recovered`` event — once the oldest note is fresh again.

Two things are no stall. **Both parts switched off**: then nobody is meant to file,
the notes wait, and the console says so beside the switch. And what only thinking takes
while thinking is off: the records of background jobs (``*.json``).

``sm-*`` hint notes are excluded: the SM dispatcher drops them for thinking's
SM lane and they can legitimately sit for days. So is the marker of a job that
still runs (``worker-<id>.json`` without its ``worker-<id>-done.json``): it is
meant to stay until the job ends.
"""

from __future__ import annotations

import json
import os
import pathlib
import time
from datetime import datetime, timezone
from typing import Optional

from core.config import parts

DEFAULT_THRESHOLD_SECONDS = 6 * 3600
DEFAULT_REALERT_SECONDS = 24 * 3600
STAMP_NAME = "inbox-stall-alerted"
SKIP_PREFIXES = ("sm-",)


def _running(name: str, names: set[str]) -> bool:
    """Is this the marker of a background job that hasn't ended yet?"""
    return (
        name.startswith("worker-")
        and name.endswith(".json")
        and not name.endswith("-done.json")
        and f"{name[:-5]}-done.json" not in names
    )


def scan_inbox(
    mind: pathlib.Path, *, now: Optional[float] = None, records: bool = True
) -> tuple[int, Optional[pathlib.Path], Optional[float]]:
    """Return ``(count, oldest_path, oldest_age_seconds)`` over drainable
    top-level inbox files (non-hidden, not ``sm-*``, no running job's marker). ``records``: those of jobs too."""
    if now is None:
        now = time.time()
    inbox = mind / "inner" / "notes"
    count = 0
    oldest: Optional[pathlib.Path] = None
    oldest_mtime = float("inf")
    try:
        entries = list(os.scandir(inbox))
    except OSError:
        return 0, None, None
    names = {entry.name for entry in entries}
    for entry in entries:
        name = entry.name
        if name.startswith(".") or name.startswith(SKIP_PREFIXES) or _running(name, names):
            continue
        if not records and not name.endswith(".md"):
            continue
        try:
            if not entry.is_file():
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        count += 1
        if mtime < oldest_mtime:
            oldest_mtime = mtime
            oldest = pathlib.Path(entry.path)
    if oldest is None:
        return 0, None, None
    return count, oldest, max(0.0, now - oldest_mtime)


def _last_consumed_day(mind: pathlib.Path) -> Optional[str]:
    consumed = mind / "inner" / "notes" / ".consumed"
    try:
        days = sorted(p.name for p in consumed.iterdir() if p.is_dir())
    except OSError:
        return None
    return days[-1] if days else None


def _append_event(events_log: pathlib.Path, payload: dict) -> None:
    try:
        events_log.parent.mkdir(parents=True, exist_ok=True)
        with events_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), **payload}) + "\n")
    except OSError:
        pass


def _write_surface(
    mind: pathlib.Path,
    *,
    count: int,
    oldest: pathlib.Path,
    age: float,
    now: float,
) -> pathlib.Path:
    surface_dir = mind / "inner" / "surface"
    surface_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    path = surface_dir / f"{stamp}-inbox-drain-stall.md"
    hours = age / 3600.0
    body = (
        "---\n"
        "priority: action\n"
        "type: inbox-drain-stall\n"
        "source: alice-thinker-watchdog\n"
        "reply_expected: false\n"
        "---\n\n"
        "# Memory inbox is not draining\n\n"
        f"`inner/notes/` holds {count} undrained notes; the oldest "
        f"(`{oldest.name}`) has waited {hours:.1f}h. A healthy drain clears "
        "notes within minutes, so nothing is turning Speaking's notes into "
        "memory right now.\n\n"
        f"- thinking: {'on' if parts.is_on(mind, 'thinking') else 'off'}\n"
        f"- memory: {'on' if parts.is_on(mind, 'memory') else 'off'}\n"
        f"- last `.consumed/` day: {_last_consumed_day(mind) or 'none'}\n\n"
        "Memory files them; if it is off, thinking does. The one that is on isn't "
        "working: look at `/state/worker/memory-worker-stderr.log`, or `grep -a '\"event\": \"exception\"' "
        "/state/worker/thinking.log | tail`. This alert repeats every 24h "
        "until the oldest note is fresh again.\n"
    )
    tmp = surface_dir / f".{path.name}.tmp"
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return path


def check(
    mind: pathlib.Path,
    state_dir: pathlib.Path,
    *,
    events_log: Optional[pathlib.Path] = None,
    now: Optional[float] = None,
    threshold_seconds: int = DEFAULT_THRESHOLD_SECONDS,
    realert_seconds: int = DEFAULT_REALERT_SECONDS,
) -> Optional[pathlib.Path]:
    """One stall check. Returns the surface path if an alert was written."""
    if now is None:
        now = time.time()
    if events_log is None:
        events_log = mind / "memory" / "events.jsonl"
    stamp = state_dir / STAMP_NAME

    thinking = parts.is_on(mind, "thinking")
    if not thinking and not parts.is_on(mind, "memory"):
        stamp.unlink(missing_ok=True)      # off, not broken
        return None

    count, oldest, age = scan_inbox(mind, now=now, records=thinking)
    if oldest is None or age is None or age < threshold_seconds:
        if stamp.exists():
            try:
                stamp.unlink()
            except OSError:
                pass
            _append_event(
                events_log, {"event": "inbox_drain_recovered", "inbox_count": count}
            )
        return None

    try:
        if now - stamp.stat().st_mtime < realert_seconds:
            return None
    except OSError:
        pass  # no stamp yet → alert

    path = _write_surface(mind, count=count, oldest=oldest, age=age, now=now)
    state_dir.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{now}\n")
    os.utime(stamp, (now, now))
    _append_event(
        events_log,
        {
            "event": "inbox_drain_stalled",
            "inbox_count": count,
            "oldest_note": oldest.name,
            "oldest_age_seconds": round(age, 1),
            "surface": str(path),
        },
    )
    return path
