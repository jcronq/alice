"""Tests for the Phase 4 shared-component chat shim.

Covers:

* ``translate_send_body`` as a pure function (unit).
* ``POST /api/chat/send?k=KEY`` end-to-end — the shim injects the key
  and lands a well-formed row in ``.chat.jsonl`` + drops a status-chat
  surface, mirroring ``POST /api/chat`` but with the shared-component
  envelope on the wire.
* ``GET /shared/alice-chat/alice-chat.js`` — the shared bundle is
  reachable from the status-site mount.
* ``GET /api/chat/stream?k=KEY`` — HEAD probe + initial opener frame.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request

import pytest

from status_site.server import Handler, make_server  # noqa: F401
from status_site.sources import chat_shim


# ─── unit: translate_send_body ───────────────────────────────────


def test_translate_send_body_minimal():
    out = chat_shim.translate_send_body({"text": "hello"})
    assert out == {"text": "hello", "files": []}


def test_translate_send_body_drops_channel_and_type_size():
    out = chat_shim.translate_send_body({
        "text": "hi",
        "files": [{"name": "a.txt", "type": "text/plain", "size": 2, "data": "aGk="}],
        "channel": "default",
    })
    assert out == {"text": "hi", "files": [{"name": "a.txt", "data": "aGk="}]}


def test_translate_send_body_preserves_reply_to():
    out = chat_shim.translate_send_body({"text": "x", "reply_to": "  2026-12-15T10:00:00Z  "})
    assert out["reply_to"] == "2026-12-15T10:00:00Z"


def test_translate_send_body_bad_shape_safe():
    assert chat_shim.translate_send_body(None) == {"text": "", "files": []}
    assert chat_shim.translate_send_body("not a dict") == {"text": "", "files": []}
    # Non-list files is tolerated as empty
    assert chat_shim.translate_send_body({"files": "oops"}) == {"text": "", "files": []}
    # File entries missing a name are dropped
    out = chat_shim.translate_send_body({"files": [{"data": "x"}, {"name": "ok", "data": "y"}]})
    assert out["files"] == [{"name": "ok", "data": "y"}]


# ─── fixtures: live status-site server on a random port ──────────


KEY = "shim-key-xyz"


@pytest.fixture
def live_status_site(tmp_path):
    """Spin up a real ThreadingHTTPServer on an ephemeral port.

    Mirrors the ``site`` fixture in ``test_status_site_chat.py``:
    Config is constructed directly (no env-var round-trip) and the
    background broadcaster / pollers / tracker never start.
    """
    from status_site.server import Config

    status = tmp_path / "status"
    (status / "threads").mkdir(parents=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    cfg = Config(
        status_dir=status,
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads",
        key=KEY,
        port=0,
        host="127.0.0.1",
        upload_dir_alias="/home/alice/alice-mind/inner/status-uploads",
        max_upload=1024 * 1024,
    )
    srv = make_server(cfg)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", cfg
    finally:
        srv.shutdown()
        srv.server_close()


def _post(url: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def _get(url: str) -> tuple[int, bytes, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


# ─── integration: /api/chat/send shim ────────────────────────────


def test_chat_send_shim_happy_path(live_status_site):
    base, cfg = live_status_site
    status, body = _post(
        base + f"/api/chat/send?k={KEY}",
        {"text": "hello from shared", "channel": "default", "files": [],
         "client_id": "cid-abc"},
    )
    assert status == 200
    assert body == {"ok": True}
    # The row landed in .chat.jsonl.
    lines = cfg.chat_log.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["from"] == "jason"
    assert row["text"] == "hello from shared"
    # <alice-chat> echo identity persisted (folds the optimistic echo).
    assert row["client_id"] == "cid-abc"
    # And a status-chat surface was dropped.
    surfaces = list(cfg.surface_dir.glob("*-status-chat.md"))
    assert len(surfaces) == 1


def test_chat_send_shim_rejects_bad_key(live_status_site):
    base, cfg = live_status_site
    status, body = _post(
        base + "/api/chat/send?k=wrong", {"text": "nope"}
    )
    assert status == 403
    assert body == {"error": "bad key"}
    assert not cfg.chat_log.exists() or not cfg.chat_log.read_text()


def test_chat_send_shim_missing_key(live_status_site):
    base, _ = live_status_site
    status, body = _post(base + "/api/chat/send", {"text": "nope"})
    assert status == 403


def test_chat_send_shim_empty_message_rejected(live_status_site):
    base, _ = live_status_site
    status, body = _post(
        base + f"/api/chat/send?k={KEY}", {"text": "   ", "files": []}
    )
    assert status == 400
    assert "empty" in body["error"]


def test_chat_send_shim_translates_file_shape(live_status_site):
    import base64

    base, cfg = live_status_site
    data = base64.b64encode(b"hello bytes").decode()
    status, body = _post(
        base + f"/api/chat/send?k={KEY}",
        {
            "text": "with file",
            "files": [
                {"name": "note.txt", "type": "text/plain", "size": 11, "data": data},
            ],
        },
    )
    assert status == 200, body
    row = json.loads(cfg.chat_log.read_text().splitlines()[0])
    assert row["files"] == ["note.txt"]
    assert row["attachments"][0]["name"] == "note.txt"
    # And the attachment was written to disk.
    stored = list((cfg.upload_dir / "chat").rglob("*note.txt"))
    assert len(stored) == 1


# ─── integration: /shared/alice-chat/ bundle served ──────────────


def test_shared_alice_chat_js_reachable(live_status_site):
    base, _ = live_status_site
    status, body, headers = _get(base + "/shared/alice-chat/alice-chat.js")
    assert status == 200
    assert b"AliceChatElement" in body
    ctype = headers.get("Content-Type", "")
    assert "javascript" in ctype or ctype.startswith("application/")


def test_shared_alice_chat_helpers_reachable(live_status_site):
    base, _ = live_status_site
    status, body, _ = _get(base + "/shared/alice-chat/chat-helpers.js")
    assert status == 200
    assert b"chatRowKey" in body


def test_shared_alice_chat_unknown_file_404(live_status_site):
    base, _ = live_status_site
    status, _, _ = _get(base + "/shared/alice-chat/evil.sh")
    assert status == 404


def test_shared_alice_chat_no_traversal(live_status_site):
    base, _ = live_status_site
    # URL-encoded traversal attempt must land in the 404 path, not
    # resolve up to repo files.
    status, _, _ = _get(base + "/shared/alice-chat/..%2Fmount.py")
    assert status == 404


def test_alice_chat_bundle_dir_resolves_via_env_override(tmp_path, monkeypatch):
    """``STATUS_SITE_ALICE_CHAT_DIR`` takes precedence over fallbacks."""
    bundle = tmp_path / "custom-bundle"
    bundle.mkdir()
    monkeypatch.setenv("STATUS_SITE_ALICE_CHAT_DIR", str(bundle))
    # Re-run the resolver with the override in place.
    from status_site import server as _server

    resolved = _server._resolve_alice_chat_bundle_dir()
    assert resolved == bundle


def test_alice_chat_bundle_dir_resolves_via_repo_layout():
    """No env override → the repo-relative fallback catches the bundle."""
    from status_site import server as _server

    resolved = _server._resolve_alice_chat_bundle_dir()
    assert resolved is not None
    assert (resolved / "alice-chat.js").is_file()


def test_shared_alice_chat_returns_404_when_bundle_missing(
    live_status_site, monkeypatch
):
    """Bad deploys with no bundle dir surface as a clean 404, not a 500."""
    from status_site import server as _server

    base, _ = live_status_site
    monkeypatch.setattr(_server, "_ALICE_CHAT_BUNDLE_DIR", None)
    status, _, _ = _get(base + "/shared/alice-chat/alice-chat.js")
    assert status == 404


# ─── integration: /api/chat/stream SSE ───────────────────────────


def test_chat_stream_sse_rejects_bad_key(live_status_site):
    base, _ = live_status_site
    status, body, _ = _get(base + "/api/chat/stream?k=wrong")
    assert status == 403


def test_chat_stream_sse_opens_and_pushes_row(live_status_site):
    base, cfg = live_status_site
    # Open a raw socket so we can read partial SSE frames. urllib's
    # file-like wrapper buffers until the response body is "complete",
    # which never happens on a long-lived SSE connection.
    from urllib.parse import urlsplit as _urlsplit

    parts = _urlsplit(base)
    host, port = parts.hostname, parts.port
    sock = socket.create_connection((host, port), timeout=8)
    sock.settimeout(8)
    try:
        sock.sendall(
            f"GET /api/chat/stream?k={KEY} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Accept: text/event-stream\r\n"
            f"Connection: close\r\n\r\n".encode()
        )
        received = bytearray()

        def read_until(needle: bytes, budget: float = 4.0) -> bool:
            deadline = time.monotonic() + budget
            while time.monotonic() < deadline:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    return needle in received
                if not chunk:
                    return needle in received
                received.extend(chunk)
                if needle in received:
                    return True
            return needle in received

        # Opener comment should arrive promptly.
        assert read_until(b": alice-chat-stream", budget=3.0), received
        # It follows the log from where that ends once it has begun: the first event says so.
        assert read_until(b"alice.activity", budget=8.0), received
        # Now append a chat row through the normal POST path.
        from status_site.server import handle_chat

        handle_chat(cfg, {"key": KEY, "text": "stream me"})
        assert read_until(b"stream me", budget=5.0), received
        assert b"chat.message" in received
    finally:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()
