"""Async subprocess + JSONL line reader for pi-coding-agent.

Spawns ``pi`` (or ``$ALICE_PI_BIN``) with the constructed argv (flags
and paths only — the prompt goes over stdin, never argv),
streams stdout line-by-line, and yields parsed JSON objects. Pi
emits one JSON object per newline in ``--mode json``.

Non-JSON lines (rare; pi can write a non-JSON header on auth
errors before the session opens) are skipped silently — the
translator's ``error`` event handles real failure cases.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import AsyncIterator, Optional, Sequence


__all__ = ["stream_pi_events", "PI_BIN", "pi_bin"]


# Buffer cap for the line-by-line JSONL reader. asyncio.StreamReader
# defaults to 64KiB per line, which a single pi ``message_end`` event
# (full message content + usage + nested partials) can blow through —
# observed "Separator is found, but chunk is longer than limit"
# exceptions on real wakes that wrote large note bodies. 10 MiB
# matches the cap claude_agent_sdk's subprocess transport uses for
# the same reason.
_PI_STDOUT_BUFFER_LIMIT = 10 * 1024 * 1024


def pi_bin() -> str:
    """Return the pi binary path. Read fresh from the environment
    every call so test fixtures + runtime config changes take
    effect without a module reload."""
    return os.environ.get("ALICE_PI_BIN", "pi")


# Back-compat module-level name. New callers should prefer
# :func:`pi_bin` (or read ``ALICE_PI_BIN`` directly) so the test
# pattern of monkeypatching the env var works without import
# bookkeeping.
PI_BIN = pi_bin()


async def _feed_stdin(writer: asyncio.StreamWriter, data: bytes) -> None:
    """Write the whole prompt to pi's stdin, then close it (EOF).

    Runs as its own task so a prompt larger than the pipe buffer can't
    deadlock against pi's stdout. A pi that exits before reading
    everything surfaces through the exit-code path, not here.
    """
    try:
        writer.write(data)
        await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            writer.close()
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass


async def stream_pi_events(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
    stdin_data: Optional[bytes] = None,
) -> AsyncIterator[dict]:
    """Spawn pi; yield parsed JSONL events from stdout.

    ``stdin_data`` is the turn prompt. Pi (print / json mode) reads piped
    stdin to EOF and uses it as the initial message, so the prompt never
    has to sit in argv where ``ps`` / ``/proc/<pid>/cmdline`` expose it.
    ``None`` → stdin is ``/dev/null`` (never the daemon's own stdin).

    Caller is responsible for cancellation (wrap in asyncio.timeout).
    If iteration stops early (cancel, timeout, consumer error) pi is
    killed rather than awaited, so callers' cleanup runs promptly.
    Non-zero exit after a full drain is surfaced as RuntimeError, with
    stderr captured for diagnostics.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=(
            asyncio.subprocess.PIPE
            if stdin_data is not None
            else asyncio.subprocess.DEVNULL
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        limit=_PI_STDOUT_BUFFER_LIMIT,
    )
    assert proc.stdout is not None and proc.stderr is not None
    feeder: Optional[asyncio.Task] = None
    if stdin_data is not None:
        assert proc.stdin is not None
        feeder = asyncio.create_task(_feed_stdin(proc.stdin, stdin_data))

    drained = False
    try:
        async for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # Pi writes a "Shell cwd was reset to ..." line
                # post-exit; skip non-JSON noise.
                continue
        drained = True
    finally:
        if feeder is not None and not feeder.done():
            feeder.cancel()
        if not drained and proc.returncode is None:
            # Cancelled / timed out / consumer bailed: don't wait for pi
            # to finish the turn on its own.
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        rc = await proc.wait()
        if feeder is not None:
            try:
                await feeder
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if drained and rc != 0:
            stderr_bytes = await proc.stderr.read()
            stderr = stderr_bytes.decode("utf-8", errors="replace")
            raise RuntimeError(f"pi exited {rc}: {stderr[:1000]}")
