#!/usr/bin/env python3
"""The smallest client of WS /api/voice/conversation: sends a microphone, takes what comes back.

Used by the tests, and by hand to try a console without a page or a phone:

    conversation_client.py wss://<console>/api/voice/conversation --cookie-file cookie.txt question.wav

It sends the WAV (16 kHz, mono, 16-bit) in real time and then silence, writes her voice to
answer.wav, and prints when what came. ``cookie.txt`` has the line of the Cookie header.
"""
from __future__ import annotations

import argparse
import array
import asyncio
import json
import time
import wave
from pathlib import Path
from typing import Any

IN, OUT = 16000, 24000
PIECE_S = 0.04
LOUD = 300                   # of 32768: something can be heard


class Client:
    """``ws``: an open connection of the ``websockets`` library."""

    def __init__(self, ws: Any) -> None:
        self.ws, self.mic = ws, bytearray()
        self.id = self.why = ""
        self.states: list[str] = []
        self.heard = bytearray()               # what has been played
        self.first: dict[str, float] = {}      # sound | stop → when it came last after ``mark``
        self.words: list[tuple[int, dict]] = []     # what to show, and after how much of her voice (samples) it came
        self.got = 0
        self.on_player: Any = None             # coroutine for what it is told about files; None: it doesn't play any
        self._queue = bytearray()
        self._tasks: list[asyncio.Task] = []

    async def begin(self, **hello: Any) -> "Client":
        await self.ws.send(json.dumps({"type": "hello", "v": 1, **hello}))
        self._tasks = [asyncio.create_task(x) for x in (self._read(), self._send(), self._play())]
        return self

    def say(self, pcm: bytes) -> None:
        self.mic += pcm

    def mark(self) -> None:
        self.first.clear()

    async def tell(self, **msg: Any) -> None:
        await self.ws.send(json.dumps(msg))

    async def drop(self) -> None:
        """The line breaks."""
        for t in self._tasks:
            t.cancel()
        self.ws.transport.abort()

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.ws.close()

    @property
    def loud(self) -> bool:
        x = array.array("h", bytes(self.heard[-OUT // 10 * 2:]))
        return bool(x) and max(map(abs, x)) > LOUD

    async def _read(self) -> None:
        async for m in self.ws:
            if isinstance(m, bytes):
                self._queue += m
                self.got += len(m) // 2
                continue
            m = json.loads(m)
            if m["type"] == "ready":
                self.id = m["id"]
            elif m["type"] == "state":
                self.states.append(m["state"])
            elif m["type"] == "stop":
                self._queue.clear()
                self.first.setdefault("stop", time.monotonic())
            elif m["type"] == "words":
                self.words.append((self.got, m))
            elif m["type"] == "player" and self.on_player is not None:
                await self.on_player(m)
            elif m["type"] == "over":
                self.why = m["why"]
                return

    async def _send(self) -> None:
        n, t = round(IN * PIECE_S) * 2, time.monotonic()
        while True:
            piece, self.mic[:n] = bytes(self.mic[:n]), b""
            await self.ws.send(piece + bytes(n - len(piece)))
            t += PIECE_S
            await asyncio.sleep(max(0, t - time.monotonic()))

    async def _play(self) -> None:
        n, t = round(OUT * 0.02) * 2, time.monotonic()
        while True:
            piece, self._queue[:n] = bytes(self._queue[:n]), b""
            if any(abs(x) > LOUD for x in array.array("h", piece[:len(piece) // 2 * 2])):
                self.first.setdefault("sound", time.monotonic())
            self.heard += piece + bytes(n - len(piece))
            t += 0.02
            await asyncio.sleep(max(0, t - time.monotonic()))


async def main() -> None:
    import websockets

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("wav", type=Path)
    ap.add_argument("--cookie-file", type=Path, required=True)
    ap.add_argument("--seconds", type=float, default=20.0, help="how long to listen after the question")
    ap.add_argument("--out", type=Path, default=Path("answer.wav"))
    a = ap.parse_args()
    with wave.open(str(a.wav)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (IN, 1, 2):
            ap.error("the WAV has to be 16 kHz, mono, 16-bit")
        pcm = w.readframes(w.getnframes())
    origin = a.url.replace("ws", "http", 1).split("/api/")[0]
    async with websockets.connect(a.url, origin=origin,
                                  additional_headers={"Cookie": a.cookie_file.read_text().strip()}) as ws:
        c = await Client(ws).begin()
        while not c.id and not c.why:
            await asyncio.sleep(0.02)
        if c.why:
            raise SystemExit(f"over: {c.why}")
        c.say(pcm)
        end = time.monotonic() + len(pcm) / 2 / IN
        while time.monotonic() < end + a.seconds and not c.why:
            await asyncio.sleep(0.05)
        await c.tell(type="bye")
        print("states:", " ".join(c.states))
        print("first sound:", f"{c.first['sound'] - end:.2f} s after the end of the WAV" if "sound" in c.first else "none")
        with wave.open(str(a.out), "wb") as w:
            w.setparams((1, 2, OUT, 0, "NONE", ""))
            w.writeframes(bytes(c.heard))


if __name__ == "__main__":
    asyncio.run(main())
