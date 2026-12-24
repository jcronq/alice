"""The vault lookup searches for the person's words and nothing else.

These build real turns (real handlers, real prompt templates, real
TurnRunner) with a fake kernel, and check both halves: the kernel gets the
full prompt, the lookup gets only the message.
"""

from __future__ import annotations

import asyncio
import json
import time
import types
from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch
from alice_speaking import daemon as daemon_module
from alice_speaking import turn_runner as tr_mod
from alice_speaking.domain.principals import (
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)
from alice_speaking.domain.turn_log import Turn
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.retrieval import cue_query, cue_runner, semantic
from alice_speaking.retrieval.cue_query import CueQuery
from alice_speaking.retrieval.cue_runner import CueContext
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.modern_mud import ModernMudEvent, ModernMudTransport
from alice_speaking.transports.signal import SignalEvent
from alice_speaking.infra.signal_rpc import SignalEnvelope
from status_site import server as status_server

OWNER = "+15550000001"
PARTNER = "+15550000002"
FRIEND = "+15550000003"
GROUP = "R3JvdXA="
MESSAGE = "is the barn heat pump offline?"
EARLIER, SENT = "2026-01-01T10:00:00-0500", "2026-01-01T10:05:00-0500"


class _SignalClient:
    account = "+15550000000"

    async def send(self, *a, **k):
        pass

    send_reaction = start_typing = stop_typing = send

    async def aclose(self):
        pass


@pytest.fixture
def turn(cfg, monkeypatch):
    """A real daemon whose kernel and lookup only record what they get."""
    seen = SimpleNamespace(queries=[], contexts=[], prompts=[])

    class _Kernel:
        async def run(self, prompt, spec, handlers=()):
            seen.prompts.append(prompt)
            return SimpleNamespace(
                text="ok",
                session_id="s1",
                error=None,
                usage=None,
                is_error=False,
                interrupted=False,
                stalled=False,
            )

    async def lookup(query, cfg, *, context="", **kw):
        seen.queries.append(query)
        seen.contexts.append(context)
        return CueContext(text="", candidates=[])

    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: _SignalClient())
    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: _Kernel())
    monkeypatch.setattr(tr_mod, "build_cue_context", lookup)
    monkeypatch.setattr(tr_mod.TurnRunner, "_log_pre_turn_hygiene", lambda self: None)
    cfg.speaking["cue_runner"] = {
        "enabled": True,
        "private_principals": ["owner"],
    }
    d = daemon_module.SpeakingDaemon(cfg)

    def person(pid, name, number, **kw):
        return PrincipalRecord(
            id=pid,
            display_name=name,
            channels=[
                PrincipalChannel("signal", number),
                PrincipalChannel("modern-mud", f"mud-{pid}"),
            ],
            **kw,
        )

    d.address_book = AddressBook(
        [
            person("owner", "Olive", OWNER),
            person("partner", "Pat", PARTNER),
            person("friend", "Fran", FRIEND),
            PrincipalRecord(
                id="agent",
                display_name="host-agent",
                channels=[PrincipalChannel("cli", "1000")],
                acts_on_behalf_of="owner",
            ),
        ]
    )
    d._personae = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Olive"),
        agent=types.SimpleNamespace(name="Alice"),
    )
    seen.daemon, seen.ctx = d, _dispatch.DaemonContext(d)
    return seen


def _signal(source, body, ts=1_000, **env):
    return SignalEvent(
        envelope=SignalEnvelope(timestamp=ts, source=source, body=body, **env),
        sender_name={OWNER: "Olive", PARTNER: "Pat", FRIEND: "Fran"}[source],
    )


def test_signal_turn_looks_up_only_the_message(turn):
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, MESSAGE)]))
    # The model still gets the wrapper...
    assert MESSAGE in turn.prompts[0]
    assert "send_message" in turn.prompts[0]
    # ...the lookup gets none of it.
    assert turn.queries == [MESSAGE]


def test_signal_batch_looks_up_every_message(turn):
    batch = [_signal(OWNER, "lights are off", 1), _signal(OWNER, "in the kitchen", 2)]
    asyncio.run(_dispatch.handle_signal(turn.ctx, batch))
    assert turn.queries == ["lights are off\nin the kitchen"]


def test_previous_reply_is_passed_separately(turn):
    """Alice's last reply to this person helps the search, but never mixes
    with the words the person wrote."""
    now = time.time()
    for who, ago, reply in [
        (OWNER, 30, "The barn heat pump is back."),
        (FRIEND, 10, "Not for you."),
    ]:
        turn.daemon.turns.append(
            Turn(now - ago, who, "x", inbound="earlier message", outbound=reply)
        )
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, "are you sure?")]))
    assert turn.queries == ["are you sure?"]
    assert turn.contexts == ["The barn heat pump is back."]


def test_old_reply_is_not_used(turn):
    turn.daemon.turns.append(
        Turn(time.time() - 7200, OWNER, "x", inbound="a", outbound="Old news.")
    )
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, MESSAGE)]))
    assert turn.contexts == [""]


def test_unseen_group_chatter_is_not_looked_up(turn, monkeypatch):
    monkeypatch.setattr(
        turn.daemon.signal_transport,
        "take_unseen_group_context",
        lambda **kw: "GROUP CHATTER\n",
    )
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, MESSAGE)]))
    assert "GROUP CHATTER" in turn.prompts[0]
    assert turn.queries == [MESSAGE]


@pytest.mark.parametrize("source", [OWNER, FRIEND])
def test_group_turns_get_no_lookup(turn, source):
    ev = _signal(source, "Alice " + MESSAGE, group_id=GROUP)
    asyncio.run(_dispatch.handle_signal(turn.ctx, [ev]))
    assert turn.prompts and turn.queries == []


def test_other_people_get_no_lookup_unless_configured(turn):
    for source in (FRIEND, PARTNER):
        asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(source, MESSAGE)]))
    assert turn.queries == []
    turn.daemon.cfg.speaking["cue_runner"]["private_principals"] = ["owner", "partner"]
    for source in (FRIEND, PARTNER):
        asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(source, MESSAGE)]))
    assert turn.queries == [MESSAGE]


def _chat_surface(tmp_path, turn, *, text=MESSAGE, thread=None, **kw):
    """Drop a Chat-tab message the way the status site does: a chat-log
    row plus the rendered surface, with earlier chat as context."""
    status = tmp_path / "status"
    status.mkdir()
    turn.daemon.turn_runner._chat_status_dir = status
    prior = [{"from": "alice", "at": EARLIER, "text": "EARLIER CHAT about the garden"}]
    row = {"from": thread or "jason", "at": SENT, "text": text}
    name = f".chat-{thread}.jsonl" if thread else ".chat.jsonl"
    (status / name).write_text("".join(json.dumps(r) + "\n" for r in [*prior, row]))
    cfg = SimpleNamespace(public_url="http://status.local")
    if thread:
        kw["thread"] = thread
    render = (
        status_server.render_thread_chat_surface
        if thread
        else status_server.render_chat_surface
    )
    path = tmp_path / "2026-01-01-status-chat.md"
    path.write_text(render(cfg, text=text, prior=prior, message_at=SENT, **kw))
    return SurfaceEvent(path=path)


def test_chat_surface_looks_up_only_the_message(turn, tmp_path):
    asyncio.run(_dispatch.handle_surface(turn.ctx, _chat_surface(tmp_path, turn)))
    assert "EARLIER CHAT" in turn.prompts[0]
    assert turn.queries == [MESSAGE]
    assert turn.contexts == ["EARLIER CHAT about the garden"]


@pytest.mark.parametrize("mode", ["counselor", "table"])
def test_chat_with_others_in_the_room_gets_no_lookup(turn, tmp_path, mode):
    event = _chat_surface(tmp_path, turn, voice=True, voice_mode=mode)
    asyncio.run(_dispatch.handle_surface(turn.ctx, event))
    assert turn.prompts and turn.queries == []


def test_other_persons_chat_thread_needs_permission(turn, tmp_path):
    event = _chat_surface(tmp_path, turn, thread="partner")
    asyncio.run(_dispatch.handle_surface(turn.ctx, event))
    assert turn.prompts and turn.queries == []
    kw = dict(status_dir=tmp_path / "status", message_at=SENT, thread="partner")
    turn.daemon.cfg.speaking["cue_runner"]["private_principals"] = ["owner", "partner"]
    assert cue_query.for_chat_surface(turn.ctx, **kw).text == MESSAGE


def test_own_thoughts_get_no_lookup(turn, tmp_path):
    path = tmp_path / "thought.md"
    path.write_text("---\ntype: act-on-this\n---\n\nThe barn heat pump note is stale.\n")
    asyncio.run(_dispatch.handle_surface(turn.ctx, SurfaceEvent(path=path)))
    assert turn.prompts and turn.queries == []


@pytest.mark.parametrize("query,expected", [(CueQuery(MESSAGE), True), (None, False)])
def test_jobs_inherit_whether_they_may_look_up(turn, monkeypatch, query, expected):
    """A job started from a group chat, someone else's thread or a shared
    voice session must not bring private notes back with its result."""
    d, allowed = turn.daemon, []

    async def run_turn(prompt, **kw):
        allowed.append(d._turn_may_look_up)

    monkeypatch.setattr(d.turn_runner, "run_turn", run_turn)
    asyncio.run(
        d._run_turn("p", turn_id="t", outbound_recipient=None, cue_query=query)
    )
    assert allowed == [expected]


@pytest.mark.parametrize("allowed", [True, False])
def test_job_result_looks_up_the_job_subject(turn, allowed):
    event = BackgroundTaskCompleteEvent(
        handle="bg-1",
        description="fix the barn page",
        result_text="LONG REPORT",
        is_error=False,
        channel=None,
        principal_name="Olive",
        may_look_up=allowed,
    )
    asyncio.run(_dispatch.handle_background_task_complete(turn.ctx, event))
    assert "LONG REPORT" in turn.prompts[0]
    assert turn.queries == (["fix the barn page"] if allowed else [])


@pytest.mark.parametrize("who,expected", [("owner", [MESSAGE]), ("friend", [])])
def test_in_game_turn(turn, who, expected):
    async def callback(*a, **k):
        pass

    transport = ModernMudTransport(
        key="k",
        principal_for={}.get,
        callback_url="http://game/cb",
        port=0,
        callback_sender=callback,
    )
    message = InboundMessage(
        principal=Principal("modern-mud", f"mud-{who}", who),
        origin=ChannelRef(transport="modern-mud", address="t1", durable=False),
        text=MESSAGE,
        timestamp=0.0,
    )
    asyncio.run(transport.handle(turn.ctx, ModernMudEvent(message=message)))
    assert turn.prompts and turn.queries == expected


def test_agent_acting_for_the_owner_gets_a_lookup(turn):
    query = cue_query.for_message(
        turn.ctx, transport="cli", native_id="1000", text=MESSAGE
    )
    assert query.text == MESSAGE


def test_open_mic_voice_over_the_cli_gets_no_lookup(turn):
    kw = dict(transport="cli", native_id="1000", text=MESSAGE)
    for mode in ("conversation", "table", "counselor"):
        assert cue_query.for_message(turn.ctx, **kw, voice_mode=mode) is None


@pytest.mark.parametrize("listed", [None, [], [None], [""], "owner,friend", {"a": 1}])
def test_malformed_allow_list_allows_nobody(turn, listed):
    turn.daemon.cfg.speaking["cue_runner"]["private_principals"] = listed
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(FRIEND, MESSAGE)]))
    assert turn.queries == []


def test_display_name_does_not_grant_access(turn):
    turn.daemon.address_book.lookup_by_id("friend").display_name = "Olive"
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(FRIEND, MESSAGE)]))
    assert turn.queries == []


def test_several_voices_in_one_clip_get_no_lookup(turn, tmp_path):
    row = {"from": "jason", "at": SENT, "text": MESSAGE, "speaker": "multiple"}
    (tmp_path / ".chat.jsonl").write_text(json.dumps(row) + "\n")
    kw = dict(status_dir=tmp_path, message_at=SENT, thread=None)
    assert cue_query.for_chat_surface(turn.ctx, **kw) is None


@pytest.fixture
def meanings(turn, monkeypatch, tmp_path):
    """The real lookup with meaning search on; records what it is asked."""
    asked = []

    async def search(db_path, text):
        asked.append(text)
        return None, "off"

    db = tmp_path / "cortex-index.db"
    db.touch()
    monkeypatch.setattr(tr_mod, "build_cue_context", cue_runner.build_cue_context)
    monkeypatch.setattr(semantic, "search", search)
    turn.daemon.cfg.speaking["cue_runner"].update(semantic=True, db_path=str(db))
    return asked


def test_meaning_search_gets_only_the_message(turn, meanings):
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, MESSAGE)]))
    assert meanings == [MESSAGE]


@pytest.mark.parametrize(
    "readers",
    ["group", "group-of-friend", "friend", "partner", "table", "counselor", "job"],
)
def test_meaning_search_never_runs_when_others_read_the_reply(
    turn, meanings, tmp_path, readers
):
    if readers in ("table", "counselor"):
        event = _chat_surface(tmp_path, turn, voice=True, voice_mode=readers)
        asyncio.run(_dispatch.handle_surface(turn.ctx, event))
    elif readers == "job":
        event = BackgroundTaskCompleteEvent(
            handle="bg-1",
            description=MESSAGE,
            result_text="done",
            is_error=False,
            channel=None,
            principal_name="Fran",
        )
        asyncio.run(_dispatch.handle_background_task_complete(turn.ctx, event))
    else:
        source = {"group": OWNER, "partner": PARTNER}.get(readers, FRIEND)
        env = {"group_id": GROUP} if readers.startswith("group") else {}
        event = _signal(source, "Alice " + MESSAGE, **env)
        asyncio.run(_dispatch.handle_signal(turn.ctx, [event]))
    assert turn.prompts and meanings == []


def test_turn_without_a_query_never_searches_the_prompt(turn):
    asyncio.run(turn.daemon._run_turn("some prompt", turn_id="t", outbound_recipient=None))
    assert turn.prompts and turn.queries == []


def test_suite_never_writes_the_live_event_log(tmp_path):
    asyncio.run(cue_runner._log_cue_event({"event": "x"}))
    path = cue_runner._CUE_EVENT_PATH
    assert path.read_text().strip() == '{"event":"x"}'
    assert "alice-mind" not in path.parts
