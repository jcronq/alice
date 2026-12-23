"""A thumbs up when Alice has nothing to say back on Signal.

Fakes only: no model, no real Signal, fictional people and numbers.
"""

from __future__ import annotations

import asyncio
import json
import time
import types
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group as sg
from alice_speaking import silent_ack
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import (
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)
from alice_speaking.infra.signal_rpc import SignalEnvelope, _parse_envelope
from alice_speaking.signal_group import HistoryEntry
from alice_speaking.tools import messaging
from alice_speaking.tools.messaging import SELF_RECIPIENT
from alice_speaking.transports.base import ChannelRef, OutboundMessage
from alice_speaking.transports.signal import SignalEvent, SignalTransport

GID = "ZXhhbXBsZS1ncm91cC1pZC1mb3ItdGVzdHM="
GROUP = f"group:{GID}"
ACCOUNT = "+15555550110"
OWNER = "+15555550100"
CASEY = "+15555550120"
ROBIN = "+15555550121"
UP = "👍"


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


# ------------------------------------------------- turns that went wrong


def test_failed_send_is_still_a_missed_reply(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _model(monkeypatch, _tool("mcp__alice__send_message", recipient="self", message="hi"))
    kinds = _handle(d, _dm(ts=10))
    assert "missed_reply" in kinds and "fallback_reply_sent" in kinds
    assert UP not in [r[3] for r in d.signal.reactions]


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
    assert "Hit an error" in d.signal.sent[0][1]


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

    def group(**kw):
        return t.build_group_prompt(
            sender_name="Casey", stamp="now", batch=[_group_ev(**kw)], owner_name="Owner"
        )

    assert "a 👍 then goes on Casey's message" in group(addressed_by="name")
    assert "a 👍 then goes on Casey's message" in group(follow_up=True)
    assert "nothing is shown" in group()
