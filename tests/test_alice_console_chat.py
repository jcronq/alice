"""Smoke tests for the alice-console chat POST + GET.

Covers the three features added together:
  * multipart POST with ``attachments[]`` → streamed to status-site as multipart
  * JSON POST backwards compatibility (no attachments)
  * GET /api/chat normalizes to chronological order
  * attachment limits — ``CHAT_MAX_FILES`` (413) and MIME allowlist (415)

The backend is a FastAPI single-file app that imports cleanly when
``sys.path`` points at ``apps/alice-console``. Tests patch the
status-site forwarder + auth so no external services are needed.
"""
from __future__ import annotations

import importlib
import re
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
def client(monkeypatch, tmp_path):
    forwarded = {}
    # Stage uploads in a per-test dir — a shared /tmp default can be
    # owned by another user on CI/dev boxes.
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "attachments")

    class FakeClient:
        async def post(self, path, json=None, data=None, files=None, params=None, **kw):
            body = json if json is not None else (data or {})
            forwarded["path"] = path
            forwarded["params"] = params
            forwarded["text"] = body.get("text")
            forwarded["files"] = (json or {}).get("files")
            forwarded["client_id"] = body.get("client_id")
            # Multipart forward: read the streamed file handles now (the
            # console closes + deletes its staged copies afterwards).
            forwarded["parts"] = [
                (field, (name, fh.read(), ctype)) for field, (name, fh, ctype) in (files or [])
            ]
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


class Datetime310(main.datetime):
    """``fromisoformat`` as strict as in Python 3.10, which the console runs on."""

    @classmethod
    def fromisoformat(cls, s):
        if s.endswith("Z") or re.search(r"[+-]\d{4}$", s):
            raise ValueError(f"Invalid isoformat string: {s!r}")
        return super().fromisoformat(s)


def test_history_is_in_order_whoever_stamped_the_time(monkeypatch):
    # His messages carry -0500, Alice's -05:00. On 3.10 the first weren't readable and all
    # went to the end: everything she had said, then everything he had.
    monkeypatch.setattr(main, "datetime", Datetime310)
    rows = [{"n": n, "at": f"2026-12-29T14:10:{n:02d}{'-0500' if n % 2 else '-05:00'}"} for n in range(6)]
    assert [r["n"] for r in main._sort_messages_chrono(rows)] == list(range(6))
    assert [r["n"] for r in main._sort_messages_chrono(rows[::-1])] == list(range(6))
    mixed = [{"n": 0, "at": 1}, {"n": 1, "at": "2026-12-15T00:00:00Z"}, {"n": 2, "at": "2026-12-14T20:00:00-05:00"}]
    assert [r["n"] for r in main._sort_messages_chrono(mixed[::-1])] == [0, 1, 2]


def test_a_row_without_a_time_stays_where_it_was():
    rows = [{"n": 0, "at": "2026-12-29T14:10:00-0500"}, {"n": 1}, {"n": 2, "at": "later"},
            {"n": 3, "at": "2026-12-29T14:10:01-05:00"}]
    assert [r["n"] for r in main._sort_messages_chrono(rows)] == [0, 1, 2, 3]


def test_multipart_post_forwards_multipart(client):
    # Attachments are streamed on to status-site as multipart (key in
    # ``?k=``), never base64'd into a JSON body held in memory.
    r = client.post(
        "/api/chat",
        data={"text": "hello pic"},
        files={"attachments": ("test.png", b"dummybytes123", "image/png")},
    )
    assert r.status_code == 200
    assert client.forwarded["text"] == "hello pic"
    assert client.forwarded["params"] == {"k": b"test-key"}
    assert client.forwarded["files"] is None
    assert client.forwarded["parts"] == [
        ("attachments", ("test.png", b"dummybytes123", "image/png"))
    ]
    # statussite mode: status-site owns the durable copy; staging is cleared.
    assert not any(main.CHAT_ATTACH_DIR.iterdir())


def test_json_post_still_works_without_attachments(client):
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 200
    assert client.forwarded["text"] == "hi"
    assert client.forwarded.get("files") is None


def test_client_id_forwarded_json_and_multipart(client):
    # <alice-chat> echo identity must reach status-site so the queued-send
    # echo folds into the persisted row instead of rendering twice.
    client.post("/api/chat", json={"text": "hi", "client_id": "cid-1"})
    assert client.forwarded["client_id"] == "cid-1"
    client.post("/api/chat", data={"text": "pic", "client_id": "cid-2"},
                files={"attachments": ("t.png", b"x", "image/png")})
    assert client.forwarded["client_id"] == "cid-2"
    client.post("/api/chat", json={"text": "old client"})
    assert client.forwarded["client_id"] is None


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


def test_get_rewrites_attachment_urls_to_proxy(monkeypatch):
    """``/api/chat`` rewrites status-site ``/chat-upload/`` URLs to the
    session-gated ``/api/chat/attachments/`` proxy so thumbnails survive
    a hard refresh (status-site's bare path doesn't resolve on this host).
    """
    class FakeClient:
        async def get(self, *a, **kw):
            r = MagicMock()
            r.raise_for_status = lambda: None
            r.json = lambda: {
                "messages": [
                    {
                        "from": "jason",
                        "text": "pic",
                        "at": "2026-12-15T01:00:00+00:00",
                        "attachments": [
                            {
                                "name": "shot.png",
                                "path": "/srv/uploads/chat/2026-12-15/shot.png",
                                "bytes": 42,
                                "url": "/chat-upload/2026-12-15/shot.png",
                                "content_type": "image/png",
                            }
                        ],
                    }
                ]
            }
            return r

    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: b"test-key")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.get("/api/chat")
            assert r.status_code == 200
            msgs = r.json()["messages"]
            assert msgs[0]["attachments"][0]["url"] == (
                "/api/chat/attachments/2026-12-15/shot.png"
            )
            # ``path`` / ``name`` / ``bytes`` / ``content_type`` untouched.
            assert msgs[0]["attachments"][0]["name"] == "shot.png"
            assert msgs[0]["attachments"][0]["content_type"] == "image/png"
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_chat_attachment_proxy_forwards_bytes(monkeypatch):
    """``/api/chat/attachments/<date>/<file>`` proxies to status-site
    ``/chat-upload/<date>/<file>?k=<key>`` with the shared key appended,
    gated by the session cookie like every other chat route.
    """
    seen: dict = {}

    class FakeResp:
        status_code = 200
        headers = {"content-type": "image/png", "content-length": "9"}

        async def aiter_raw(self):
            yield b"PNG-"
            yield b"BYTES"

        async def aclose(self):
            seen["closed"] = True

    class FakeClient:
        def build_request(self, method, path, params=None, headers=None, **kw):
            seen["path"] = path
            seen["params"] = params
            return (method, path)

        async def send(self, req, stream=False):
            seen["stream"] = stream
            return FakeResp()

    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: b"test-key")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.get("/api/chat/attachments/2026-12-15/shot.png")
            assert r.status_code == 200
            assert r.content == b"PNG-BYTES"
            assert r.headers["content-type"].startswith("image/png")
            assert seen["path"] == "/chat-upload/2026-12-15/shot.png"
            assert seen["params"] == {"k": b"test-key"}
            assert seen["stream"] is True and seen["closed"] is True
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_chat_attachment_proxy_rejects_traversal(monkeypatch):
    """Traversal / dotfile / malformed paths return 404 before any fetch."""
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            assert c.get("/api/chat/attachments/..%2Fetc%2Fpasswd").status_code == 404
            assert c.get("/api/chat/attachments/2026-12-15/.hidden").status_code == 404
            assert c.get("/api/chat/attachments/not-a-date/x.png").status_code == 404
            assert c.get("/api/chat/attachments/2026-12-15/a/b.png").status_code == 404
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
