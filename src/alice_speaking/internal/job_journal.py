"""What a background job says between its steps, for the Activity page.

Workers narrate in a sentence or two before their next tool call ("Both files
pass. One more run under load."). That is the only readable trace of a running
job. :class:`JobJournal` passes it on to ``workers.json`` after
:meth:`.activity.ActivityTracker.journal_line` has taken out whatever isn't
plain words or may be private. The brief, tool calls, their results and the
final report never go through here.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from core.kernel import NullHandler

from .worker_state import WorkerStateFile

log = logging.getLogger(__name__)

__all__ = ["JobJournal"]

#: "Last active" is written at most this often.
ACTIVE_EVERY_S = 60.0


class JobJournal(NullHandler):
    def __init__(
        self,
        handle: str,
        state: WorkerStateFile,
        *,
        readable: Optional[Callable[[str], Optional[str]]],
        now: Callable[[], float] = time.time,
    ) -> None:
        self._handle = handle
        self._state = state
        self._readable = readable
        self._now = now
        self._said: list[str] = []
        self._written = 0.0

    async def on_text(self, text: str) -> None:
        # Held until the next tool call: the last text is the report.
        self._said.append(text)

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        said, self._said = "".join(self._said), []
        try:
            line = self._readable(said) if said.strip() and self._readable else None
            if line or self._now() - self._written >= ACTIVE_EVERY_S:
                self._written = self._now()
                self._state.active(self._handle, line=line)
        except Exception:  # noqa: BLE001 — must never break the job
            log.exception("job journal failed for %s", self._handle)
