"""A thumbs up when Alice has nothing to say back on Signal.

Fakes only: no model, no real Signal, fictional people and numbers.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import tempfile
import time
import types
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking import calls as calls_module
from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group as sg
from alice_speaking import signal_outbound, silent_ack
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import (
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)
from alice_speaking.infra.signal_rpc import SignalEnvelope, _parse_envelope
from alice_speaking.missed_reply import FALLBACK_REPLY_GENERIC, FALLBACK_REPLY_GRANDPARENT
from alice_speaking.missed_reply_recovery import has_logged_shell_send
from alice_speaking.signal_group import HistoryEntry
from alice_speaking.tools import messaging
from alice_speaking.tools.messaging import SELF_RECIPIENT
from alice_speaking.transports.base import ChannelRef, OutboundMessage
from alice_speaking.transports.signal import SignalEvent, SignalTransport
from tests.test_signal_calls import ANSWERED, MISSED, RINGING, Bridge

GID = "ZXhhbXBsZS1ncm91cC1pZC1mb3ItdGVzdHM="
GROUP = f"group:{GID}"
ACCOUNT = "+15555550110"
OWNER = "+15555550100"
CASEY = "+15555550120"
ROBIN = "+15555550121"
UP = "👍"
FALLBACKS = (FALLBACK_REPLY_GENERIC, FALLBACK_REPLY_GRANDPARENT)


@pytest.fixture(autouse=True)
def _daytime(monkeypatch):
    monkeypatch.setattr(sg, "in_group_quiet_hours", lambda now=None: False)


class FakeSignal:
    account = ACCOUNT

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str, int, str]] = []
        self.fail_reactions = False

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))

    async def send_reaction(self, *, recipient, target_author, target_timestamp, emoji):
        if self.fail_reactions:
            raise RuntimeError("signal is down")
        self.reactions.append((recipient, target_author, target_timestamp, emoji))

    def shown(self, ts: int) -> str | None:
        """The reaction visible on a message: Signal keeps only the last."""
        return next((e for _r, _a, t, e in reversed(self.reactions) if t == ts), None)

    async def start_typing(self, recipient):
        pass

    async def stop_typing(self, recipient):
        pass

    async def aclose(self):
        pass


def _daemon(cfg, monkeypatch) -> SpeakingDaemon:
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: FakeSignal())
    cfg.signal_groups = (GID,)
    d = SpeakingDaemon(cfg)
    d.address_book = AddressBook(
        [
            PrincipalRecord(
                id="owner",
                display_name="Owner",
                channels=[PrincipalChannel("signal", OWNER, preferred=True)],
            )
        ]
    )
    d._personae = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Owner"),
        agent=types.SimpleNamespace(name="Alice"),
    )
    return d


def _tool(name: str, **args: Any) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id="t1", name=name, input=args)], model="claude-test"
    )


def _model(monkeypatch, *steps: Any, is_error: bool = False) -> None:
    """Fake model run: messages are streamed, coroutines functions awaited."""

    async def fake_query(*, prompt, options):
        for step in steps:
            if callable(step):
                await step()
            else:
                yield step
        yield AssistantMessage(
            content=[TextBlock(text="Nothing to add.")], model="claude-test"
        )
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=is_error,
            num_turns=1,
            session_id="s",
            usage={"input_tokens": 1},
            result=None,
        )

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))


def _dm(body: str = "sounds good", ts: int = 10) -> SignalEvent:
    return SignalEvent(
        envelope=SignalEnvelope(timestamp=ts, source=OWNER, body=body), sender_name="Owner"
    )


def _group_ev(source=CASEY, name="Casey", ts=20, **kw) -> SignalEvent:
    return SignalEvent(
        envelope=SignalEnvelope(timestamp=ts, source=source, body="thanks Alice", group_id=GID),
        sender_name=name,
        **kw,
    )


def _handle(d: SpeakingDaemon, *batch: SignalEvent) -> list[str]:
    asyncio.run(
        _dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), list(batch))
    )
    return _kinds(d)


def _kinds(d: SpeakingDaemon) -> list[str]:
    return [
        json.loads(x)["event"]
        for x in d.cfg.event_log_path.read_text().splitlines()
        if x.strip()
    ]


# ---------------------------------------------------------------- turns: DMs


def test_dm_silent_turn_ends_on_a_thumbs_up_and_is_not_a_missed_reply(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(d, _dm(ts=10))
    assert [r[3] for r in d.signal.reactions] == ["👀", UP]
    assert d.signal.reactions[-1] == (OWNER, OWNER, 10, UP)
    assert d.signal.sent == []
    assert "silent_turn" in kinds and "signal_silent_ack" in kinds
    assert "missed_reply" not in kinds and "fallback_reply_sent" not in kinds
    assert not list((cfg.mind_dir / "inner" / "surface").glob("*missed-reply*"))


def test_dm_batch_puts_the_thumbs_up_on_the_last_message_only(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(d, _dm("ok", 10), _dm("thanks", 11))
    assert d.signal.shown(10) == "👀"
    assert d.signal.shown(11) == UP


def test_dm_follow_up_read_mid_turn_gets_the_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)

    async def follow_up():
        late = _dm("never mind, all good", 15)
        d._mid_turn_delivered(f"signal:{OWNER}", [("x", late, "e1")], "inbox")
        await asyncio.sleep(0.01)

    _model(monkeypatch, follow_up)
    _handle(d, _dm(ts=10))
    assert d.signal.shown(15) == UP
    assert d.signal.shown(10) == "👀"


def test_reply_keeps_the_check_mark(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, lambda: d._send_message(SELF_RECIPIENT, "on it"))
    _handle(d, _dm(ts=10))
    assert [r[3] for r in d.signal.reactions] == ["👀", "✅"]


def test_quiet_hours_do_not_hold_back_a_dm_thumbs_up(cfg, monkeypatch):
    monkeypatch.setattr(_dispatch_module, "is_quiet_hours", lambda *_a, **_k: True)
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(d, _dm(ts=10))
    assert d.signal.shown(10) == UP


# --------------------------------------------- questions left unanswered


def _missed(d: SpeakingDaemon, kinds: list[str]) -> bool:
    """One apology and one fault report, and no thumbs up; or none of it."""
    apologies = [t for _, t in d.signal.sent if t in FALLBACKS]
    faults = list((d.cfg.mind_dir / "inner" / "surface").glob("*missed-reply*"))
    assert len(apologies) == len(faults) == kinds.count("fallback_reply_sent")
    assert kinds.count("missed_reply") == len(apologies) <= 1
    if apologies:
        assert "silent_turn" not in kinds
        assert UP not in [r[3] for r in d.signal.reactions]
    return bool(apologies)


@pytest.mark.parametrize(
    "body",
    [
        "what time is dinner?",
        "Please turn the porch light off",
        "can you check on the oven",
        "have you seen https://example.org/news?",
    ],
)
def test_dm_question_answered_only_as_plain_text_is_a_missed_reply(cfg, monkeypatch, body):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    assert _missed(d, _handle(d, _dm(body, 10)))


@pytest.mark.parametrize(
    "body",
    [
        "thanks!",
        "we got home safe",
        "lovely day here",
        "",
        "https://example.org/watch?v=abc",
        "this one: https://example.org/watch?v=abc&t=1 made me laugh",
    ],
)
def test_dm_statement_still_gets_a_thumbs_up(cfg, monkeypatch, body):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    assert not _missed(d, _handle(d, _dm(body, 10)))
    assert d.signal.shown(10) == UP


def test_dm_batch_with_a_question_gets_one_apology(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(d, _dm("is it open?", 10), _dm("and until when?", 11), _dm("thanks", 12))
    assert _missed(d, kinds)


def test_the_question_does_not_carry_over_to_the_next_turn(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    assert _missed(d, _handle(d, _dm("is it open?", 10)))
    kinds = _handle(d, _dm("never mind, found it", 11))
    assert kinds.count("fallback_reply_sent") == 1
    assert d.signal.shown(11) == UP


def test_the_fault_report_turn_does_not_apologise_again(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(d, _dm("is it open?", 10))
    d._current_turn_kind = "surface"
    asyncio.run(d._run_turn("look into it", turn_id="t2", outbound_recipient=None))
    assert _kinds(d).count("fallback_reply_sent") == 1
    assert len(d.signal.sent) == 1


def _read_mid_turn(d: SpeakingDaemon, body: str, ts: int):
    async def step():
        d._mid_turn_delivered(f"signal:{OWNER}", [("x", _dm(body, ts), "e1")], "inbox")
        await asyncio.sleep(0.01)

    return step


def test_question_read_mid_turn_counts(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, _read_mid_turn(d, "is it open?", 15))
    assert _missed(d, _handle(d, _dm("hello", 10)))


@pytest.mark.parametrize("question_first", [True, False])
def test_answer_sent_mid_turn_is_not_a_missed_reply(cfg, monkeypatch, question_first):
    d = _daemon(cfg, monkeypatch)
    steps = [lambda: d._send_message(SELF_RECIPIENT, "till nine")]
    if not question_first:
        steps.insert(0, _read_mid_turn(d, "is it open?", 15))
    _model(monkeypatch, *steps)
    kinds = _handle(d, _dm("is it open?" if question_first else "hello", 10))
    assert not _missed(d, kinds)
    assert [t for _, t in d.signal.sent] == ["till nine"]
    assert d.signal.shown(10) == "✅"


def test_own_reaction_answers_a_question(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, lambda: d._react("❤️"))
    assert not _missed(d, _handle(d, _dm("do you like it?", 10)))
    assert [r[3] for r in d.signal.reactions] == ["👀", "❤️"]


def test_question_read_after_her_reaction_is_still_open(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, lambda: d._react("❤️"), _read_mid_turn(d, "is it open?", 15))
    assert _missed(d, _handle(d, _dm("we got home safe", 10)))


def test_reaction_that_never_arrived_does_not_answer_a_question(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)

    async def react():
        d.signal.fail_reactions = True
        with pytest.raises(RuntimeError):
            await d._react("❤️")
        d.signal.fail_reactions = False

    _model(monkeypatch, react)
    assert _missed(d, _handle(d, _dm("do you like it?", 10)))


@pytest.mark.parametrize("shell", ["Bash", "bash"])  # Claude Code, pi
def test_question_answered_by_curl_gets_no_apology(cfg, monkeypatch, shell):
    d = _daemon(cfg, monkeypatch)
    cmd = (
        "curl http://127.0.0.1:8080/api/v1/rpc -d "
        f'\'{{"method":"send","params":{{"recipients":["{OWNER}"]}}}}\''
    )
    _model(monkeypatch, _tool(shell, command=cmd))
    kinds = _handle(d, _dm("is it open?", 10))
    assert "guardrail_suppressed" in kinds
    assert d.signal.sent == []


@pytest.mark.parametrize(
    "command, rpc_id, to, answered",
    [
        ('notify owner "till nine"', "notify", OWNER, True),
        ('notify casey "till nine"', "notify", CASEY, False),
        ("ls", "notify", OWNER, False),  # somebody else's notify
        ('notify owner "till nine"', "ha-alert", OWNER, False),  # only an alert got out
    ],
)
def test_question_answered_with_notify_gets_no_apology(
    cfg, monkeypatch, tmp_path, command, rpc_id, to, answered
):
    log = tmp_path / "outbound.jsonl"
    monkeypatch.setattr(signal_outbound, "DEFAULT_LOG_PATH", log)
    d = _daemon(cfg, monkeypatch)

    async def deliver():
        request = {
            "method": "send",
            "id": rpc_id,
            "params": {"recipients": [to], "message": "till nine"},
        }
        response = {"id": rpc_id, "result": {}}
        signal_outbound.append_records(
            signal_outbound.records_from_rpc(request, response), log
        )

    _model(monkeypatch, _tool("Bash", command=command), deliver)
    kinds = _handle(d, _dm("is it open?", 10))
    assert ("guardrail_suppressed" in kinds) is answered
    assert ("fallback_reply_sent" in kinds) is not answered


def test_notify_sent_before_the_turn_is_not_an_answer(tmp_path):
    log = tmp_path / "outbound.jsonl"
    request = {"method": "send", "id": "notify", "params": {"recipients": [OWNER]}}
    records = signal_outbound.records_from_rpc(request, {"id": "notify", "result": {}})
    signal_outbound.append_records(records, log)
    calls = [{"name": "Bash", "input": {"command": "notify owner hi"}}]
    now_ms = int(time.time() * 1000)

    def hit(since_ms):
        return has_logged_shell_send(
            calls, recipient=OWNER, since_ms=since_ms, outbound_log_path=log
        )

    assert hit(now_ms - 5_000) is not None
    assert hit(now_ms + 5_000) is None


def _group_says(body: str, ts: int = 20, **kw) -> SignalEvent:
    ev = _group_ev(ts=ts, **kw)
    ev.envelope.body = body
    return ev


def test_group_question_to_her_is_logged_but_never_apologised_for(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(d, _group_says("Alice, is it open?", addressed_by="name"))
    assert "missed_reply" in kinds and "signal_group_no_reply" in kinds
    assert "silent_turn" not in kinds and "fallback_reply_sent" not in kinds
    assert d.signal.reactions == [] and d.signal.sent == []


def test_group_question_to_the_room_may_be_left_alone(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(
        d,
        _group_says("thanks Alice", 20, addressed_by="name"),
        _group_says("Robin, are you coming?", 21),
    )
    assert "missed_reply" not in kinds
    assert d.signal.reactions == [(GROUP, CASEY, 20, UP)]


def test_group_question_answered_with_her_own_reaction(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, lambda: d._react("❤️"))
    kinds = _handle(d, _group_says("Alice, do you like it?", addressed_by="name"))
    assert "missed_reply" not in kinds
    assert d.signal.reactions == [(GROUP, CASEY, 20, "❤️")]


# ------------------------------------------------- turns that went wrong


def test_failed_send_is_still_a_missed_reply(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, _tool("mcp__alice__send_message", recipient="self", message="hi"))
    kinds = _handle(d, _dm(ts=10))
    assert "missed_reply" in kinds and "fallback_reply_sent" in kinds
    assert UP not in [r[3] for r in d.signal.reactions]


@pytest.fixture
def calls_folder():
    folder = pathlib.Path(tempfile.mkdtemp(prefix="calls-", dir="/tmp"))      # a socket's path must be short
    yield folder / "calls"
    shutil.rmtree(folder, ignore_errors=True)


def _asked_to_call(cfg, monkeypatch, folder, whom, *console, then=None, is_error=False, body="Can you call me?"):
    """The owner writes ``body``, and in her turn she rings ``whom``. ``console``: what it answers."""
    d = _daemon(cfg, monkeypatch)
    d.address_book = AddressBook([
        PrincipalRecord(id=pid, display_name=name, channels=[PrincipalChannel("signal", number)])
        for pid, name, number in (("owner", "Owner", OWNER), ("casey", "Casey", CASEY))])
    d._calls = calls_module.Calls(
        folder=folder, book=d.address_book, owner_id="owner", on_no_answer=lambda _n: None,
        speaking={"calls": {"enabled": True, "allow": ["owner", "casey"], "quiet_hours": {"start": "00:00", "end": "00:00"}}})
    got = []

    async def ring():
        got.append((await d._place_call(whom, "Hello, it's Alice.", False))[0])

    _model(monkeypatch, ring, *([then(d)] if then else []), is_error=is_error)

    async def go():
        async with Bridge(folder, *console):
            await _dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), [_dm(body)])
            await asyncio.gather(*d._calls._tasks)

    asyncio.run(go())
    return d, got


@pytest.mark.parametrize("body", ["Can you call me?", "Call me"])
@pytest.mark.parametrize("answer", [ANSWERED, MISSED])
def test_ringing_whoever_asked_is_the_answer(cfg, monkeypatch, calls_folder, body, answer):
    d, got = _asked_to_call(cfg, monkeypatch, calls_folder, "owner", RINGING, answer, body=body)
    kinds = _kinds(d)
    assert got == [True] and not {"missed_reply", "silent_turn", "fallback_reply_sent", "signal_ack"} & set(kinds)
    assert d.signal.sent == [] and not list((cfg.mind_dir / "inner" / "surface").glob("*fault*"))
    assert d.signal.shown(10) == "✅" and UP not in [r[3] for r in d.signal.reactions]


@pytest.mark.parametrize("whom, console", [
    ("owner", [{"ok": False, "error": "busy"}]), ("owner", [{"ok": False, "error": "failed"}]),
    ("nobody", [RINGING, ANSWERED]), ("casey", [RINGING, ANSWERED])])
def test_a_call_that_failed_or_went_to_somebody_else_is_no_answer(cfg, monkeypatch, calls_folder, whom, console):
    d, got = _asked_to_call(cfg, monkeypatch, calls_folder, whom, *console)
    assert got == [whom == "casey"]
    assert {"missed_reply", "fallback_reply_sent"} <= set(_kinds(d)) and len(d.signal.sent) == 1


def test_ringing_counts_even_if_the_turn_breaks_off_after_it(cfg, monkeypatch, calls_folder):
    def cut_off(d):
        async def drop():
            d.turn_runner._bridge_interrupt.append("Stream closed")
        return drop

    monkeypatch.setattr("alice_speaking.turn_runner._write_watchdog_sentinel", lambda *_a: None)
    d, _ = _asked_to_call(cfg, monkeypatch, calls_folder, "owner", RINGING, ANSWERED, then=cut_off)
    assert "missed_reply" not in _kinds(d) and d.signal.sent == []


def test_what_is_asked_after_she_rang_is_still_open(cfg, monkeypatch, calls_folder):
    d, _ = _asked_to_call(cfg, monkeypatch, calls_folder, "owner", RINGING, ANSWERED,
                          then=lambda d: _read_mid_turn(d, "And did the parcel come?", 11))
    assert "missed_reply" in _kinds(d) and len(d.signal.sent) == 1


def test_a_call_does_not_answer_the_next_message(cfg, monkeypatch, calls_folder):
    d, _ = _asked_to_call(cfg, monkeypatch, calls_folder, "owner", RINGING, ANSWERED)
    _model(monkeypatch)
    assert "missed_reply" in _handle(d, _dm("Did the parcel come?", ts=12))


def test_curl_reply_is_not_silence(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    cmd = (
        "curl http://127.0.0.1:8080/api/v1/rpc -d "
        f'\'{{"method":"send","params":{{"recipients":["{OWNER}"]}}}}\''
    )
    _model(monkeypatch, _tool("Bash", command=cmd))
    kinds = _handle(d, _dm(ts=10))
    assert "guardrail_suppressed" in kinds
    assert d.signal.shown(10) == "✅"


def test_crashed_turn_gets_no_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, is_error=True)
    _handle(d, _dm(ts=10))
    assert d.signal.shown(10) == "❌"
    assert "Your message arrived, but I couldn't answer" in d.signal.sent[0][1]


@pytest.mark.parametrize("group", [False, True])
def test_timed_out_turn_gets_no_thumbs_up(cfg, monkeypatch, group):
    d = _daemon(cfg, monkeypatch)

    async def time_out():
        raise asyncio.TimeoutError

    _model(monkeypatch, time_out)
    ev = _group_ev(addressed_by="name") if group else _dm(ts=10)
    kinds = _handle(d, ev)
    assert "timeout" in kinds and "missed_reply" in kinds
    assert UP not in [r[3] for r in d.signal.reactions]
    # The DM keeps its apology; a group never gets one.
    assert ("fallback_reply_sent" in kinds) is (not group)


def test_dropped_tool_bridge_counts_as_cut_off(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    monkeypatch.setattr("alice_speaking.turn_runner._write_watchdog_sentinel", lambda *_a: None)

    async def drop():
        d.turn_runner._bridge_interrupt.append("Stream closed")

    _model(monkeypatch, drop)
    assert "missed_reply" in _handle(d, _dm(ts=10))
    assert UP not in [r[3] for r in d.signal.reactions]


def test_cancelled_turn_gets_no_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError

    d._run_turn = cancelled  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        _handle(d, _dm(ts=10))
    assert UP not in [r[3] for r in d.signal.reactions]


def test_emergency_and_other_turns_still_log_a_missed_reply(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    d._current_turn_kind = "emergency"
    asyncio.run(d._run_turn("p", turn_id="t", outbound_recipient=OWNER))
    assert "missed_reply" in _kinds(d) and "silent_turn" not in _kinds(d)


# -------------------------------------------------------- turns: groups


def test_addressed_group_turn_reacts_to_the_member_in_the_group(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(d, _group_ev(addressed_by="name", ts=20))
    assert d.signal.reactions == [(GROUP, CASEY, 20, UP)]
    assert d.signal.sent == []
    assert "missed_reply" not in kinds


def test_owner_talking_to_others_gets_nothing(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    kinds = _handle(d, _group_ev(OWNER, "Owner", actionable=True))
    assert d.signal.reactions == []
    assert "missed_reply" not in kinds  # silence was the right call


def test_owner_follow_up_gets_a_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(d, _group_ev(OWNER, "Owner", actionable=True, follow_up=True))
    assert d.signal.reactions == [(GROUP, OWNER, 20, UP)]


def test_group_batch_targets_the_message_meant_for_her(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(
        d,
        _group_ev(OWNER, "Owner", ts=20, actionable=True, addressed_by="name"),
        _group_ev(OWNER, "Owner", ts=21, actionable=True),
    )
    assert [r[2] for r in d.signal.reactions] == [20]


def test_one_thumbs_up_per_person_per_exchange(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch)
    _handle(d, _group_ev(addressed_by="name", ts=20))
    _handle(d, _group_ev(addressed_by="name", ts=21))
    assert [r[2] for r in d.signal.reactions] == [20]
    # Somebody else is a separate exchange.
    _handle(d, _group_ev(ROBIN, "Robin", addressed_by="name", ts=22))
    assert [r[2] for r in d.signal.reactions] == [20, 22]
    # So is whatever follows Alice's next post.
    channel = ChannelRef(transport="signal", address=GROUP, durable=True)
    asyncio.run(d.signal_transport.send(OutboundMessage(destination=channel, text="done")))
    _handle(d, _group_ev(addressed_by="name", ts=23))
    assert [r[2] for r in d.signal.reactions] == [20, 22, 23]


# --------------------------------------------------- her own reaction


def test_own_reaction_replaces_the_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, lambda: d._react("😢"))
    kinds = _handle(d, _dm("my flight got cancelled", 10))
    assert [r[3] for r in d.signal.reactions] == ["👀", "😢"]
    assert "missed_reply" not in kinds and "signal_silent_ack" not in kinds


def test_own_reaction_then_reply_is_not_overwritten(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(
        monkeypatch,
        lambda: d._react("❤️"),
        lambda: d._send_message(SELF_RECIPIENT, "congrats"),
    )
    _handle(d, _dm(ts=10))
    assert [r[3] for r in d.signal.reactions] == ["👀", "❤️"]


def test_failed_own_reaction_does_not_become_a_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)

    async def react():
        d.signal.fail_reactions = True
        with pytest.raises(RuntimeError):
            await d._react("😢")
        d.signal.fail_reactions = False

    _model(monkeypatch, react)
    _handle(d, _dm("bad news", 10))
    assert UP not in [r[3] for r in d.signal.reactions]


def test_react_stays_in_the_group_on_a_conversation_only_turn(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    seen: list[dict] = []

    async def react():
        # Through the same permission hook a real tool call passes.
        for tool in ("mcp__alice__react", "Bash"):
            seen.append(
                await d._pretooluse_hook({"tool_name": tool, "tool_input": {}}, "t", None)
            )
        await d._react("🙏")

    _model(monkeypatch, react)
    _handle(d, _group_ev(addressed_by="name", ts=20))
    assert seen[0] == {}
    assert seen[1]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert d.signal.reactions == [(GROUP, CASEY, 20, "🙏")]


def test_react_needs_a_signal_turn(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    with pytest.raises(RuntimeError):
        asyncio.run(d._react("❤️"))
    _model(monkeypatch)
    _handle(d, _dm(ts=10))
    with pytest.raises(RuntimeError):  # the turn is over
        asyncio.run(d._react("❤️"))


def test_react_tool_takes_one_emoji_and_no_recipient(cfg):
    got: list[str] = []

    async def reactor(emoji):
        got.append(emoji)

    async def sender(*_a):
        raise AssertionError("must not send")

    tools = {
        t.name: t
        for t in messaging.build(cfg, address_book=None, sender=sender, reactor=reactor)
    }
    assert list(tools["react"].input_schema) == ["emoji"]
    for bad in ("", "ok", "sad face", "👍 thanks", None):
        assert asyncio.run(tools["react"].handler({"emoji": bad})).get("isError")
    for good in ("❤️", "😢", "👍🏽"):
        assert not asyncio.run(tools["react"].handler({"emoji": good})).get("isError")
    assert got == ["❤️", "😢", "👍🏽"]
    assert [t.name for t in messaging.build(cfg, address_book=None, sender=sender)] == [
        "send_message"
    ]


def test_react_tool_is_registered_with_the_daemon(cfg, monkeypatch):
    assert "mcp__alice__react" in _daemon(cfg, monkeypatch).custom_tool_names


# ------------------------------------------- group messages with no turn

NAMES = {CASEY: "Casey Doe", ROBIN: "Robin", OWNER: "Owner"}
NOW = 1_800_000_000.0


def _alice(body: str, ago: float) -> HistoryEntry:
    return HistoryEntry(at=NOW - ago, sender_name="", body=body, from_alice=True)


def _said(source: str, ago: float, body: str = "hm") -> HistoryEntry:
    return HistoryEntry(at=NOW - ago, sender_name=NAMES[source], body=body, source=source)


HOLD_OFF = "Casey, if you're about to install it, hold off until I post here again."


def _follow_up(history, body="Thanks for letting me know, I'm slow moving", **kw) -> bool:
    args: dict[str, Any] = dict(
        body=body,
        source=CASEY,
        sender_name="Casey Doe",
        at=NOW,
        now=NOW,
        history=history,
        member_names=NAMES,
    )
    args.update(kw)
    return silent_ack.is_follow_up(**args)


@pytest.mark.parametrize(
    "history",
    [
        [_alice(HOLD_OFF, 17 * 60)],  # the message that prompted this
        [_said(ROBIN, 1200), _alice("Done. Casey, it's all here: example.org", 900)],
        [_said(CASEY, 100), _alice("Yes, mostly.", 90)],  # she answered Casey
        [_alice("Quick update: the sign-up page is live.", 60)],  # for the room
    ],
)
def test_follow_up_yes(history):
    assert _follow_up(history)


@pytest.mark.parametrize(
    "history",
    [
        [],
        [_said(ROBIN, 30)],  # she never spoke
        [_alice(HOLD_OFF, 2 * 3600)],  # too long ago
        [_said(CASEY, 700), _alice("Yes, mostly.", 600)],  # not named: 5 minutes
        [_alice(HOLD_OFF, 60), _said(ROBIN, 30)],  # somebody spoke in between
        [_alice(HOLD_OFF, 60), _said(CASEY, 30)],  # not Casey's first since
        [_alice("Robin, it's all here.", 60)],  # she spoke to Robin
        [_said(CASEY, 70), _alice("Robin, it's all here.", 60)],
        [_said(ROBIN, 70), _alice("Yes, mostly.", 60)],  # she answered Robin
        [_alice("Casey is away this week.", 900)],  # a mention isn't speaking to
        [_alice(HOLD_OFF, -5)],  # written before her post landed
    ],
)
def test_follow_up_no_because_of_the_exchange(history):
    assert not _follow_up(history)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "👍",
        "😂😂",
        "when will that be?",
        "please send me the link",
        "tell me when it's ready",
        "Robin you should see this",
        "ok, my dad is in the hospital so it'll be a while",
        "that's awful 😢",
        "ok " * 100,
    ],
)
def test_follow_up_no_because_of_the_message(body):
    assert not _follow_up([_alice(HOLD_OFF, 60)], body=body)


def test_follow_up_no_when_aimed_at_someone_else():
    history = [_alice(HOLD_OFF, 60)]
    assert not _follow_up(history, quote_author=ROBIN)
    assert not _follow_up(history, mentions=[ROBIN])


def test_old_backlog_after_a_restart_is_left_alone():
    assert not _follow_up([_alice(HOLD_OFF, 7200)], at=NOW - 7000)


def _route(transport, ctx, *messages) -> None:
    """Feed raw signal-cli lines through the real parser and producer."""

    async def receive():
        for source, name, ts, data in messages:
            env = _parse_envelope(
                json.dumps(
                    {
                        "envelope": {
                            "source": source,
                            "sourceName": name,
                            "timestamp": ts,
                            "dataMessage": {"groupInfo": {"groupId": GID}, **data},
                        }
                    }
                )
            )
            if env is not None:
                yield env

    transport._signal.receive = receive

    async def run():
        await transport._produce(ctx)
        await asyncio.sleep(0.01)

    asyncio.run(run())


@pytest.fixture
def routed():
    signal = FakeSignal()
    transport = SignalTransport(signal_client=signal)
    seen: set[int] = set()
    ctx = types.SimpleNamespace(
        cfg=types.SimpleNamespace(signal_groups=(GID,)),
        address_book=AddressBook([]),
        dedup=types.SimpleNamespace(seen=seen.__contains__, mark=seen.add),
        _personae=types.SimpleNamespace(
            user=types.SimpleNamespace(name="Owner"),
            agent=types.SimpleNamespace(name="Alice"),
        ),
        events=types.SimpleNamespace(emit=lambda *_a, **_k: None),
    )
    channel = ChannelRef(transport="signal", address=GROUP, durable=True)
    asyncio.run(transport.send(OutboundMessage(destination=channel, text=HOLD_OFF)))
    return signal, transport, ctx, int(time.time() * 1000) + 50


def test_unaddressed_follow_up_reacts_once_without_a_turn(routed):
    signal, transport, ctx, ts = routed
    _route(
        transport,
        ctx,
        (CASEY, "Casey", ts, {"message": "Thanks for letting me know, I'm slow moving"}),
        (CASEY, "Casey", ts + 1, {"message": "and I have other things to get to first"}),
        (ROBIN, "Robin", ts + 2, {"message": "same here"}),
    )
    assert signal.reactions == [(GROUP, CASEY, ts, UP)]
    assert transport._inbox.qsize() == 0


def test_unaddressed_follow_up_respects_group_quiet_hours(routed, monkeypatch):
    monkeypatch.setattr(sg, "in_group_quiet_hours", lambda now=None: True)
    signal, transport, ctx, ts = routed
    _route(transport, ctx, (CASEY, "Casey", ts, {"message": "thanks"}))
    assert signal.reactions == []


def test_reactions_and_photos_get_nothing(routed):
    signal, transport, ctx, ts = routed
    reaction = {"reaction": {"emoji": "❤️", "targetAuthor": ACCOUNT, "targetSentTimestamp": 1}}
    photo = {"message": "look", "attachments": [{"id": "a.jpg", "contentType": "image/jpeg"}]}
    _route(
        transport,
        ctx,
        (CASEY, "Casey", ts, reaction),
        (CASEY, "Casey", ts + 1, photo),
    )
    assert signal.reactions == []


def test_owner_follow_up_is_flagged_on_the_event(routed):
    signal, transport, ctx, ts = routed
    ctx.address_book = AddressBook(
        [
            PrincipalRecord(
                id="owner",
                display_name="Owner",
                channels=[PrincipalChannel("signal", OWNER, preferred=True)],
            )
        ]
    )
    channel = ChannelRef(transport="signal", address=GROUP, durable=True)
    asyncio.run(transport.send(OutboundMessage(destination=channel, text="Owner, done.")))
    _route(
        transport,
        ctx,
        (OWNER, "Owner", ts + 100, {"message": "great"}),
        (OWNER, "Owner", ts + 101, {"message": "dinner at six everyone"}),
    )
    first, second = transport._inbox.get_nowait(), transport._inbox.get_nowait()
    assert (first.follow_up, second.follow_up) == (True, False)
    assert signal.reactions == []  # the turn decides


# ------------------------------------------------------- instructions


def test_prompts_say_what_silence_shows():
    t = SignalTransport(signal_client=FakeSignal())
    dm = t.build_prompt(sender_name="Owner", stamp="now", batch=[_dm()])
    assert "a 👍 then goes on Owner's last message" in dm and "`react`" in dm
    assert "counts as a missed reply, and Owner gets an automatic apology" in dm

    def group(**kw):
        return t.build_group_prompt(
            sender_name="Casey", stamp="now", batch=[_group_ev(**kw)], owner_name="Owner"
        )

    assert "a 👍 then goes on Casey's message" in group(addressed_by="name")
    assert "a 👍 then goes on Casey's message" in group(follow_up=True)
    assert "logged as a missed reply" in group(addressed_by="name")
    assert "nothing is shown" in group() and "missed reply" not in group()
