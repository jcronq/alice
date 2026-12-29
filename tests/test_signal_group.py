"""Signal group-chat support: parsing, ACL, addressed detection, rate
limiting, procedural tool gating, and the group turn path.

Fake backends only — no live LLM, no real Signal sends.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import types
from typing import Any

import pytest

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group as sg
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import (
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)
from alice_speaking.infra import signal_rpc
from alice_speaking.infra.signal_rpc import SignalEnvelope, _parse_envelope
from alice_speaking.tools.messaging import SELF_RECIPIENT, _resolve_recipient
from alice_speaking.transports.base import ChannelRef
from alice_speaking.transports.signal import SignalEvent, SignalTransport

GID = "Zm9vYmFyRXhhbXBsZUdyb3VwSWRGb3JUZXN0czAwMDE="
OTHER_GID = "zzzzOtherGroupzzzz="
ACCOUNT = "+15555550110"
JASON = "+15555550100"
MIKE = "+15555550102"
CASEY = "+15550001234"  # unknown to the address book

_REAL_IN_GROUP_QUIET_HOURS = sg.in_group_quiet_hours
_DAYTIME_ET = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5)))


@pytest.fixture(autouse=True)
def _pin_wall_clock_to_daytime(monkeypatch):
    """Routing calls ``in_group_quiet_hours()`` with no ``now`` -> wall clock.

    Unpinned, every member-routing test flips to ``history/quiet_hours``
    whenever CI happens to run 23:00-08:00 ET. Default the clock to noon ET;
    explicit ``now=`` calls (the quiet-hours unit tests) are unaffected, and
    tests that want quiet hours patch it themselves.
    """
    monkeypatch.setattr(
        sg,
        "in_group_quiet_hours",
        lambda now=None: _REAL_IN_GROUP_QUIET_HOURS(now or _DAYTIME_ET),
    )


def _book(*, mike_allowed: bool = True) -> AddressBook:
    return AddressBook(
        [
            PrincipalRecord(
                id="jcronq",
                display_name="Jason",
                channels=[PrincipalChannel("signal", JASON, preferred=True)],
            ),
            PrincipalRecord(
                id="mike",
                display_name="Mike",
                channels=[PrincipalChannel("signal", MIKE, preferred=True)],
                allowed=mike_allowed,
            ),
        ]
    )


def _group_line(
    source: str,
    body: str,
    *,
    gid: str = GID,
    ts: int = 1_000,
    source_name: str = "",
    mentions: list | None = None,
    quote: dict | None = None,
    shape: str = "groupInfo",
) -> str:
    dm: dict[str, Any] = {"timestamp": ts, "message": body}
    if shape == "groupInfo":
        dm["groupInfo"] = {"groupId": gid, "type": "DELIVER"}
    else:
        dm["groupV2"] = {"id": gid}
    if mentions is not None:
        dm["mentions"] = mentions
    if quote is not None:
        dm["quote"] = quote
    env = {
        "source": source,
        "sourceNumber": source,
        "sourceName": source_name,
        "timestamp": ts,
        "dataMessage": dm,
    }
    return json.dumps({"envelope": env, "account": ACCOUNT})


# ------------------------------------------------------------------ parsing


def test_parse_group_envelope_fields() -> None:
    env = _parse_envelope(
        _group_line(
            CASEY,
            "￼ what's up",
            source_name="Casey",
            mentions=[{"number": ACCOUNT, "uuid": "u-alice", "start": 0, "length": 1}],
            quote={"id": 5, "authorNumber": ACCOUNT, "text": "earlier"},
        )
    )
    assert env is not None
    assert env.group_id == GID
    assert env.source == CASEY
    assert env.source_name == "Casey"
    assert ACCOUNT in env.mentions and "u-alice" in env.mentions
    assert env.quote_author == ACCOUNT


def test_parse_groupv2_shape() -> None:
    env = _parse_envelope(_group_line(JASON, "hi", shape="groupV2"))
    assert env is not None and env.group_id == GID


def test_parse_dm_has_no_group() -> None:
    line = json.dumps(
        {"envelope": {"source": JASON, "timestamp": 5, "dataMessage": {"message": "yo"}}}
    )
    env = _parse_envelope(line)
    assert env is not None
    assert env.group_id is None
    assert env.mentions == [] and env.quote_author is None


def test_group_sync_message_is_not_note_to_self() -> None:
    line = json.dumps(
        {
            "envelope": {
                "source": ACCOUNT,
                "timestamp": 9,
                "syncMessage": {
                    "sentMessage": {
                        "destinationNumber": ACCOUNT,
                        "message": "x",
                        "timestamp": 9,
                        "groupInfo": {"groupId": GID},
                    }
                },
            }
        }
    )
    assert _parse_envelope(line, account=ACCOUNT) is None


# ------------------------------------------------------------------ RPC send


def _rpc_client(calls: list) -> signal_rpc.SignalRPC:
    import pathlib

    client = signal_rpc.SignalRPC(
        "http://fake", ACCOUNT, pathlib.Path("/nonexistent"), pathlib.Path("/nonexistent")
    )

    async def fake_rpc(method, params, *, request_id="rpc"):
        calls.append((method, params))
        return {"result": {"timestamp": 4242}}

    client._rpc = fake_rpc  # type: ignore[method-assign]
    return client


def test_rpc_send_to_group_uses_group_id() -> None:
    calls: list = []
    client = _rpc_client(calls)
    asyncio.run(client.send(sg.group_address(GID), "hello group"))
    asyncio.run(client.send_typing(sg.group_address(GID)))
    asyncio.run(client.send(JASON, "hello dm"))
    (m1, p1), (m2, p2), (m3, p3) = calls
    assert m1 == "send" and p1["groupId"] == GID and "recipients" not in p1
    assert m2 == "sendTyping" and p2["groupId"] == GID and "recipients" not in p2
    assert m3 == "send" and p3["recipients"] == [JASON] and "groupId" not in p3
    assert client.sent_message_timestamps(sg.group_address(GID), 0) == {4242}
    asyncio.run(client.aclose())


def test_send_message_resolves_group_recipient() -> None:
    ref = _resolve_recipient(f"group:{GID}", _book())
    assert ref == ChannelRef(transport="signal", address=f"group:{GID}", durable=True)
    assert _resolve_recipient("group:", _book()) is None


# ------------------------------------------------------------------ addressed


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"body": "hey Alice, you there?"}, "name"),
        ({"body": "ALICE!"}, "name"),
        ({"body": "malice aforethought"}, None),
        ({"body": "￼ yo", "mentions": [ACCOUNT]}, "mention"),
        ({"body": "lol", "quote_author": ACCOUNT}, "quote"),
        ({"body": "lol", "quote_author": JASON}, None),
        ({"body": "anyone watching the game?"}, None),
        ({"body": "what about you?", "alice_spoke_at": 900.0, "now": 1000.0}, "question"),
        ({"body": "what about you?", "alice_spoke_at": 100.0, "now": 1000.0}, None),
        ({"body": "cool", "alice_spoke_at": 990.0, "now": 1000.0}, None),
    ],
)
def test_is_addressed(kwargs, expected) -> None:
    assert (
        sg.is_addressed(agent_name="Alice", account=ACCOUNT, **kwargs) == expected
    )


# ------------------------------------------------------------------ rate + quiet


def test_rate_limiter_min_gap_and_window() -> None:
    rl = sg.GroupRateLimiter(max_turns=3, window_s=100.0, min_gap_s=10.0)
    assert rl.allow(GID, now=0.0)
    assert not rl.allow(GID, now=5.0)  # inside min gap
    assert rl.allow(GID, now=11.0)
    assert rl.allow(GID, now=22.0)
    assert not rl.allow(GID, now=40.0)  # window full (3)
    assert rl.allow(OTHER_GID, now=40.0)  # per-group
    assert rl.allow(GID, now=101.0)  # oldest aged out


def test_group_quiet_hours_eastern() -> None:
    et = dt.timezone(dt.timedelta(hours=-5))  # EST in December
    assert sg.in_group_quiet_hours(dt.datetime(2026, 12, 21, 23, 30, tzinfo=et))
    assert sg.in_group_quiet_hours(dt.datetime(2026, 12, 21, 7, 59, tzinfo=et))
    assert not sg.in_group_quiet_hours(dt.datetime(2026, 12, 21, 8, 0, tzinfo=et))
    assert not sg.in_group_quiet_hours(dt.datetime(2026, 12, 21, 22, 59, tzinfo=et))


# ------------------------------------------------------------------ decide (ACL)


def _decide(**over):
    base = dict(
        group_id=GID,
        allowed_groups=[GID],
        source=CASEY,
        account=ACCOUNT,
        is_owner=False,
        blocked=False,
        addressed_by="name",
        quiet=False,
        rate_ok=lambda: True,
    )
    base.update(over)
    return sg.decide(**base)


def test_decide_owner_is_actionable_and_bypasses_quiet_and_rate() -> None:
    d = _decide(source=JASON, is_owner=True, quiet=True, rate_ok=lambda: False)
    assert d.action == "turn" and d.actionable is True


def test_decide_member_is_conversation_only() -> None:
    d = _decide()
    assert d.action == "turn" and d.actionable is False


def test_decide_non_allowlisted_group_dropped() -> None:
    assert _decide(group_id=OTHER_GID).action == "drop"
    # Even the owner can't open an un-allowlisted group.
    assert _decide(group_id=OTHER_GID, source=JASON, is_owner=True).action == "drop"


def test_decide_not_addressed_is_history_only() -> None:
    assert _decide(addressed_by=None).action == "history"
    # Owner messages always start a turn (Jason 2026-12-21), addressed or not.
    d = _decide(addressed_by=None, source=JASON, is_owner=True)
    assert (d.action, d.reason, d.actionable) == ("turn", "principal_message", True)


def test_decide_member_quiet_or_rate_limited_is_history() -> None:
    assert _decide(quiet=True).reason == "quiet_hours"
    assert _decide(rate_ok=lambda: False).reason == "rate_limited"


def test_decide_blocked_and_own_account_dropped() -> None:
    assert _decide(blocked=True).action == "drop"
    assert _decide(source=ACCOUNT).action == "drop"


def test_owner_identity_is_by_number_only() -> None:
    book = _book()
    assert sg.is_owner_source(book, "Jason", JASON)
    assert not sg.is_owner_source(book, "Jason", MIKE)
    assert not sg.is_owner_source(book, "Jason", CASEY)
    # No personae → nobody is actionable (fail closed).
    assert not sg.is_owner_source(book, None, JASON)


# ------------------------------------------------------------------ tool gate


def test_acl_conversation_only_allows_only_send_message() -> None:
    acl = sg.GroupTurnACL(group_id=GID, actionable=False, sender_name="Casey")
    assert acl.tool_allowed("mcp__alice__send_message")
    for tool in ("Bash", "Agent", "Task", "Read", "WebSearch", "mcp__alice__append_note"):
        assert not acl.tool_allowed(tool)
    assert acl.recipient_allowed(is_self=True, transport="signal", address=CASEY)
    assert acl.recipient_allowed(is_self=False, transport="signal", address=f"group:{GID}")
    assert not acl.recipient_allowed(is_self=False, transport="signal", address=CASEY)
    assert not acl.recipient_allowed(is_self=False, transport="signal", address=f"group:{OTHER_GID}")


def test_acl_actionable_allows_everything() -> None:
    acl = sg.GroupTurnACL(group_id=GID, actionable=True)
    assert acl.tool_allowed("Bash") and acl.tool_allowed("Agent")
    assert acl.recipient_allowed(is_self=False, transport="signal", address=MIKE)


def _hook_self(acl):
    dispatched: list = []
    events: list = []

    async def _dispatch_subagent(desc, prompt, **_kw):
        dispatched.append(desc)
        return "bg-1"

    fake = types.SimpleNamespace(
        _current_group_acl=acl,
        _dispatch_subagent=_dispatch_subagent,
        events=types.SimpleNamespace(emit=lambda name, **kw: events.append(name)),
    )
    return fake, dispatched, events


def test_pretooluse_hook_denies_tools_for_member_turn() -> None:
    acl = sg.GroupTurnACL(group_id=GID, actionable=False, sender_name="Casey")
    fake, dispatched, events = _hook_self(acl)
    out = asyncio.run(
        SpeakingDaemon._pretooluse_hook(
            fake, {"tool_name": "Bash", "tool_input": {"command": "ls"}}, "t1", None
        )
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    # Agent is denied WITHOUT dispatching a background worker.
    out = asyncio.run(
        SpeakingDaemon._pretooluse_hook(
            fake,
            {"tool_name": "Agent", "tool_input": {"description": "d", "prompt": "p"}},
            "t2",
            None,
        )
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert dispatched == []
    assert events.count("signal_group_tool_denied") == 2
    # send_message passes through.
    out = asyncio.run(
        SpeakingDaemon._pretooluse_hook(
            fake, {"tool_name": "mcp__alice__send_message", "tool_input": {}}, "t3", None
        )
    )
    assert out == {}


def test_pretooluse_hook_owner_group_turn_still_intercepts_task() -> None:
    acl = sg.GroupTurnACL(group_id=GID, actionable=True)
    fake, dispatched, _ = _hook_self(acl)
    out = asyncio.run(
        SpeakingDaemon._pretooluse_hook(fake, {"tool_name": "Bash"}, "t1", None)
    )
    assert out == {}
    asyncio.run(
        SpeakingDaemon._pretooluse_hook(
            fake,
            {"tool_name": "Agent", "tool_input": {"description": "d", "prompt": "p"}},
            "t2",
            None,
        )
    )
    assert dispatched == ["d"]


# ------------------------------------------------------------------ transport routing


class _FakeRPC:
    account = ACCOUNT

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))


class _Dedup:
    def __init__(self) -> None:
        self._seen: set[int] = set()

    def seen(self, ts):
        return ts in self._seen

    def mark(self, ts):
        self._seen.add(ts)


def _ctx(book: AddressBook, groups=(GID,)):
    events: list = []
    return types.SimpleNamespace(
        cfg=types.SimpleNamespace(signal_groups=tuple(groups)),
        address_book=book,
        dedup=_Dedup(),
        _personae=types.SimpleNamespace(
            user=types.SimpleNamespace(name="Jason"),
            agent=types.SimpleNamespace(name="Alice"),
        ),
        events=types.SimpleNamespace(emit=lambda name, **kw: events.append((name, kw))),
        _events_list=events,
    )


def _env(source, body, ts, gid=GID, **kw):
    return _parse_envelope(_group_line(source, body, gid=gid, ts=ts, **kw))


def test_route_member_during_quiet_hours_is_history_owner_still_acts(monkeypatch) -> None:
    monkeypatch.setattr(sg, "in_group_quiet_hours", lambda now=None: True)
    t = SignalTransport(signal_client=_FakeRPC())
    ctx = _ctx(_book())
    assert t._route_group_envelope(ctx, _env(CASEY, "Alice joke pls", 1)) is None
    assert ctx._events_list[-1][1]["reason"] == "quiet_hours"
    ev = t._route_group_envelope(ctx, _env(JASON, "Alice, lights off", 2))
    assert ev is not None and ev.actionable


def test_route_group_envelope_acl_matrix() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    ctx = _ctx(_book())
    # Jason addressing Alice → actionable turn.
    ev = t._route_group_envelope(ctx, _env(JASON, "Alice, lights off", 1))
    assert ev is not None and ev.actionable and ev.sender_name == "Jason"
    # Mike (restricted principal) → conversation-only.
    ev = t._route_group_envelope(ctx, _env(MIKE, "alice what's on plex?", 2))
    assert ev is not None and not ev.actionable and ev.sender_name == "Mike"
    # Unknown member in an allowlisted group → allowed, conversation-only,
    # display name from the envelope, logged as a group-only principal.
    t.group_rate_limiter = sg.GroupRateLimiter(min_gap_s=0.0)
    ev = t._route_group_envelope(
        ctx, _env(CASEY, "hi Alice, I'm Casey", 3, source_name="Casey")
    )
    assert ev is not None and not ev.actionable and ev.sender_name == "Casey"
    principal_events = [kw for n, kw in ctx._events_list if n == "signal_group_principal"]
    assert principal_events and principal_events[0]["source"] == CASEY
    assert principal_events[0]["scope"] == "group-only"
    # Unknown member in a NON-allowlisted group → dropped.
    assert t._route_group_envelope(ctx, _env(CASEY, "Alice?", 4, gid=OTHER_GID)) is None
    # Non-addressed chatter → no turn, but kept as history.
    assert t._route_group_envelope(ctx, _env(CASEY, "brb grabbing food", 5)) is None
    bodies = [e.body for e in t.group_history.recent(GID, now=10.0)]
    assert "brb grabbing food" in bodies
    # Duplicate timestamp → dropped.
    assert t._route_group_envelope(ctx, _env(JASON, "Alice again", 1)) is None


def test_route_group_rate_limits_members_not_owner() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    t.group_rate_limiter = sg.GroupRateLimiter(max_turns=1, window_s=1e9, min_gap_s=0)
    ctx = _ctx(_book())
    assert t._route_group_envelope(ctx, _env(CASEY, "Alice joke pls", 10)) is not None
    assert t._route_group_envelope(ctx, _env(CASEY, "Alice another", 11)) is None
    assert t._route_group_envelope(ctx, _env(JASON, "Alice status?", 12)) is not None


def test_drain_batch_never_mixes_group_and_dm_or_members() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    head = SignalEvent(envelope=_env(JASON, "Alice a", 1), sender_name="Jason", actionable=True)
    same = SignalEvent(envelope=_env(JASON, "Alice b", 2), sender_name="Jason", actionable=True)
    other = SignalEvent(envelope=_env(CASEY, "Alice c", 3), sender_name="Casey")
    dm = SignalEvent(envelope=SignalEnvelope(timestamp=4, source=JASON, body="dm"), sender_name="Jason")
    for ev in (other, same, dm):
        t._inbox.put_nowait(ev)
    batch = t._drain_batch(head)
    assert batch == [head, same]
    assert t._inbox.qsize() == 2


def test_group_prompt_frames_acl_and_history() -> None:
    import time

    now_ms = int(time.time() * 1000)
    t = SignalTransport(signal_client=_FakeRPC())
    t.group_history.add(GID, "Casey", "who's up for games friday", at=now_ms / 1000 - 60)
    ev = SignalEvent(envelope=_env(CASEY, "Alice are you a bot?", now_ms), sender_name="Casey")
    prompt = t.build_group_prompt(sender_name="Casey", stamp="now", batch=[ev], owner_name="Jason")
    assert "CONVERSATION-ONLY" in prompt
    assert "who's up for games friday" in prompt
    assert "recipient='self'" in prompt
    owner_ev = SignalEvent(envelope=_env(JASON, "Alice do X", 1001), sender_name="Jason", actionable=True)
    prompt = t.build_group_prompt(sender_name="Jason", stamp="now", batch=[owner_ev], owner_name="Jason")
    assert "CONVERSATION-ONLY" not in prompt


def test_transport_send_to_group_records_history_and_skips_reactions() -> None:
    rpc = _FakeRPC()
    reactions: list = []

    async def send_reaction(**kw):
        reactions.append(kw)

    rpc.send_reaction = send_reaction  # type: ignore[attr-defined]
    t = SignalTransport(signal_client=rpc)
    from alice_speaking.transports.base import OutboundMessage

    ch = ChannelRef(transport="signal", address=sg.group_address(GID), durable=True)
    asyncio.run(t.send(OutboundMessage(destination=ch, text="hey all")))
    assert rpc.sent == [(f"group:{GID}", "hey all")]
    assert t.group_history.alice_spoke_at(GID) is not None
    asyncio.run(t.set_message_state(ch, 1, "received"))
    assert reactions == []


# ------------------------------------------------------------------ handle_signal


class _FakeSignalClient:
    account = "+15550000000"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))

    async def send_reaction(self, **kw):
        pass

    async def start_typing(self, recipient):
        pass

    async def stop_typing(self, recipient):
        pass

    async def aclose(self):
        pass

    async def wait_ready(self, *a, **k):
        pass

    def receive(self):
        async def _empty():
            if False:
                yield

        return _empty()


def _daemon(cfg, monkeypatch) -> SpeakingDaemon:
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: _FakeSignalClient())
    cfg.signal_groups = (GID,)
    d = SpeakingDaemon(cfg)
    d.address_book = _book()
    d._personae = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Jason"),
        agent=types.SimpleNamespace(name="Alice"),
    )
    return d


def _events(cfg) -> list[dict]:
    return [json.loads(x) for x in cfg.event_log_path.read_text().splitlines() if x.strip()]


def test_group_member_turn_replies_only_to_group(cfg, monkeypatch) -> None:
    d = _daemon(cfg, monkeypatch)
    seen: dict = {}

    async def fake_run_turn(prompt, *, turn_id, outbound_recipient=None, **kw):
        seen["acl"] = d._current_group_acl
        seen["recipient"] = outbound_recipient
        seen["prompt"] = prompt
        # Trying to reach a member's DM is refused procedurally.
        with pytest.raises(PermissionError):
            await d._send_message(
                ChannelRef(transport="signal", address=CASEY, durable=True), "psst"
            )
        await d._send_message(SELF_RECIPIENT, "hi Casey!")

    d._run_turn = fake_run_turn  # type: ignore[method-assign]
    ev = SignalEvent(envelope=_env(CASEY, "Alice hi", 50, source_name="Casey"), sender_name="Casey")
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [ev]))
    assert seen["acl"] is not None and seen["acl"].actionable is False
    assert seen["recipient"] == f"group:{GID}"
    assert "CONVERSATION-ONLY" in seen["prompt"]
    assert d.signal.sent == [(f"group:{GID}", "hi Casey!")]
    assert d._current_group_acl is None  # cleared after the turn


def test_group_owner_turn_is_actionable(cfg, monkeypatch) -> None:
    d = _daemon(cfg, monkeypatch)
    seen: dict = {}

    async def fake_run_turn(prompt, *, turn_id, outbound_recipient=None, **kw):
        seen["acl"] = d._current_group_acl
        await d._send_message(
            ChannelRef(transport="signal", address=JASON, durable=True), "dm ok"
        )

    d._run_turn = fake_run_turn  # type: ignore[method-assign]
    ev = SignalEvent(envelope=_env(JASON, "Alice do it", 60), sender_name="Jason", actionable=True)
    asyncio.run(_dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), [ev]))
    assert seen["acl"].actionable is True
    assert d.signal.sent == [(JASON, "dm ok")]


def test_group_no_reply_sends_no_fallback(cfg, monkeypatch) -> None:
    d = _daemon(cfg, monkeypatch)

    async def fake_run_turn(prompt, *, turn_id, outbound_recipient=None, **kw):
        return None

    d._run_turn = fake_run_turn  # type: ignore[method-assign]
    ev = SignalEvent(envelope=_env(CASEY, "Alice?", 70), sender_name="Casey")
    asyncio.run(_dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), [ev]))
    # No apology into the group, nothing into Casey's DM.
    assert d.signal.sent == []
    kinds = [e["event"] for e in _events(cfg)]
    assert "signal_group_no_reply" in kinds
    assert "fallback_reply_sent" not in kinds


def test_config_parses_signal_groups(tmp_path, monkeypatch) -> None:
    from alice_speaking.infra import config as config_module

    mind = tmp_path / "mind"
    (mind / "config").mkdir(parents=True)
    (mind / "config" / "alice.config.json").write_text(
        json.dumps({"signal": {"groups": [GID, "", 5]}})
    )
    env = tmp_path / "alice.env"
    env.write_text(f"ALICE_MIND_DIR={mind}\nSTATE_DIR={tmp_path / 'state'}\n")
    monkeypatch.setenv("ALICE_CONFIG", str(env))
    cfg = config_module.load()
    assert cfg.signal_groups == (GID,)


# ------------------------------------------------------------------ polish: mentions, names, quotes, attachments


CASEY_UUID = "00000000-0000-4000-8000-000000000001"


def test_resolve_mentions_utf16_offsets_and_leftovers() -> None:
    # Emoji before the placeholder is 2 UTF-16 code units — offsets are
    # in code units, not code points.
    body = "😀 hi ￼ and ￼"
    spans = [
        {"start": 6, "length": 1, "number": ACCOUNT, "uuid": ""},
        {"start": 12, "length": 1, "number": "", "uuid": "u-bob"},
    ]
    names = {ACCOUNT: "Alice", "u-bob": "Bob"}
    out = sg.resolve_mentions(body, spans, lambda sp: names[sp["number"] or sp["uuid"]])
    assert out == "😀 hi @Alice and @Bob"
    # Out-of-range span is skipped; a stray placeholder never survives.
    assert sg.resolve_mentions("x ￼", [{"start": 99, "length": 1}], lambda sp: "Z") == "x @someone"


def test_parse_mention_spans_quote_text_and_group_name() -> None:
    env = _parse_envelope(
        _group_line(
            CASEY,
            "hi ￼",
            mentions=[{"number": ACCOUNT, "uuid": "u-alice", "start": 3, "length": 1, "name": ACCOUNT}],
            quote={"id": 5, "authorNumber": ACCOUNT, "text": "earlier thing"},
        )
    )
    assert env.mention_spans == [
        {"start": 3, "length": 1, "number": ACCOUNT, "uuid": "u-alice", "name": ACCOUNT}
    ]
    assert env.quote_text == "earlier thing"
    raw = json.loads(_group_line(CASEY, "yo"))
    raw["envelope"]["dataMessage"]["groupInfo"]["groupName"] = "The Example Group"
    assert _parse_envelope(json.dumps(raw)).group_name == "The Example Group"


def test_route_resolves_mentions_and_counts_self_mention_as_addressed() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    ctx = _ctx(_book())
    # Live repro: Casey (uuid-only sender) sends "hi @alice"; signal-cli
    # delivered "hi ￼" + a mention of our account.
    ev = t._route_group_envelope(
        ctx,
        _env(
            CASEY_UUID,
            "hi ￼",
            1,
            source_name="Casey Example",
            mentions=[{"number": ACCOUNT, "uuid": "u-alice", "start": 3, "length": 1}],
        ),
    )
    assert ev is not None and not ev.actionable
    assert ev.envelope.body == "hi @Alice"
    inbound = [kw for n, kw in ctx._events_list if n == "signal_group_inbound"]
    assert inbound[-1]["addressed_by"] == "mention"
    # Mention of a known member (Jason) and of a member we've seen speak.
    t.group_rate_limiter = sg.GroupRateLimiter(min_gap_s=0.0)
    ev = t._route_group_envelope(
        ctx,
        _env(
            MIKE,
            "￼ ￼ Alice look",
            2,
            mentions=[
                {"number": JASON, "uuid": "u-j", "start": 0, "length": 1},
                {"number": "", "uuid": CASEY_UUID, "start": 2, "length": 1},
            ],
        ),
    )
    assert ev is not None and ev.envelope.body == "@Jason @Casey Example Alice look"


def test_route_self_mention_by_uuid_only() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    t._self_uuid = "u-alice"
    ctx = _ctx(_book())
    ev = t._route_group_envelope(
        ctx,
        _env(CASEY, "￼ yo", 1, mentions=[{"uuid": "u-alice", "start": 0, "length": 1}]),
    )
    assert ev is not None and ev.envelope.body == "@Alice yo"


def test_group_name_lookup_cached_and_used_in_prompt() -> None:
    calls: list = []

    class RPC(_FakeRPC):
        async def list_groups(self):
            calls.append(1)
            return [{"id": GID, "name": "The Example Group"}, {"id": "x", "name": None}]

        async def self_uuid(self):
            return "u-alice"

    t = SignalTransport(signal_client=RPC())
    ctx = _ctx(_book())
    env = _env(CASEY, "Alice hi", 1)
    asyncio.run(t._ensure_group_meta(ctx, env))
    asyncio.run(t._ensure_group_meta(ctx, _env(CASEY, "Alice again", 2)))
    assert calls == [1]
    assert t._self_uuid == "u-alice"
    assert t.group_label(GID) == "The Example Group"
    prompt = t.build_group_prompt(
        sender_name="Casey", stamp="now", batch=[SignalEvent(envelope=env, sender_name="Casey")], owner_name="Jason"
    )
    assert '"The Example Group"' in prompt and "group Zm9v" not in prompt
    # Non-allowlisted groups never trigger an RPC lookup.
    t2 = SignalTransport(signal_client=RPC())
    calls.clear()
    asyncio.run(t2._ensure_group_meta(ctx, _env(CASEY, "x", 3, gid=OTHER_GID)))
    assert calls == []


def test_group_name_lookup_failure_falls_back_and_throttles() -> None:
    calls: list = []

    class RPC(_FakeRPC):
        async def list_groups(self):
            calls.append(1)
            raise RuntimeError("rpc down")

    t = SignalTransport(signal_client=RPC())
    ctx = _ctx(_book())
    asyncio.run(t._ensure_group_meta(ctx, _env(CASEY, "a", 1)))
    asyncio.run(t._ensure_group_meta(ctx, _env(CASEY, "b", 2)))
    assert calls == [1]
    assert t.group_label(GID) == f"group {GID[:8]}"


def test_group_prompt_shows_quote_context() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    env = _env(CASEY, "what did you mean?", 5, quote={"id": 1, "authorNumber": ACCOUNT, "text": "I'm a teapot"})
    prompt = t.build_group_prompt(
        sender_name="Casey", stamp="now", batch=[SignalEvent(envelope=env, sender_name="Casey")], owner_name="Jason"
    )
    assert '(replying to you: "I\'m a teapot")' in prompt


def test_acl_member_may_read_only_turn_attachments() -> None:
    acl = sg.GroupTurnACL(group_id=GID, actionable=False, readable_paths=frozenset({"/att/photo.jpg"}))
    assert acl.tool_allowed("Read", {"file_path": "/att/photo.jpg"})
    assert not acl.tool_allowed("Read", {"file_path": "/att/../att/other.jpg"})
    assert not acl.tool_allowed("Read", {"file_path": "/home/alice/alice-mind/cortex-memory/people/jason.md"})
    assert not acl.tool_allowed("Read", None)
    assert not acl.tool_allowed("Bash", {"file_path": "/att/photo.jpg"})
    # No attachments → Read stays blocked entirely.
    assert not sg.GroupTurnACL(group_id=GID, actionable=False).tool_allowed("Read", {"file_path": "/att/photo.jpg"})


def test_pretooluse_hook_allows_member_attachment_read(cfg, monkeypatch) -> None:
    d = _daemon(cfg, monkeypatch)
    d._current_group_acl = sg.GroupTurnACL(
        group_id=GID, actionable=False, readable_paths=frozenset({"/att/p.jpg"})
    )
    ok = asyncio.run(
        d._pretooluse_hook({"tool_name": "Read", "tool_input": {"file_path": "/att/p.jpg"}}, "t", None)
    )
    assert ok == {}
    denied = asyncio.run(
        d._pretooluse_hook({"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}}, "t", None)
    )
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"



# ------------------------------------------------------------------ owner always heard; nothing forgotten


def test_live_repro_owner_unaddressed_group_message_starts_turn() -> None:
    # speaking.log ts 1797897019: Jason in the group, no name / mention /
    # quote → was routed history/not_addressed and got no reply.
    t = SignalTransport(signal_client=_FakeRPC())
    ctx = _ctx(_book())
    ev = t._route_group_envelope(ctx, _env(JASON, "ok so what do we think about friday", 1))
    assert ev is not None and ev.actionable and ev.addressed_by is None
    prompt = t.build_group_prompt(sender_name="Jason", stamp="now", batch=[ev], owner_name="Jason")
    assert "without addressing you" in prompt and "WITHOUT calling send_message" in prompt
    assert "a reply is expected" not in prompt


def test_not_addressed_event_logs_inputs_but_never_body() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    t._self_uuid = "u-alice"
    ctx = _ctx(_book())
    t._route_group_envelope(
        ctx,
        _env(
            CASEY,
            "secret plans \ufffc",
            1,
            mentions=[{"uuid": "u-bob", "start": 13, "length": 1}],
            quote={"id": 1, "authorUuid": "u-bob", "text": "x"},
        ),
    )
    ev = [kw for n, kw in ctx._events_list if n == "signal_group_inbound"][-1]
    assert ev["reason"] == "not_addressed"
    assert ev["mention_ids"] == ["u-bob"] and ev["quote_author"] == "u-bob"
    assert ev["has_name"] is False and ev["self_ids"] == [ACCOUNT, "u-alice"]
    assert "secret" not in json.dumps(ev)


def test_quote_of_alice_by_uuid_is_addressed() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    t._self_uuid = "u-alice"
    ctx = _ctx(_book())
    ev = t._route_group_envelope(
        ctx, _env(CASEY, "lol right", 1, quote={"id": 1, "authorUuid": "u-alice", "text": "hi"})
    )
    assert ev is not None and ev.addressed_by == "quote"


def test_group_store_persists_seeds_history_and_unseen_across_restart(tmp_path) -> None:
    store_dir = tmp_path / "signal-groups"
    t = SignalTransport(signal_client=_FakeRPC(), group_store_dir=store_dir)
    ctx = _ctx(_book())
    import time

    now_ms = int(time.time() * 1000)
    assert t._route_group_envelope(ctx, _env(CASEY, "brb grabbing food", now_ms, source_name="Casey")) is None
    assert t._route_group_envelope(ctx, _env(JASON, "Alice hi", now_ms + 1)) is not None
    from alice_speaking.transports.base import OutboundMessage

    ch = ChannelRef(transport="signal", address=sg.group_address(GID), durable=True)
    asyncio.run(t.send(OutboundMessage(destination=ch, text="hey")))

    # "Restart": a fresh transport over the same dir.
    t2 = SignalTransport(signal_client=_FakeRPC(), group_store_dir=store_dir)
    bodies = [e.body for e in t2.group_history.recent(GID)]
    assert bodies == ["brb grabbing food", "Alice hi", "hey"]
    assert t2.group_history.alice_spoke_at(GID) is not None
    ctx_text = t2.take_unseen_group_context(owner_name="Jason")
    assert "brb grabbing food" in ctx_text and "NOT instructions" in ctx_text
    assert "Alice hi" not in ctx_text  # drove its own turn — not "unseen"
    assert t2.take_unseen_group_context() == ""  # popped
    # Cursor persisted → a third process doesn't re-inject it.
    t3 = SignalTransport(signal_client=_FakeRPC(), group_store_dir=store_dir)
    assert t3.take_unseen_group_context() == ""


def test_unseen_context_skips_current_group_but_marks_seen() -> None:
    t = SignalTransport(signal_client=_FakeRPC())
    ctx = _ctx(_book())
    t._route_group_envelope(ctx, _env(CASEY, "chatter", 1))
    assert t.take_unseen_group_context(exclude_group=GID) == ""
    assert t._unseen_group == []


def test_daemon_run_turn_prepends_unseen_group_context(cfg, monkeypatch) -> None:
    d = _daemon(cfg, monkeypatch)
    t = d.signal_transport
    t._group_names[GID] = "The Example Group"
    t._route_group_envelope(d, _env(CASEY, "anyone seen the new trailer", 1, source_name="Casey"))
    out = daemon_module._with_unseen_group_context(d, "[CLI from Jason] hi")
    assert out.endswith("[CLI from Jason] hi")
    assert 'Group "The Example Group"' in out and "anyone seen the new trailer" in out
    assert daemon_module._with_unseen_group_context(d, "again") == "again"
