"""Background shell commands, run by the daemon instead of the CLI.

``Bash(run_in_background=true)`` inside a Speaking turn ties the command
to that turn's Claude CLI process: the CLI either holds the turn open
until the command ends, or kills the command when the turn is closed.
The daemon's PreToolUse hook therefore takes the command over and runs
it here. Its end arrives as a :class:`BackgroundTaskCompleteEvent`
(``kind="command"``), i.e. a fresh turn, the same way an ``Agent``
dispatch reports back.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import signal
import time
from typing import Any, Optional

# Same defaults as the Bash tool's own ``timeout`` for background runs.
DEFAULT_TIMEOUT_S = 1800.0
MAX_TIMEOUT_S = 7200.0

# Shorter than the daemon's 3 s wait for cancelled background work.
_TERM_GRACE_S = 2.0
_TAIL_BYTES = 4000
_LOG_KEEP_S = 7 * 86400


def timeout_seconds(raw_ms: Any) -> float:
    """The Bash tool's ``timeout`` (milliseconds) as a bounded limit."""
    try:
        seconds = float(raw_ms) / 1000.0
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    return min(seconds, MAX_TIMEOUT_S) if seconds > 0 else DEFAULT_TIMEOUT_S


class BackgroundCommand:
    """One running command: own process group, output in ``log_path``."""

    def __init__(
        self, proc: asyncio.subprocess.Process, log_path: pathlib.Path, timeout: float
    ) -> None:
        self._proc = proc
        self.log_path = log_path
        self.timeout = timeout

    @property
    def pid(self) -> int:
        return self._proc.pid

    @classmethod
    async def start(
        cls,
        command: str,
        *,
        log_path: pathlib.Path,
        cwd: Optional[str],
        timeout: float,
        env: Optional[dict[str, str]] = None,
        shell: Optional[pathlib.Path] = None,
    ) -> "BackgroundCommand":
        """``env``: on top of the daemon's own. ``shell``: that of a closed room (:mod:`..home_box`), which gets nothing of it."""
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _prune(log_path.parent)
        with open(log_path, "wb", opener=_private) as out:
            proc = await asyncio.create_subprocess_exec(
                str(shell or "bash"),
                "-c",
                command,
                cwd="/" if shell else cwd if cwd and os.path.isdir(cwd) else None,
                env={"LANG": "C.UTF-8"} if shell else {**os.environ, **env} if env else None,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        return cls(proc, log_path, timeout)

    async def wait(self) -> tuple[bool, str]:
        """Wait for the end; ``(is_error, summary)``. Kills the whole
        process group at the time limit or on cancellation."""
        try:
            code = await asyncio.wait_for(self._proc.wait(), self.timeout)
        except asyncio.TimeoutError:
            await self._kill()
            minutes = round(self.timeout / 60, 1)
            return True, f"Stopped at its {minutes:g}-minute time limit."
        except asyncio.CancelledError:
            await self._kill()
            raise
        return code != 0, f"Exit code {code}."

    async def _kill(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._proc.pid, sig)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._proc.wait(), _TERM_GRACE_S)
                return

    def output_tail(self) -> str:
        try:
            with open(self.log_path, "rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - _TAIL_BYTES))
                text = fh.read().decode("utf-8", "replace").strip()
        except OSError:
            return "(output unavailable)"
        if not text:
            return "(no output)"
        return ("…" if size > _TAIL_BYTES else "") + text


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _prune(directory: pathlib.Path) -> None:
    cutoff = time.time() - _LOG_KEEP_S
    for old in directory.glob("*.log"):
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < cutoff:
                old.unlink()
