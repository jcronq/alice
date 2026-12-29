#!/usr/bin/env python3
"""A simulated Echo: echo-dot-assist's daemon (hassmic) in Wyoming mode, without the Echo.

Written after reading hassmic's source as of 2026-12-29 (src/hassmic/proto_wyoming.c and
the satellite's states in main.c); none of its code is in here. It listens, as the real one
does, and takes one client at a time. What it copies, because the server has to cope with it:

* A wake word or the button sends ``run-pipeline``, then 0.8 s of zeros, then the microphone
  from the end of the wake word on. Sound leaves it only between that and the end of the run.
* ``audio-start`` … ``audio-stop`` is a reply; ``played`` comes when it is over, and ends the
  run. With ``-D`` (``duplex``) the microphone stays open through it, without it it closes.
* The button during a reply silences it at once, but says nothing: only after ``audio-stop``
  does a new run begin. While it listens or thinks the button does nothing.
* With ``-D`` a wake word during a reply is left to the client, which isn't told.
* 30 s of listening or thinking end the run, without a word. So does the mute button.
* ``detection`` and ``voice-stopped`` change the ring, and reset those 30 s.

    echo_sim.py --port 16700 --say hello.wav     wakes, says it, and prints what happens
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
import wave
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.echo import wyoming  # noqa: E402

RATE = 16000
CHUNK = 1024
LEAD_IN_S = 0.8
PIPELINE_TIMEOUT_S = 30.0
IDLE, LISTENING, THINKING, SPEAKING = "idle", "listening", "thinking", "speaking"
LOUD = 300                   # above that, somebody in the room hears it


def tone(secs: float, hz: float = 300, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(secs * RATE)) / RATE
    return (amp * 32767 * np.sin(2 * np.pi * hz * t)).astype("<i2")


class SimEcho:
    def __init__(self, name: str = "Echo Dot 2 00aa11", *, duplex: bool = True, noise: float = 12.0,
                 leak: float = 0.0, seed: int = 0) -> None:
        """``noise``: of the room. ``leak``: so much of the reply the echo canceller leaves."""
        self.name, self.duplex, self._noise, self._leak = name, duplex, noise, leak
        self._rng = np.random.default_rng(seed)
        self.state = IDLE
        self.streaming = self.muted = self.running = False
        self._flush = self._barge = False
        self._since = time.monotonic()
        self._w: asyncio.StreamWriter | None = None
        self._one = asyncio.Lock()                     # one client; the next one waits
        self._q: deque[tuple[str, Any]] = deque()
        self._more = asyncio.Event()
        self._talk = np.zeros(0, "<i2")
        self._playing = np.zeros(0, "<i2")             # what comes out of the speaker just now
        self._tasks: list[asyncio.Task] = []
        self._writers: list[asyncio.StreamWriter] = []
        self.port = 0
        # what a test wants to know
        self.log: list[tuple[float, str]] = []         # when, what
        self.heard: list[tuple[float, float]] = []     # when, how loud: 20 ms each
        self.left: list[tuple[float, str]] = []        # sound left it: when, in which state
        self.said_until = 0.0                          # the last loud sample they said
        self.cut_at = 0.0                              # the button silenced a reply

    # ── what people do ──

    def say(self, x: np.ndarray) -> None:
        self._talk = np.concatenate([self._talk, x])

    @property
    def talking(self) -> bool:
        return len(self._talk) > 0

    def wake(self, word: "np.ndarray | None" = None) -> None:
        """``word``: its sound, if the Echo is set to send that along."""
        self._note("wake")
        if not self.running or self.muted:
            return
        if self.state == IDLE:
            self._begin()
            word = np.zeros(0, "<i2") if word is None else word
            for i in range(0, len(word), CHUNK):
                self._mic(word[i:i + CHUNK])
        elif self.state == SPEAKING and not self.duplex and not self._flush:
            self._barge = self._flush = True

    def button(self) -> None:
        self._note("button")
        if not self.running or self.muted:
            return
        if self.state == IDLE:
            self._begin()
        elif self.state == SPEAKING and not self._flush:
            self._barge = self._flush = True
            self.cut_at = time.monotonic()

    def mute(self, on: bool = True) -> None:
        self._note("mute" if on else "unmute")
        self.muted = on
        if on:
            self._barge = False
            if self.state == LISTENING:
                self._finish()
            else:
                self.streaming = False

    # ── the states ──

    def _note(self, what: str) -> None:
        self.log.append((time.monotonic(), what))

    def _set(self, state: str) -> None:
        if state != self.state:
            self.state, self._since = state, time.monotonic()
            self._note(state)

    def _send(self, type_: str, data: dict[str, Any] | None = None, payload: bytes = b"") -> None:
        if self._w is not None and not self._w.is_closing():
            self._w.write(wyoming.encode(type_, data, payload))

    def _begin(self) -> None:
        self._note("run")
        self._send("run-pipeline", {"start_stage": "asr", "end_stage": "tts", "restart_on_end": False,
                                    "wake_word_name": "alexa"})
        self.streaming = True
        for _ in range(int(LEAD_IN_S * RATE) // CHUNK):
            self._mic(np.zeros(CHUNK, "<i2"))
        self._set(LISTENING)

    def _finish(self) -> None:
        self.streaming = False
        self._set(IDLE)
        if self._barge and self._w is not None and self.running and not self.muted:
            self._barge = False
            self._begin()

    def _mic(self, x: np.ndarray) -> None:
        self.left.append((time.monotonic(), self.state))
        self._send("audio-chunk", {"rate": RATE, "width": 2, "channels": 1,
                                   "timestamp": int(time.monotonic() * 1000)}, x.astype("<i2").tobytes())

    async def _capture(self) -> None:
        t = time.monotonic()
        while True:
            t += CHUNK / RATE
            await asyncio.sleep(max(0.0, t - time.monotonic()))
            if self.state in (LISTENING, THINKING) and time.monotonic() - self._since > PIPELINE_TIMEOUT_S:
                self._note("timeout")
                self._finish()
            x, self._talk = self._talk[:CHUNK], self._talk[CHUNK:]
            if len(x) and np.abs(x).max() > LOUD:
                self.said_until = time.monotonic()
            if not self.streaming:
                continue
            out = self._rng.normal(0, self._noise, CHUNK)
            out[:len(x)] += x
            if self._leak and len(self._playing):
                y = np.interp(np.arange(CHUNK), np.arange(len(self._playing)), self._playing)
                out += self._leak * y
            self._mic(np.clip(out, -32768, 32767))

    async def _playback(self) -> None:
        rate, due = RATE, 0.0
        while True:
            while not self._q:
                self._playing = np.zeros(0, "<i2")
                self._more.clear()
                await self._more.wait()
            kind, data = self._q.popleft()
            if self._flush and kind != "stop":
                continue
            if kind == "start":
                rate, due = data, time.monotonic()
            elif kind == "data":
                x = np.frombuffer(data, "<i2")
                n = max(1, rate // 50)
                for i in range(0, len(x), n):
                    if self._flush:
                        break
                    y = x[i:i + n]
                    self._playing = y
                    due = max(due, time.monotonic())
                    self.heard.append((due, float(np.sqrt(np.mean(y.astype(float) ** 2)))))
                    due += len(y) / rate
                    await asyncio.sleep(max(0.0, due - time.monotonic()))
            else:
                self._flush = False
                self._note("played")
                self._send("played")
                self._finish()

    # ── the line ──

    async def open(self, port: int = 0, host: str = "127.0.0.1") -> "SimEcho":
        self._server = await asyncio.start_server(self._serve, host, port)
        self.port = self._server.sockets[0].getsockname()[1]
        self._tasks = [asyncio.create_task(self._capture()), asyncio.create_task(self._playback())]
        return self

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self._writers.append(w)
        with contextlib.suppress(ConnectionError, asyncio.CancelledError):
            async with self._one:
                self._w = w
                self._note("connected")
                try:
                    while (ev := await wyoming.read(r)) is not None:
                        self._handle(ev)
                finally:
                    self._w, self.running, self._barge = None, False, False
                    self._note("disconnected")
                    self._finish()
                    w.close()

    def _handle(self, ev: wyoming.Event) -> None:
        t = ev.type
        if t == "audio-chunk":
            if not self._flush:
                self._push("data", ev.payload)
        elif t == "describe":
            self._send("info", {"satellite": {"name": self.name, "installed": True, "version": "2026.12.29",
                                              "description": "Echo Dot 2 with Amazon audio front end"}})
        elif t == "ping":
            self._send("pong")
        elif t == "run-satellite":
            self.running = True
        elif t == "detection":
            self._set(LISTENING)
        elif t in ("voice-stopped", "transcript"):
            if t == "transcript":
                self._note(f"transcript {ev.data.get('text')}")
                self.streaming = False
            if self.state == LISTENING:
                self._set(THINKING)
        elif t == "audio-start":
            if not self.duplex:
                self.streaming = False
            self._set(SPEAKING)
            self._push("start", int(ev.data.get("rate") or 22050))
        elif t == "audio-stop":
            self._push("stop", None)
        elif t == "error" and self.state != SPEAKING:
            self._note(f"error {ev.data.get('code')}")
            self._finish()

    def _push(self, kind: str, data: Any) -> None:
        self._q.append((kind, data))
        self._more.set()

    def drop(self) -> None:
        """The Wi-Fi is gone."""
        if self._w is not None:
            self._w.transport.abort()

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        for w in self._writers:
            w.close()
        self._server.close()

    # ── what came of it ──

    @property
    def loud(self) -> bool:
        return bool(self.heard) and self.heard[-1][1] > LOUD and time.monotonic() - self.heard[-1][0] < 0.06

    def first_sound_after(self, t: float) -> float | None:
        """Seconds from ``t`` to the first sound of a reply."""
        return next((at - t for at, db in self.heard if at > t and db > LOUD), None)

    def times(self, what: str) -> list[float]:
        return [t for t, w in self.log if w == what]


def read_wav(path: str) -> np.ndarray:
    with wave.open(path) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2")[::w.getnchannels()]
        return np.interp(np.arange(0, len(x), w.getframerate() / RATE), np.arange(len(x)), x).astype("<i2")


async def main() -> None:
    p = argparse.ArgumentParser(description="A simulated Echo for trying the server.")
    p.add_argument("--port", type=int, default=16700)
    p.add_argument("--no-duplex", action="store_true", help="as if -D were missing on the Echo")
    p.add_argument("--say", action="append", default=[], help="a WAV to say after the wake word; again for a follow-up")
    a = p.parse_args()
    echo = await SimEcho(duplex=not a.no_duplex).open(a.port)
    print(json.dumps({"listening": echo.port}), flush=True)
    while not echo.running:
        await asyncio.sleep(0.05)
    for n, path in enumerate(a.say):
        if not n or echo.state == IDLE:
            echo.wake()
        echo.say(read_wav(path))
        while echo.talking:
            await asyncio.sleep(0.02)
        end = echo.said_until
        while (first := echo.first_sound_after(end)) is None:
            await asyncio.sleep(0.02)
        print(json.dumps({"said": path, "first_sound_s": round(first, 2)}), flush=True)
        while echo.state == SPEAKING:
            await asyncio.sleep(0.05)
    while echo.state != IDLE:
        await asyncio.sleep(0.1)
    for t, what in echo.log:
        print(f"{t - echo.log[0][0]:7.2f}  {what}")
    await echo.close()


if __name__ == "__main__":
    asyncio.run(main())
