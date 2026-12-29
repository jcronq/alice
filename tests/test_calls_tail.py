"""What the quick one knows of what was said before the call. Everything said here is invented."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

pytest.importorskip("numpy")

from alice_speaking.domain.turn_log import TurnLog, new_turn  # noqa: E402
from tests.test_calls_private import SAM, alone, enrolled_sam, house, run, text, until  # noqa: E402,F401
from backend.calls import private, tail  # noqa: E402

NOW = time.time()
OTHER = "+15550100077"


def iso(ago, zone="-0500"):
    t = datetime.fromtimestamp(NOW - ago, timezone.utc if zone == "Z" else tail.HOME)
    return t.strftime("%Y-%m-%dT%H:%M:%S") + ("Z" if zone == "Z" else t.strftime("%z") if zone != "+colon" else
                                              t.strftime("%z")[:3] + ":" + t.strftime("%z")[3:])


@pytest.fixture
def logs(tmp_path):
    def write(rows, turns=()):
        chat, log = tmp_path / "chat.jsonl", tmp_path / "turns.jsonl"
        chat.write_text("".join(json.dumps(r) + "\n" for r in rows) + "{broken\n")
        log.write_text("".join(json.dumps(t) + "\n" for t in turns))
        return lambda before=NOW, **kw: tail.tail(chat, log, [SAM], "Sam", before=before, **kw)
    return write


def test_chat_signal_and_calls_in_one_order(logs):
    of = logs([
        {"from": "sam", "at": iso(300), "text": "Is the shed\nopen?"},
        {"from": "alice", "at": iso(290, "Z"), "text": "It is.", "kind": "reply"},
        {"from": "sam", "at": iso(100, "+colon"), "text": "And the garage?", "voice_mode": "call"},
        {"from": "alice", "at": iso(95), "text": "Closed.", "by": "quick"},
    ], [{"ts": NOW - 200, "sender_number": SAM, "channel": "direct", "inbound": "Buy milk", "outbound": "On the list."}])
    assert [x.split(" ", 1)[1].replace("yesterday ", "") for x in of().splitlines()] == [
        "Sam: Is the shed open?", "you: It is.", "Sam: Buy milk", "you: On the list.", "Sam: And the garage?", "you: Closed."]


def test_what_is_left_out(logs):
    turn = {"ts": NOW - 50, "sender_number": SAM, "channel": "direct", "inbound": "yes", "outbound": None}
    of = logs([
        {"from": "alice", "at": iso(300), "text": "…", "kind": "reply"},
        {"from": "alice", "at": iso(290), "text": private.SAID, "kind": "reply"},
        {"from": "alice", "at": iso(280), "text": "Worker: tests are green", "kind": "status"},
        {"from": "alice", "at": iso(270), "text": "anna@example.org", "kind": "status", "written": True},
        {"from": "sam", "at": iso(3 * 86400), "text": "days ago"},
        {"from": "sam", "at": iso(5), "text": "on this call", "voice_mode": "call"},
        {"from": "alice", "at": iso(4), "text": "on this call, too", "by": "quick"},
        {"from": "sam", "at": iso(3), "text": "typed meanwhile"},
    ], [turn, {**turn, "channel": "group", "inbound": "in the group"}, {**turn, "channel": None, "inbound": "from before"},
        {**turn, "sender_number": OTHER, "inbound": "a secret of Kate's"}])
    assert [x.split(": ", 1)[1] for x in of(before=NOW - 10).splitlines()] == ["anna@example.org", "yes", "typed meanwhile"]


def test_it_has_a_fixed_size_and_the_newest_stay(logs):
    of = logs([{"from": "sam", "at": iso(1000 - i), "text": f"number {i} " + "word " * (400 if i == 98 else 10)} for i in range(100)])
    got = of(most=1500)
    assert len(got) <= 1500 and "number 99 " in got and "number 98 " in got and "number 80 " not in got
    assert max(map(len, got.splitlines())) < tail.ONE + 40
    assert tail.tail(None, None, [SAM], "Sam", before=NOW) == ""


def test_the_daemon_says_which_turns_were_direct(tmp_path):
    log = TurnLog(tmp_path / "t.jsonl")
    for channel in ("direct", "group", None):
        log.append(new_turn(SAM, "Sam", f"was {channel}", "ok", channel=channel))
    got = tail.tail(None, tmp_path / "t.jsonl", [SAM], "Sam", before=time.time())
    assert "was direct" in got and "group" not in got and "None" not in got


def test_she_knows_it_from_the_first_word_and_only_in_private(house):
    async def lately(who, before):
        assert who.id == "sam" and abs(before - time.time()) < 60
        return "12:00 Sam: The marzipan is behind the lighthouse.", "- Paint the shed"

    async def go():
        d = alone(house, "Behind the picture.", "Hm.", "Yes.")
        d.lately = lately
        async with d:
            await d.says_("Where did I say it is?", speaker="sam")
            await d.quiet()
            system = d.asked[-1][1]
            assert "marzipan" in system and "Paint the shed" in system and "a slower part" in system
            await d.says_("Hi Eddie.", speaker="sam")
            await d.quiet()
            system = d.asked[-1][1]
            assert "marzipan" not in system and "shed" not in system and "WHAT YOU TWO" not in system
            assert "a slower part" in system                     # how she works, anybody may know
            assert (await text(d, "private")).reacted == ["👍"]
            await d.says_("Where was it again?", speaker="sam")
            await d.quiet()
            assert "marzipan" in d.asked[-1][1]

    run(go())


def test_a_call_that_is_never_private_reads_nothing(house):
    from tests.test_calls_quick import Duo

    async def lately(*_a):
        raise AssertionError("read")

    async def go():
        d = Duo(house, "Fine.")
        d.lately = lately
        async with d:
            await d.says_("How are you?")
            await d.quiet()
            assert "WHAT YOU TWO" not in d.asked[-1][1] and not d.call.duo.tail

    run(go())
