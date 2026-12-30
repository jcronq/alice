"""The memory worker is on, and yet no run has come to its end for two hours: say so.

From October to December 2026 every run was killed by its time limit before it was through, and
nothing showed it: the liveness file is touched when a run *begins*, and :mod:`.inbox_stall` was
quiet because the notes were filed. So this goes by :data:`COMPLETE`, which a run touches last.

Called from the ``alice-thinker-watchdog`` tick (every 30s, whatever is switched on), like
:mod:`.inbox_stall`; one surface for Speaking, again after a day while it lasts. Switched off is no
stall. Nor is the time she wasn't running at all: the two hours count from when this check has been
seeing the worker on without a gap.
"""

from __future__ import annotations

import json
import os
import pathlib
import time
from datetime import datetime, timezone
from typing import Optional

COMPLETE = "memory-worker-complete"
LOG = "memory-worker.log"
ON_SINCE = "memory-worker-on-since"
ALERTED = "memory-worker-stall-alerted"

THRESHOLD_SECONDS = 2 * 3600
REALERT_SECONDS = 24 * 3600
#: No tick for so long: she wasn't running.
GAP_SECONDS = 15 * 60


def _settings(mind: pathlib.Path) -> dict:
    try:
        section = json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8")).get("memory_worker")
    except (OSError, ValueError, AttributeError):
        return {}
    return section if isinstance(section, dict) else {}


def _mtime(path: pathlib.Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _on_since(stamp: pathlib.Path, now: float) -> float:
    """Since when it has been on, as far as this check saw. The file's date is the last look."""
    since = now
    if now - _mtime(stamp) <= GAP_SECONDS:
        try:
            since = min(now, float(stamp.read_text()))
        except (OSError, ValueError):
            pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{since}\n")
    os.utime(stamp, (now, now))
    return since


def _stuck_in(log: pathlib.Path) -> str:
    """The step the last run didn't get out of."""
    try:
        with log.open("rb") as fh:
            fh.seek(max(0, log.stat().st_size - 64 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return "unknown"
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "memory_worker_stage":
            return str(event.get("next") or "unknown")
    return "unknown"


def _event(mind: pathlib.Path, payload: dict) -> None:
    try:
        with (mind / "memory" / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), **payload}) + "\n")
    except OSError:
        pass


def check(mind: pathlib.Path, state_dir: pathlib.Path, *, now: Optional[float] = None) -> Optional[pathlib.Path]:
    """One look. Returns the surface if it wrote one."""
    now = time.time() if now is None else now
    settings, alerted = _settings(mind), state_dir / ALERTED
    if settings.get("enabled", True) is False:
        for stamp in (state_dir / ON_SINCE, alerted):
            stamp.unlink(missing_ok=True)
        return None

    complete = _mtime(state_dir / COMPLETE)
    silent = now - max(complete, _on_since(state_dir / ON_SINCE, now))
    cadence = settings.get("cadence_minutes")
    if silent < max(THRESHOLD_SECONDS, 3 * 60 * cadence if isinstance(cadence, int) else 0):
        if complete > _mtime(alerted) > 0:
            alerted.unlink(missing_ok=True)
            _event(mind, {"event": "memory_worker_recovered"})
        return None
    if now - _mtime(alerted) < REALERT_SECONDS:
        return None

    step = _stuck_in(state_dir / LOG)
    last = datetime.fromtimestamp(complete, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if complete else "never"
    surface = mind / "inner" / "surface"
    surface.mkdir(parents=True, exist_ok=True)
    path = surface / f"{datetime.fromtimestamp(now, tz=timezone.utc):%Y-%m-%dT%H-%M-%S}-memory-worker-stall.md"
    tmp = surface / f".{path.name}.tmp"
    tmp.write_text(
        "---\npriority: action\ntype: memory-worker-stall\nsource: alice-thinker-watchdog\nreply_expected: false\n---\n\n"
        "# The memory worker doesn't get through\n\n"
        f"It is switched on, and no run has come to its end for {silent / 3600:.1f}h (the last one: {last}). "
        f"The step it didn't get out of: `{step}`.\n\n"
        f"Look at the `memory_worker_stage` lines in `{state_dir / LOG}`: each names a step that was done, how long "
        "it took, and what came next. This comes again every 24h until a run is through.\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
    alerted.write_text(f"{now}\n")
    os.utime(alerted, (now, now))
    _event(mind, {"event": "memory_worker_stalled", "silent_seconds": round(silent), "step": step})
    return path
