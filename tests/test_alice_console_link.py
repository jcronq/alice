"""console.link frames on the chat stream (header connection mark)."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "apps/alice-console"


@pytest.fixture()
def main(monkeypatch):
    monkeypatch.syspath_prepend(str(APP))
    mod = sys.modules.get("backend.main") or importlib.import_module("backend.main")
    return mod


def _links(frames):
    evs = [json.loads(f[6:]) for f in frames if f.startswith(b"data: ")]
    return [e for e in evs if e["type"] == "console.link"]


async def _take(agen, n=None):
    out = []
    async for f in agen:
        out.append(f)
        if n and len(out) >= n:
            await agen.aclose()
            break
    return out


def test_link_follows_first_upstream_frame_and_reports_the_drop(main, monkeypatch):
    monkeypatch.setattr(main, "_alice_alive", lambda: True)

    async def upstream():
        yield b'data: {"type":"snapshot"}\n\n'
        yield b": ping\n\n"

    frames = asyncio.run(_take(main._with_link(upstream())))
    assert frames[0] == b'data: {"type":"snapshot"}\n\n'
    assert b": ping\n\n" in frames
    assert [e["chat"] for e in _links(frames)] == [True, False]


def test_dead_chat_backend_still_says_the_console_is_up(main, monkeypatch):
    monkeypatch.setattr(main, "_alice_alive", lambda: True)

    async def upstream():
        raise OSError("connection refused")
        yield b""  # pragma: no cover

    frames = asyncio.run(_take(main._with_link(upstream())))
    assert _links(frames) == [{"type": "console.link", "chat": False, "alice": True}]


def test_link_repeats_while_idle_and_closes_upstream(main, monkeypatch):
    monkeypatch.setattr(main, "LINK_EVERY_S", 0.02)
    monkeypatch.setattr(main, "_alice_alive", lambda: False)
    closed = []

    async def upstream():
        try:
            yield b": hello\n\n"
            await asyncio.sleep(30)
        finally:
            closed.append(True)

    frames = asyncio.run(_take(main._with_link(upstream()), n=4))
    assert _links(frames) == [{"type": "console.link", "chat": True, "alice": False}] * 3
    assert closed


def test_alice_alive_reads_the_liveness_file(main, monkeypatch, tmp_path):
    f = tmp_path / "speaking-alive"
    monkeypatch.setattr(main, "SPEAKING_ALIVE", f)
    assert main._alice_alive() is None
    f.touch()
    assert main._alice_alive() is True
    old = time.time() - main.SPEAKING_ALIVE_STALE_S - 5
    os.utime(f, (old, old))
    assert main._alice_alive() is False
