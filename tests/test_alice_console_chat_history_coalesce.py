"""Identical /api/chat history GETs in flight share one status-site request."""
from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


class FakeResp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


def test_concurrent_identical_polls_coalesce(monkeypatch):
    calls = []

    class C:
        async def get(self, url, params=None, headers=None):
            calls.append(dict(params))
            await asyncio.sleep(0.05)
            return FakeResp({"messages": [{"from": "alice", "at": "2026-12-19T10:00:00Z", "text": "hi"}]})

    async def client():
        return C()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", client)

    async def go():
        a = await asyncio.gather(*[main.chat_get(_s={}, before=None, limit=200) for _ in range(8)])
        b = await main.chat_get(_s={}, before=None, limit=50)   # different params: its own fetch
        return a, b

    a, b = asyncio.run(go())
    assert len(calls) == 2 and calls[0] == {"limit": 200} and calls[1] == {"limit": 50}
    assert all(x["messages"][0]["text"] == "hi" for x in a)
    a[0]["messages"].append({"x": 1})                    # callers get their own copy
    assert len(a[1]["messages"]) == 1
    assert main._HISTORY_INFLIGHT == {}


def test_upstream_error_reaches_every_waiter(monkeypatch):
    import httpx

    class C:
        async def get(self, url, params=None, headers=None):
            await asyncio.sleep(0.02)
            raise httpx.ConnectError("down")

    async def client():
        return C()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", client)

    async def go():
        return await asyncio.gather(*[main.chat_get(_s={}, before=None, limit=200) for _ in range(3)])

    for r in asyncio.run(go()):
        assert r["messages"] == [] and "unreachable" in r["error"]
