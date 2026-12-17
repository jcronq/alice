"""alice-console chat backends — one codebase, two per-host configs.

``ALICE_CONSOLE_CHAT_MODE`` picks the backend:
  * ``statussite`` (aimax1) — proxy to status-site; console stores nothing.
  * ``podman-exec`` (Bazzite) — run ``alice-client`` inside the container
    and keep a local JSONL log.

Both must store a sent message exactly once, carry the ``client_id``
echo identity (alice#968), and expose in-flight sends on /healthz.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    main = importlib.import_module("backend.main")
except ImportError as e:  # pragma: no cover
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


class _FakeProc:
    def __init__(self, out: bytes, rc: int = 0, hang: bool = False):
        self._out, self.returncode, self._hang = out, rc, hang
        self.killed = False

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._out, b""

    def kill(self):
        self.killed = True


@pytest.fixture
def podman(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    procs: list[_FakeProc] = []
    reply = {"out": b"pong", "hang": False}

    async def fake_exec(*cmd, **kw):
        calls.append(list(cmd))
        p = _FakeProc(reply["out"], hang=reply["hang"])
        procs.append(p)
        return p

    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "ALICE_CONTAINER", "experimental-alice")
    monkeypatch.setattr(main, "CONTAINER_CMD", ["podman"])
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", tmp_path / "chat-podman.jsonl")
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "att")
    monkeypatch.setattr(main, "CHAT_ATTACH_CONTAINER_DIR", "/state/att")
    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", fake_exec)
    # Status-site must never be touched in podman mode.
    monkeypatch.setattr(main, "_chat_client", AsyncMock(side_effect=AssertionError("status-site used")))
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.calls, c.procs, c.reply = calls, procs, reply
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_container_cmd_sudo_follows_runtime():
    assert main._container_cmd("docker") == ["sudo", "-n", "docker"]
    assert main._container_cmd("podman") == ["podman"]


def test_podman_send_runs_alice_client_once_and_stores_once(podman):
    r = podman.post("/api/chat", json={"text": "ping", "client_id": "cid-1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reply"]["text"] == "pong"
    assert body["user"]["client_id"] == "cid-1"

    assert len(podman.calls) == 1
    cmd = podman.calls[0]
    assert cmd[:2] == ["podman", "exec"]
    assert "experimental-alice" in cmd
    # Mid-turn steering (alice#966): every send shares one conversation.
    assert "ALICE_CLI_CONVERSATION=alice-console" in cmd
    assert cmd[-2:] == ["-p", "ping"]

    msgs = podman.get("/api/chat").json()["messages"]
    assert [m["text"] for m in msgs] == ["ping", "pong"]
    assert [m.get("client_id") for m in msgs if m["from"] == "jason"] == ["cid-1"]
    # A second history read (≈ page reload) returns the same rows, no dupes.
    assert podman.get("/api/chat").json()["messages"] == msgs


def test_podman_attachment_path_mapped_into_container(podman):
    r = podman.post(
        "/api/chat",
        data={"text": "see file", "client_id": "cid-2"},
        files=[("attachments", ("a.txt", b"hello", "text/plain"))],
    )
    assert r.status_code == 200, r.text
    prompt = podman.calls[0][-1]
    assert "/state/att/" in prompt and "a.txt" in prompt
    att = r.json()["user"]["attachments"][0]
    assert att["url"].startswith("/api/chat/attachments/")
    got = podman.get(att["url"])
    assert got.status_code == 200 and got.content == b"hello"


def test_podman_attachment_route_rejects_traversal(podman):
    assert podman.get("/api/chat/attachments/..%2Fetc%2Fpasswd").status_code == 404
    assert podman.get("/api/chat/attachments/2026-01-01/x.png").status_code == 404


def test_podman_timeout_kills_client(podman, monkeypatch):
    monkeypatch.setattr(main, "CHAT_PODMAN_TIMEOUT", 0.05)
    podman.reply["hang"] = True
    r = podman.post("/api/chat", json={"text": "slow"})
    assert r.status_code == 504
    assert podman.procs[0].killed
    assert podman.get("/healthz").json()["chat_inflight"] == 0


def test_podman_stream_is_heartbeat_not_statussite(podman):
    with podman.stream("GET", "/api/chat/stream") as r:
        assert r.status_code == 200
        first = next(r.iter_lines())
        assert json.loads(first.removeprefix("data: "))["type"] == "snapshot"


def test_statussite_send_forwards_once_and_stores_nothing_locally(monkeypatch, tmp_path):
    posts: list[dict] = []

    class FakeClient:
        async def post(self, path, json=None, **kw):
            posts.append(json)
            r = MagicMock()
            r.content, r.status_code = b'{"ok":true}', 200
            return r

    log = tmp_path / "chat-podman.jsonl"
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", log)
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: b"k")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/chat", json={"text": "ping", "client_id": "cid-9"})
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert r.status_code == 200
    assert len(posts) == 1 and posts[0]["client_id"] == "cid-9"
    assert not log.exists()


def test_healthz_reports_config_and_inflight():
    with TestClient(main.app) as c:
        h = c.get("/healthz").json()
    assert h["ok"] and h["chat_inflight"] == 0
    assert h["chat_mode"] == main.CHAT_MODE and h["instance"] == main.ALICE_CONSOLE_INSTANCE


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("", [8033, 8034]),
        ('[{"name":"a","port":9001,"service":"x.service","host":"10.0.0.5"}]', [9001]),
        ("not json", [8033, 8034]),
        ('[{"name":"a","port":"9001","service":"x"}]', [8033, 8034]),
    ],
)
def test_llama_servers_config(raw, expect):
    servers = main._load_llama_servers(raw)
    assert [s["port"] for s in servers] == expect


def test_hostinfo_url_follows_llama_host():
    gpu, host = main._resolve_hostinfo_urls({"host": "10.0.0.5", "port": 1})
    assert gpu == "http://10.0.0.5:9621/api/v1/gpu"
    assert host == "http://10.0.0.5:9621/api/v1/host"
    assert main._resolve_hostinfo_urls({"port": 1})[0].startswith("http://127.0.0.1:9621/")
