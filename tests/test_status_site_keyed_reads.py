"""The status site gives nothing but its own code without its key.
Everything said here is invented."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from status_site import review_items, server
from tests.test_status_site import KEY, req, site  # noqa: F401

SECRET = "the walrus sleeps in the attic"
READS = ["/api/threads", "/api/history?slug=ring", "/api/note?slug=ring", "/api/review?slug=ring", "/api/review?slug=shown",
         "/api/chat", "/index.md", "/plans.md", "/api/surfaces"]
MORE = ["/bugs.md", "/resources.md", "/pages.json", "/api/pages", "/api/item-state", "/api/effort", "/api/item-timeline/ring", "/api/reviews",
        "/api/pipeline-history?item=x", "/api/waiting-order", "/api/presence/status", "/api/chat/voice-modes", "/assets/x.png"]
OPEN = ["/", "/index.html", "/marked.min.js", "/chat-ux.js", "/design-tokens.css", "/history/x", "/shared/alice-chat/alice-chat.js"]


@pytest.fixture
def written(site, tmp_path):  # noqa: F811
    cfg, port = site
    (cfg.threads_dir / "ring.jsonl").write_text(json.dumps({"from": "jason", "text": SECRET}) + "\n")
    (cfg.status_dir / "notes").mkdir(exist_ok=True)
    (cfg.status_dir / "notes/ring.md").write_text(f"---\nkind: decide\nneeds: review\n---\n# Ring\n\n{SECRET}\n")
    (tmp_path / "a.txt").write_text("x")
    review_items.save(cfg.status_dir, "shown", {"title": "Look", "summary": f"In this story {SECRET}.", "ask": "Is it right?",
                                                "approve_does": "It stays.", "files": [{"path": str(tmp_path / "a.txt")}]}, new=True)
    (cfg.chat_log).write_text(json.dumps({"from": "jason", "at": "2026-12-20T12:00:00-0500", "text": SECRET}) + "\n")
    (cfg.status_dir / "plans.md").write_text(SECRET)
    (cfg.status_dir / "asks.jsonl").write_text(json.dumps({"id": "ask-1", "text": SECRET, "created": "2026-12-20T12:00:00Z"}) + "\n")
    cfg.surface_dir.mkdir(exist_ok=True)
    (cfg.surface_dir / f"2026-12-20-120000-{SECRET.replace(' ', '-')}.md").write_text("---\ntype: x\n---\nx\n")
    (cfg.status_dir / "assets").mkdir(exist_ok=True)
    (cfg.status_dir / "assets/x.png").write_bytes(b"x")
    return cfg, port


@pytest.mark.parametrize("path", [*READS, *MORE, "/api/note?slug=nothing", "/api/history", "/api/review?slug=nothing",
                                  "/nothing.md", "/what/nobody/has/thought/of", "/index.html/../index.md", "//index.md"])
def test_nothing_without_the_key(written, path):
    _, port = written
    sep = "&" if "?" in path else "?"
    for method in ("GET", "HEAD"):
        for key in ("", "k=", "k=wrong", "k=%00", f"k={KEY[:-1]}", f"key={KEY}"):
            status, body, headers = req(port, method, path + sep + key, headers={"X-Status-Key": ""})
            # The same for what is there and what isn't.
            assert (status, body) == (403, b"" if method == "HEAD" else b'{"error": "bad key"}')
            assert "ETag" not in headers
    for name, value in (("X-Status-Key", "wrong"), ("X-Status-Key", ""), ("Authorization", KEY)):
        assert req(port, "GET", path, headers={"X-Status-Key": "", name: value})[0] == 403


@pytest.mark.parametrize("path", READS)
def test_with_the_key_in_the_address_or_a_header(written, path):
    _, port = written
    sep = "&" if "?" in path else "?"
    for status, body, _ in (req(port, "GET", f"{path}{sep}k={KEY}", headers={"X-Status-Key": ""}),
                            req(port, "GET", path, headers={"X-Status-Key": KEY})):
        assert status == 200 and SECRET.encode() in body.replace(b"-", b" ")


def test_a_site_without_a_key_gives_nothing(written):
    cfg, port = written
    cfg.key = ""
    assert {req(port, "GET", p, headers={"X-Status-Key": ""})[0] for p in READS + MORE} == {403}


def test_the_health_check_needs_no_key_and_says_nothing(written):
    _, port = written
    assert req(port, "GET", "/api/health", headers={"X-Status-Key": ""})[:2] == (200, b'{"ok": true}')
    compose = (Path(server.__file__).parents[2] / "sandbox/docker-compose.yml").read_text()
    asked = re.findall(r"127\.0\.0\.1:8095(/[^']*)'", compose)
    assert asked and all(req(port, "GET", p, headers={"X-Status-Key": ""})[0] == 200 for p in asked)


def test_the_pages_code_needs_none_and_has_nobodys_words(written):
    """Without it a browser couldn't take the key from the link it is given."""
    _, port = written
    for p in OPEN:
        status, body, _ = req(port, "GET", p, headers={"X-Status-Key": ""})
        assert status == 200 and SECRET.encode() not in body, p


def test_the_page_sends_it():
    page = (Path(server.__file__).parent / "static/index.html").read_text()
    calls = re.findall(r'\bfetch\((.{0,160})', page, re.S)
    reads = [c for c in calls if 'method: "POST"' not in c]
    assert len(calls) > 15 and len(reads) >= 8
    assert [c for c in reads if "withKey(" not in c and "?k=" not in c] == []
