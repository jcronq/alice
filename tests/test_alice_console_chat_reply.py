"""Reply: the quote reaches Speaking's turn input in both chat backends."""
from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

AT = "2026-12-19T21:48:00+00:00"
QUOTE = "The garage sensor dropped off twice last night. Want me to restart its bridge?"


@pytest.fixture
def client():
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_reply_note_and_prompt():
    assert main.reply_note("Alice, 9:48 PM", QUOTE) == f'(Replying to Alice, 9:48 PM: "{QUOTE}")'
    assert main.reply_note(None, "x") == '(Replying to: "x")'
    assert main.reply_note("Alice", "") == ""
    p = main._podman_prompt("Yes, restart it.", None, reply={"reply_quote": QUOTE, "reply_label": "Alice, 9:48 PM"})
    assert p.startswith('(Replying to Alice, 9:48 PM: "The garage sensor') and p.endswith("Yes, restart it.")
    v = main._podman_prompt("yes", None, voice=True, reply={"reply_quote": "Restart it?", "reply_label": "Alice, 9:48 PM"})
    assert v.index("Replying to") < v.index("Voice message")


@pytest.mark.parametrize("shared", [True, False])
def test_only_the_typed_text_keeps_file_references(monkeypatch, tmp_path, shared):
    if not shared:  # a host with just the console's own files
        monkeypatch.setattr(main, "MENTIONS_PY", tmp_path / "missing.py")
    p = main._podman_prompt(
        "look at @/mine",
        [{"path": "/up/1", "name": "x @/theirs", "bytes": 1}],
        reply={"reply_quote": "see @/theirs"},
        about={"id": "t1", "title": "@/theirs", "text": "@/theirs"},
    )
    assert "look at @/mine" in p
    assert p.count("@ /theirs") == 4 and "@/theirs" not in p


def test_statussite_payload_carries_quote(client, monkeypatch):
    sent = []

    class R:
        status_code = 200
        content = b'{"ok": true}'

    class C:
        async def post(self, url, json=None, **kw):
            sent.append(json)
            return R()

    async def cl():
        return C()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    monkeypatch.setattr(main, "_chat_client", cl)
    client.post("/api/chat", json={"text": "Yes, restart it.", "reply_to": AT,
                                   "reply_quote": QUOTE + " " * 5 + "x" * 300, "reply_label": "Alice, 9:48 PM"})
    assert sent[0]["reply_to"] == AT and sent[0]["reply_label"] == "Alice, 9:48 PM"
    assert sent[0]["reply_quote"].startswith("The garage sensor") and len(sent[0]["reply_quote"]) == 200
    client.post("/api/chat", json={"text": "no reply", "reply_quote": "stray"})
    assert "reply_quote" not in sent[1]      # a quote only rides with reply_to


def test_status_site_surface_and_shim():
    ss = importlib.import_module("status_site.server")
    doc = ss.render_chat_surface(types.SimpleNamespace(page_url=lambda page="": f"http://s/?p={page}"), text="Yes, restart it.", prior=[],
                                 reply={"reply_quote": QUOTE, "reply_label": "Alice, 9:48 PM"})
    assert f'(Replying to Alice, 9:48 PM: "{QUOTE}")\nYes, restart it.' in doc
    shim = importlib.import_module("status_site.sources.chat_shim")
    out = shim.translate_send_body({"text": "x", "reply_to": AT, "reply_quote": "q", "reply_label": "Alice, 9:48 PM"})
    assert out["reply_quote"] == "q" and out["reply_label"] == "Alice, 9:48 PM"
    assert "reply_quote" not in shim.translate_send_body({"text": "x", "reply_quote": "q"})
