"""Unresolved surfaces: reply_expected / errored turns requeue (bounded),
cap exhaustion archives loudly, plain surfaces archive as before.

Design: cortex-memory/research/2026-12-22-status-chat-auto-archive-requeue-design.md
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from alice_speaking._dispatch import handle_surface
from alice_speaking.internal.surfaces import MAX_SURFACE_RETRIES, SurfaceWatcher


class _Events:
    def __init__(self) -> None:
        self.emitted: list = []

    def emit(self, name, **kw):
        self.emitted.append((name, kw))

    def names(self):
        return [n for n, _ in self.emitted]


def _ctx(watcher, *, fail=False, resolve=False):
    async def run_turn(prompt, turn_id, outbound_recipient, **kw):
        if resolve:
            # Model called resolve_surface: file moved out of the inbox.
            for p in watcher.surface_dir.glob("*.md"):
                p.unlink()
        if fail:
            raise RuntimeError("kernel crashed")

    return SimpleNamespace(
        events=_Events(),
        _current_turn_kind=None,
        turn_runner=SimpleNamespace(chat_status=None, chat_trace=None),
        _run_turn=run_turn,
        _surface_watcher=watcher,
    )


def _seed(tmp_path, *, reply_expected: bool):
    watcher = SurfaceWatcher(tmp_path)
    watcher.surface_dir.mkdir(parents=True)
    path = watcher.surface_dir / "2026-12-21-203056-artistic-map.md"
    path.write_text(
        "---\npriority: action\ntype: insight\n"
        f"reply_expected: {'true' if reply_expected else 'false'}\n"
        "---\n\n# please draw the artistic map\n"
    )
    return watcher, path


def _run(ctx, path):
    asyncio.run(handle_surface(ctx, SimpleNamespace(path=path)))


def _handled(watcher):
    return list(watcher.handled_dir.glob("*/*.md"))


def test_reply_expected_unresolved_is_requeued(tmp_path):
    watcher, path = _seed(tmp_path, reply_expected=True)
    ctx = _ctx(watcher)
    _run(ctx, path)
    assert path.is_file(), "stays in inner/surface/ for the next poll"
    assert "retry_count: 1" in path.read_text()
    assert "please draw the artistic map" in path.read_text()
    assert _handled(watcher) == []
    assert "surface_requeued" in ctx.events.names()
    # No stray tmp file the poll could pick up.
    assert sorted(p.name for p in watcher.surface_dir.iterdir()) == [path.name]


def test_errored_turn_is_requeued_even_without_reply_expected(tmp_path):
    watcher, path = _seed(tmp_path, reply_expected=False)
    ctx = _ctx(watcher, fail=True)
    _run(ctx, path)
    assert path.is_file()
    assert "retry_count: 1" in path.read_text()
    assert _handled(watcher) == []
    end = dict(ctx.events.emitted)["surface_turn_end"]
    assert end["error"].startswith("RuntimeError")


def test_cap_exhausted_archives_and_emits_fault(tmp_path):
    watcher, path = _seed(tmp_path, reply_expected=True)
    for attempt in range(MAX_SURFACE_RETRIES):
        _run(_ctx(watcher, fail=True), path)
        assert path.is_file()
        assert f"retry_count: {attempt + 1}" in path.read_text()
    ctx = _ctx(watcher, fail=True)
    _run(ctx, path)
    assert not path.is_file()
    (archived,) = _handled(watcher)
    assert "dropped-after-retries" in archived.read_text()
    dropped = dict(ctx.events.emitted)["surface_dropped"]
    assert dropped["surface_id"] == path.name
    assert dropped["retries"] == MAX_SURFACE_RETRIES


def test_plain_surface_unresolved_archives_as_before(tmp_path):
    watcher, path = _seed(tmp_path, reply_expected=False)
    ctx = _ctx(watcher)
    _run(ctx, path)
    assert not path.is_file()
    (archived,) = _handled(watcher)
    assert "agent did not call resolve_surface" in archived.read_text()
    assert "retry_count" not in archived.read_text()
    assert "surface_requeued" not in ctx.events.names()
    assert "surface_dropped" not in ctx.events.names()


def test_resolved_surface_untouched(tmp_path):
    watcher, path = _seed(tmp_path, reply_expected=True)
    ctx = _ctx(watcher, resolve=True)
    _run(ctx, path)
    assert not path.is_file()
    assert _handled(watcher) == []
    assert "surface_requeued" not in ctx.events.names()


def test_requeued_file_not_eaten_by_id_dedup(tmp_path):
    """The intake id-dedup log already holds this filename from its first
    dispatch; re-polling the same file must not archive it as a
    deferred-pending-prior duplicate of itself."""
    watcher, path = _seed(tmp_path, reply_expected=True)
    assert watcher._suppress_as_id_duplicate(path) is False  # first dispatch
    _run(_ctx(watcher), path)  # requeued
    assert watcher._suppress_as_id_duplicate(path) is False
    assert path.is_file()


def _chat_message(tmp_path, error, *, thread=""):
    """A message on the Chat tab whose turns all fail with ``error``; what the chat shows then."""
    watcher = SurfaceWatcher(tmp_path)
    watcher.surface_dir.mkdir(parents=True)
    path = watcher.surface_dir / "2026-12-30T15-52-02-status-chat.md"
    path.write_text("---\npriority: action\ntype: status-chat\nreply_expected: true\n" + thread
                    + "message_at: 2026-12-30T15:52:02-0500\n---\n\n# Robin sent a message\n\nHello\n")

    async def run_turn(*a, **kw):
        raise RuntimeError(error)

    for _ in range(MAX_SURFACE_RETRIES + 1):
        ctx = _ctx(watcher)
        ctx._run_turn = run_turn
        ctx.turn_runner = SimpleNamespace(
            chat_status=None, chat_trace=None, chat_status_dir=tmp_path,
            begin_chat_status=lambda *a: None, end_chat_status=lambda *a: None,
            begin_thread_turn=lambda *a, **k: None, end_thread_turn=lambda *a: None)
        assert not (tmp_path / ".chat.jsonl").exists(), "only when she has given up"
        _run(ctx, path)
    assert "surface_dropped" in ctx.events.names()
    log = tmp_path / ".chat.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_a_refused_key_is_said_in_the_chat(tmp_path):
    [row] = _chat_message(tmp_path, "claude error: authentication_failed")
    assert row["from"] == "alice" and row["kind"] == "reply" and "Credentials" in row["text"]
    assert row["in_reply_to"] == "2026-12-30T15:52:02-0500"


def test_other_errors_say_nothing_about_the_key(tmp_path):
    assert _chat_message(tmp_path, "kernel crashed") == []


def test_a_refused_key_is_not_posted_for_somebody_elses_thread(tmp_path):
    assert _chat_message(tmp_path, "claude error: authentication_failed", thread="chat_thread: mike\n") == []
