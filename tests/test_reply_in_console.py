"""``send_message(recipient='self')`` in a turn that a message in the app began.

She is told to answer there with a command. A small model uses the tool it knows
instead, was told that there is nobody to reply to, and the person saw no answer."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch
from alice_speaking.tools.messaging import SELF_RECIPIENT
from tests.test_chat_principal_threads import _AT, _rows, _thread_surface
from tests.test_status_chat_trace import _MSG_AT, _setup, _surface


async def _turn(d, monkeypatch, path, *say, **more) -> None:
    async def run(_prompt, **_kw):
        for text in say:
            await d._send_message(SELF_RECIPIENT, text, **more)

    monkeypatch.setattr(d, "_run_turn", run)
    await _dispatch.handle_surface(d, SimpleNamespace(path=path))


@pytest.mark.asyncio
async def test_it_is_the_answer_in_the_main_chat(cfg, monkeypatch, tmp_path) -> None:
    d, status, _, sent = _setup(cfg, monkeypatch, tmp_path, on=False)
    page = tmp_path / "plan.txt"
    page.write_text("the plan")
    await _turn(d, monkeypatch, _surface(tmp_path), "You like oolong.", attachments=[str(page)])
    [row] = _rows(status / ".chat.jsonl")
    assert (row["from"], row["text"], row["kind"], row["in_reply_to"]) == ("alice", "You like oolong.", "reply", _MSG_AT)
    assert row["files"] == ["plan.txt"]
    assert sent == [] and d._current_turn_replied


@pytest.mark.asyncio
async def test_somebody_elses_thread_gets_theirs(cfg, monkeypatch, tmp_path) -> None:
    d, status, _, _ = _setup(cfg, monkeypatch, tmp_path, on=False)
    status.mkdir()
    await _turn(d, monkeypatch, _thread_surface(tmp_path), "hello katie")
    [row] = _rows(status / ".chat-katie.jsonl")
    assert (row["text"], row["kind"], row["in_reply_to"]) == ("hello katie", "reply", _AT)
    assert not (status / ".chat.jsonl").exists()


@pytest.mark.asyncio
async def test_a_thought_of_her_own_still_has_nobody_to_reply_to(cfg, monkeypatch, tmp_path) -> None:
    d, status, _, _ = _setup(cfg, monkeypatch, tmp_path, on=False)
    await _turn(d, monkeypatch, _surface(tmp_path), "in the chat")
    assert d._current_chat is None
    with pytest.raises(RuntimeError, match="no inbound channel"):
        await d._send_message(SELF_RECIPIENT, "x")
    assert len(_rows(status / ".chat.jsonl")) == 1


@pytest.mark.asyncio
async def test_that_no_answer_comes_is_said_once_for_a_message(cfg, monkeypatch, tmp_path) -> None:
    """A message that couldn't be answered is tried three times."""
    d, status, _, _ = _setup(cfg, monkeypatch, tmp_path, on=False)

    async def run(_prompt, **_kw):
        await d._notify_turn_aborted("I can't reach the model", owner_only=True)

    monkeypatch.setattr(d, "_run_turn", run)
    for _ in range(3):
        await _dispatch.handle_surface(d, SimpleNamespace(path=_surface(tmp_path)))
    assert len(_rows(status / ".chat.jsonl")) == 1
    later = _surface(tmp_path)
    later.write_text(later.read_text().replace(_MSG_AT, "2027-01-01T12:00:00-05:00"))
    await _dispatch.handle_surface(d, SimpleNamespace(path=later))
    assert len(_rows(status / ".chat.jsonl")) == 2
