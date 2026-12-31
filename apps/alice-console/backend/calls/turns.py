"""The turn driver (turn_driver.mjs) as a child process.

One request, one answer, in order. The child holds no secrets and touches
nothing; if it dies, the call ends.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

from .. import voice

SCRIPT = Path(__file__).with_name("turn_driver.mjs")


def now_ms() -> float:
    return time.monotonic() * 1000


class Turns:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._p = proc
        self._lock = asyncio.Lock()
        self.can_speak = True
        self.hearing = False
        self.onset = False         # a sound just began; it may be the caller
        self.sounds = False        # she makes listening sounds
        self.waiting = False       # a message of the caller's has no answer yet
        self.missed: list[dict[str, Any]] = []     # effects for somebody who was cancelled while asking

    @classmethod
    async def start(cls, interrupt: str = "word", wait_ms: int = voice.WAIT_MS,
                    sounds: "dict[str, Any] | None" = None) -> "Turns":
        """``interrupt``: what stops her (TM_INTERRUPTS in turn-machine.js). ``wait_ms``:
        their turn is over so long after the last word, if the sentence isn't left open.
        ``sounds``: her listening sounds, and for whom."""
        t = cls(await asyncio.create_subprocess_exec(
            "node", str(SCRIPT), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=1 << 22))
        t.sounds = bool(sounds)
        await t.ask("start", interrupt=interrupt, wait=wait_ms, **({"sounds": sounds} if sounds else {}))
        return t

    async def ask(self, t: str, **req: Any) -> list[dict[str, Any]]:
        """Send one event; the effects to carry out."""
        job = asyncio.ensure_future(self._ask(t, **req))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:         # else the next one would get this answer
            job.add_done_callback(self._unclaimed)
            raise

    def _unclaimed(self, job: asyncio.Future) -> None:
        if not job.cancelled() and job.exception() is None:
            self.missed += job.result()

    async def _ask(self, t: str, **req: Any) -> list[dict[str, Any]]:
        async with self._lock:
            req = {"t": t, "at": now_ms(), **req}
            self._p.stdin.write(json.dumps(req).encode() + b"\n")
            await self._p.stdin.drain()
            line = await self._p.stdout.readline()
        if not line:
            raise RuntimeError("the turn driver stopped")
        out = json.loads(line)
        if "can_speak" in out:
            self.can_speak, self.hearing = out["can_speak"], out["hearing"]
            self.onset, self.waiting = out["onset"], out["waiting"]
        return out["fx"]

    async def split(self, text: str, start: int, final: bool) -> tuple[list[str], int]:
        """What to say next of a message that is still being written."""
        [say] = await self.ask("draft", text=text, final=final, **{"from": start})
        return say["items"], say["next"]

    async def pcm(self, pcm16: bytes, rate: int, playing: bool, busy: bool,
                  voice: bool | None = None, talking: bool = False, unsure: bool = False) -> list[dict[str, Any]]:
        return await self.ask("pcm", rate=rate, playing=playing, busy=busy, voice=voice, talking=talking, unsure=unsure,
                              b64=base64.b64encode(pcm16).decode())

    async def close(self) -> None:
        if self._p.returncode is None:
            self._p.kill()
        await self._p.wait()
