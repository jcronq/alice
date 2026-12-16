"""Smoke tests for the alice-console chat POST + GET.

Covers the three features added together:
  * multipart POST with ``attachments[]`` → forwarded as base64 ``files``
  * JSON POST backwards compatibility (no attachments)
  * GET /api/chat normalizes to chronological order
  * attachment limits — ``CHAT_MAX_FILES`` (413) and MIME allowlist (415)

The backend is a FastAPI single-file app that imports cleanly when
``sys.path`` points at ``apps/alice-console``. Tests patch the
status-site forwarder + auth so no external services are needed.
"""
from __future__ import annotations

import base64
import importlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

# ``apps/alice-console/`` is not on the default import path (it's a
# sibling app, not under ``src/``). Prepend it before importing.
_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

# Importing ``backend.main`` requires alice-console's extra deps
# (``ruamel.yaml``, FastAPI, etc.). Skip gracefully when the dev venv
# lacks them — the dedicated ``apps/alice-console/venv`` always has
# them when Jason runs these locally.
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


@pytest.fixture
def client(monkeypatch):
    forwarded = {}

    class FakeClient:
        async def post(self, path, json=None, **kw):
            forwarded["path"] = path
            forwarded["text"] = (json or {}).get("text")
            forwarded["files"] = (json or {}).get("files")
            r = MagicMock()
            r.content = b'{"ok":true}'
            r.status_code = 200
            return r

        async def get(self, *a, **kw):
            r = MagicMock()
            r.raise_for_status = lambda: None
            r.json = lambda: {
                "messages": [
                    {"from": "jason", "text": "first", "at": "2026-12-15T01:00:00+00:00"},
                    {"from": "alice", "text": "second", "at": "2026-12-15T00:00:00+00:00"},
                ]
            }
            return r

    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: b"test-key")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.forwarded = forwarded
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_safe_filename_strips_traversal():
    assert main._safe_filename("../../etc/passwd") == "passwd"
    assert main._safe_filename(".hidden") == "hidden"
    assert main._safe_filename("") == "attachment"
    assert main._safe_filename("ok.png") == "ok.png"


def test_chat_sort_key_orders_mixed_timestamps():
    k_int = main._chat_sort_key({"at": 1})
    k_iso = main._chat_sort_key({"at": "2026-12-15T00:00:00+00:00"})
    k_missing = main._chat_sort_key({})
    assert k_int < k_iso < k_missing


def test_multipart_post_forwards_base64(client):
    r = client.post(
        "/api/chat",
        data={"text": "hello pic"},
        files={"attachments": ("test.png", b"dummybytes123", "image/png")},
    )
    assert r.status_code == 200
    assert client.forwarded["text"] == "hello pic"
    assert client.forwarded["files"][0]["name"] == "test.png"
    assert base64.b64decode(client.forwarded["files"][0]["data"]) == b"dummybytes123"


def test_json_post_still_works_without_attachments(client):
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 200
    assert client.forwarded["text"] == "hi"
    assert client.forwarded.get("files") is None


def test_get_normalizes_to_chronological(client):
    r = client.get("/api/chat")
    msgs = r.json()["messages"]
    assert [m["text"] for m in msgs] == ["second", "first"]


def test_too_many_attachments_returns_413(client):
    files_list = [
        ("attachments", (f"f{i}.png", b"x" * 10, "image/png"))
        for i in range(main.CHAT_MAX_FILES + 1)
    ]
    r = client.post("/api/chat", data={"text": "many"}, files=files_list)
    assert r.status_code == 413


def test_disallowed_mime_returns_415(client):
    r = client.post(
        "/api/chat",
        data={"text": "bad"},
        files={"attachments": ("evil.sh", b"#!/bin/sh\n", "application/x-sh")},
    )
    assert r.status_code == 415


def test_empty_message_returns_400(client):
    r = client.post("/api/chat", json={"text": ""})
    assert r.status_code == 400
