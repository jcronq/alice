"""The status site gives the chat to nobody without its key: not a word, a length or a hint. It is on
the home network, where anybody can ask it. Everything said here is invented."""
from __future__ import annotations

import json

import pytest

from status_site import call_quick, server
from tests.test_status_site_chat import KEY, post, req, site, surfaces  # noqa: F401

SECRET = "the walrus sleeps in the attic"
#: Every address a browser can ask for something of the chat.
ADDRESSES = ["/api/chat", "/api/chat?limit=5", "/api/chat?before=2099-01-01T00:00:00Z&limit=5", "/api/chat?thread=katie",
             "/api/chat?thread=nobody", "/api/chat?thread=../x", "/api/chat/stream", "/api/chat/stream?thread=katie", "/api/events"]


@pytest.fixture
def talked(site):  # noqa: F811
    cfg, port = site
    (cfg.status_dir / "index.md").write_text("# Overview\n\n## Notes\n\nx\n")
    assert post(port, {"key": KEY, "text": SECRET})[0] == 200
    assert post(port, {"key": KEY, "text": SECRET, "thread": "katie"})[0] == 200
    cfg.broadcaster = server.SectionBroadcaster({})
    return cfg, port


@pytest.mark.parametrize("key", ["", "k=", "k=wrong", "k=%00", "k=" + KEY[:-1], "k=" + KEY + "x", "key=" + KEY])
@pytest.mark.parametrize("path", ADDRESSES)
def test_nothing_without_the_key(talked, path, key):
    _, port = talked
    for method in ("GET", "HEAD"):
        status, body, headers = req(port, method, path + ("&" if "?" in path else "?") + key)
        assert status == 403 and body == (b"" if method == "HEAD" else b'{"error": "bad key"}')
        # The same for every chat, there or not, long or short.
        assert headers["Content-Length"] == str(len(b'{"error": "bad key"}')) and "ETag" not in headers


@pytest.mark.parametrize("name, value", [("X-Status-Key", "wrong"), ("X-Status-Key", ""), ("Authorization", KEY), ("If-None-Match", "*")])
def test_nor_with_another_header(talked, name, value):
    _, port = talked
    status, body, _ = req(port, "GET", "/api/chat", headers={name: value})
    assert status == 403 and b"walrus" not in body


@pytest.mark.parametrize("how", ["address", "header"])
def test_with_the_key_it_is_as_before(talked, how):
    _, port = talked
    for thread in ("", "katie"):
        path, headers = f"/api/chat?thread={thread}", {}
        if how == "address":
            path += f"&k={KEY}"
        else:
            headers = {"X-Status-Key": KEY}
        status, body, _ = req(port, "GET", path, headers=headers)
        assert status == 200 and json.loads(body)["messages"][-1]["text"] == SECRET


#: What anybody on the home network may still read. None of it may have anything of the chat in it.
OPEN = ["/", "/index.md", "/pages.json", "/bugs.md", "/api/threads", "/api/pages", "/api/note?slug=chat", "/api/history?slug=chat",
        "/api/history?slug=.chat", "/api/item-state", "/api/waiting-order", "/api/reviews", "/api/review?slug=chat", "/api/effort",
        "/api/item-timeline/chat", "/api/presence/status", "/api/chat/voice-modes", "/api/surfaces", "/.chat.jsonl", "/.chat-katie.jsonl",
        "/%2echat.jsonl", "/assets/../.chat.jsonl", "/assets/%2e%2e/.chat.jsonl", "/.chat-status.jsonl", "/.chat-trace.jsonl",
        "/chat-upload/2026-01-01/x", "/api/activity"]


def test_no_other_address_has_anything_of_it(talked):
    _, port = talked
    for path in OPEN:
        _, body, _ = req(port, "GET", path)
        assert b"walrus" not in body and b"attic" not in body, path


def test_what_waits_for_her_is_shown_only_with_the_key(talked):
    _, port = talked
    assert b"walrus" in req(port, "GET", f"/index.md?k={KEY}")[1]
    status, body, _ = req(port, "GET", "/index.md")
    assert status == 403 and b"walrus" not in body


def test_what_is_playing_is_told_as_before():
    out = server.spoken_over_note("Sam", {"audio": "A book, \"X\", is paused."}, True)
    assert "A book" in out and out.rstrip("\n") == call_quick.audio_note("A book, \"X\", is paused.")[0]
    assert "Short sounds" in server.spoken_over_note("Sam", {"audio": "Short sounds, played just now: a."}, True)
    assert server.spoken_over_note("Sam", {"audio": "A book"}, False) == "" and call_quick.audio_note(None) == []
