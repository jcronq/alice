"""Threads, notes, histories and review pages of the status site: only with its key.
Everything said here is invented."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from status_site import review_items, server
from tests.test_status_site import KEY, req, site  # noqa: F401

SECRET = "the walrus sleeps in the attic"
READS = ["/api/threads", "/api/history?slug=ring", "/api/note?slug=ring", "/api/review?slug=ring", "/api/review?slug=shown"]


@pytest.fixture
def written(site, tmp_path):  # noqa: F811
    cfg, port = site
    (cfg.threads_dir / "ring.jsonl").write_text(json.dumps({"from": "jason", "text": SECRET}) + "\n")
    (cfg.status_dir / "notes").mkdir(exist_ok=True)
    (cfg.status_dir / "notes/ring.md").write_text(f"---\nkind: decide\nneeds: review\n---\n# Ring\n\n{SECRET}\n")
    (tmp_path / "a.txt").write_text("x")
    review_items.save(cfg.status_dir, "shown", {"title": "Look", "summary": f"In this story {SECRET}.", "ask": "Is it right?",
                                                "approve_does": "It stays.", "files": [{"path": str(tmp_path / "a.txt")}]}, new=True)
    return cfg, port


@pytest.mark.parametrize("path", [*READS, "/api/note?slug=nothing", "/api/history", "/api/review?slug=nothing"])
def test_nothing_without_the_key(written, path):
    _, port = written
    sep = "&" if "?" in path else "?"
    for method in ("GET", "HEAD"):
        for key in ("", "k=", "k=wrong", "k=%00", f"k={KEY[:-1]}", f"key={KEY}"):
            status, body, headers = req(port, method, path + sep + key)
            # The same for what is there and what isn't.
            assert (status, body) == (403, b"" if method == "HEAD" else b'{"error": "bad key"}')
            assert "ETag" not in headers
    for name, value in (("X-Status-Key", "wrong"), ("X-Status-Key", ""), ("Authorization", KEY)):
        assert req(port, "GET", path, headers={name: value})[0] == 403


@pytest.mark.parametrize("path", READS)
def test_with_the_key_in_the_address_or_a_header(written, path):
    _, port = written
    sep = "&" if "?" in path else "?"
    for status, body, _ in (req(port, "GET", f"{path}{sep}k={KEY}"), req(port, "GET", path, headers={"X-Status-Key": KEY})):
        assert status == 200 and SECRET.encode() in body


def test_a_site_without_a_key_gives_nothing(written):
    cfg, port = written
    cfg.key = ""
    assert [req(port, "GET", p)[0] for p in READS] == [403] * len(READS)


def test_the_health_check_needs_no_key_and_says_nothing(written):
    _, port = written
    assert req(port, "GET", "/api/health")[:2] == (200, b'{"ok": true}')
    compose = (Path(server.__file__).parents[2] / "sandbox/docker-compose.yml").read_text()
    asked = re.findall(r"127\.0\.0\.1:8095(/[^']*)'", compose)
    assert asked and not set(asked) & server.KEYED_READS
    assert all(req(port, "GET", p)[0] == 200 for p in asked)


def test_the_page_sends_it():
    page = (Path(server.__file__).parent / "static/index.html").read_text()
    calls = re.findall(r'fetch\("(/api/(?:threads|note|history|review)\b(?!-)[^;]*);', page)
    assert len(calls) == 2 and all("withKey(" in c for c in calls)
