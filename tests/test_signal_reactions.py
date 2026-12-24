"""Emoji reactions other people put on Signal messages.

Fakes only: no model, no real Signal, fictional people and numbers. The
envelopes follow signal-cli's JsonReaction / JsonDataMessage /
JsonSyncDataMessage records.
"""

from __future__ import annotations

import asyncio
import json
import time
import types

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group as sg
from alice_speaking import signal_reactions as sr
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import (
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)
from alice_speaking.infra.signal_rpc import SignalRPC, _parse_envelope
from alice_speaking.signal_dispatch import ForwardRule, SignalDispatchConfig
from alice_speaking.transports.base import ChannelRef, OutboundMessage

GID = "ZXhhbXBsZS1ncm91cC1pZC1mb3ItdGVzdHM="
GROUP = f"group:{GID}"
ACCOUNT = "+15555550110"
OWNER = "+15555550100"
FRIEND = "+15555550101"  # may talk to Alice directly
RELAYED = "+15555550103"  # belongs to another household's Alice
BLOCKED = "+15555550104"
CASEY = "+15555550120"  # only known from the group
UP = "👍"


@pytest.fixture(autouse=True)
def _daytime(monkeypatch):
    monkeypatch.setattr(sg, "in_group_quiet_hours", lambda now=None: False)
    monkeypatch.setattr(sr, "SETTLE_S", 0.01)


class FakeSignal:
    account = ACCOUNT

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.reactions: list[tuple] = []
        self.lines: list[str] = []
        self.next_ts = 0

    async def receive(self):
        lines, self.lines = self.lines, []
        for line in lines:
            env = _parse_envelope(line, account=None)
            if env is not None:
                yield env

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))
        return [self.next_ts]

    async def send_reaction(self, *, recipient, target_author, target_timestamp, emoji):
        self.reactions.append((recipient, target_author, target_timestamp, emoji))

    async def start_typing(self, recipient):
        pass

    async def stop_typing(self, recipient):
        pass

    async def aclose(self):
        pass


def _person(pid: str, name: str, number: str, allowed: bool = True) -> PrincipalRecord:
    return PrincipalRecord(
        id=pid,
        display_name=name,
        channels=[PrincipalChannel("signal", number, preferred=True)],
        allowed=allowed,
    )


def _daemon(cfg, monkeypatch) -> SpeakingDaemon:
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: FakeSignal())
    cfg.signal_groups = (GID,)
    cfg.signal_dispatch = SignalDispatchConfig(
        forwards=(
            ForwardRule(frozenset({RELAYED}), "http://127.0.0.1:1", "elsewhere"),
        )
    )
    d = SpeakingDaemon(cfg)
    d.address_book = AddressBook(
        [
            _person("owner", "Owner", OWNER),
            _person("friend", "Robin", FRIEND),
            _person("relayed", "Sam", RELAYED),
            _person("blocked", "Blocked", BLOCKED, allowed=False),
        ]
    )
    d._personae = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Owner"),
        agent=types.SimpleNamespace(name="Alice"),
    )
    return d


NOW = int(time.time() * 1000)


def _line(source, ts, *, name="Casey", group=False, **data) -> str:
    if group:
        data["groupInfo"] = {"groupId": GID, "groupName": "Example", "type": "DELIVER"}
    return json.dumps(
        {
            "envelope": {
                "source": source,
                "sourceNumber": source,
                "sourceName": name,
                "timestamp": ts,
                "dataMessage": {"timestamp": ts, "message": None, **data},
            }
        }
    )


def _reaction(target_ts, emoji=UP, author=ACCOUNT, remove=False) -> dict:
    return {
        "emoji": emoji,
        "targetAuthor": author,
        "targetAuthorNumber": author,
        "targetAuthorUuid": None,
        "targetSentTimestamp": target_ts,
        "isRemove": remove,
    }


def _react(source, ts, target_ts, *, group=False, **kw) -> str:
    return _line(source, ts, group=group, reaction=_reaction(target_ts, **kw))


def _alice_says(d, chat, text, ts=NOW - 60_000) -> None:
    d.signal.next_ts = ts
    ref = ChannelRef(transport="signal", address=chat, durable=True)
    asyncio.run(d.signal_transport.send(OutboundMessage(destination=ref, text=text)))
    d.signal.sent.clear()


def _receive(d, *lines) -> list:
    """Feed envelopes in; the events that would start a turn."""
    d.signal.lines = list(lines)
    t = d.signal_transport
    t._settle_now = asyncio.Event()  # each call has its own event loop

    async def go():
        await t._produce(_dispatch_module.DaemonContext(d))
        while t._settle_tasks:
            await asyncio.sleep(0.005)

    asyncio.run(go())
    out = []
    while not d.signal_transport._inbox.empty():
        out.append(d.signal_transport._inbox.get_nowait())
    return out


def _run(d, monkeypatch, events) -> tuple[list[str], list[str]]:
    """Run one turn; the prompts the model saw, and the logged event kinds."""
    prompts: list[str] = []

    async def fake_query(*, prompt, options):
        if isinstance(prompt, str):
            prompts.append(prompt)
        else:
            async for m in prompt:
                prompts.append(m["message"]["content"])
                break  # the stream stays open for the whole turn
        yield AssistantMessage(content=[TextBlock(text="Noted.")], model="claude-test")
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            usage={"input_tokens": 1},
            result=None,
        )

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))
    batch = d.signal_transport._claim_reactions(events)
    asyncio.run(_dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), batch))
    kinds = [
        json.loads(x)["event"]
        for x in d.cfg.event_log_path.read_text().splitlines()
        if x.strip()
    ]
    return prompts, kinds


# ------------------------------------------------------------- parsing


def test_parse_reaction_in_a_direct_chat_and_in_a_group():
    env = _parse_envelope(_react(OWNER, 20, 10))
    assert (env.source, env.timestamp, env.body, env.group_id) == (OWNER, 20, "", None)
    r = env.reaction
    assert (r.emoji, r.target_authors, r.target_timestamp, r.removed) == (UP, (ACCOUNT,), 10, False)
    env = _parse_envelope(_react(CASEY, 21, 10, group=True, remove=True))
    assert env.group_id == GID and env.reaction.removed is True


@pytest.mark.parametrize("bad", ["x", {"emoji": UP}, {"emoji": UP, "targetSentTimestamp": "10"}])
def test_malformed_reactions_are_ignored(bad):
    assert _parse_envelope(_line(OWNER, 20, reaction=bad)) is None


def _sync(dest: str) -> str:
    sent = {"destination": dest, "destinationNumber": dest, "timestamp": 20, "message": None}
    return json.dumps(
        {
            "envelope": {
                "source": OWNER,
                "sourceNumber": OWNER,
                "timestamp": 20,
                "syncMessage": {"sentMessage": {**sent, "reaction": _reaction(10, author=OWNER)}},
            }
        }
    )


def test_reaction_synced_from_the_owners_phone_in_note_to_self(tmp_path):
    env = _parse_envelope(_sync(OWNER), account=OWNER)
    assert env.from_self_sync and env.reaction.target_timestamp == 10
    assert _parse_envelope(_sync(FRIEND), account=OWNER) is None  # not a chat with Alice
    rpc = SignalRPC("http://127.0.0.1:1", OWNER, tmp_path / "l", tmp_path / "o", note_to_self=True)
    assert rpc._allow_self_note(env)
    rpc._sent_ts.append(20)  # her own reaction coming back
    assert not rpc._allow_self_note(env)


@pytest.mark.parametrize("emoji", [UP, "👍🏽", "❤️", "👨‍👩‍👧", "1️⃣", "ℹ️", "🇨🇦"])
def test_emoji_pass_through(emoji):
    assert sr.clean_emoji(emoji) == emoji


@pytest.mark.parametrize("raw", ["", None, "yes", "👍 do it", "👍\n[x]", "@/etc/x👍", "👍" * 40, "👍‮"])
def test_anything_else_in_the_emoji_field_is_not_repeated(raw):
    assert sr.clean_emoji(raw) == "an emoji"


# ------------------------------------------------------- shown as context


def test_dm_reaction_starts_no_turn_and_is_shown_once_in_the_next(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, "The porch light is off.")
    assert _receive(d, _react(OWNER, NOW, NOW - 60_000)) == []
    assert d.signal.reactions == [] and d.signal.sent == []

    [prompt], _ = _run(d, monkeypatch, _receive(d, _line(OWNER, NOW + 1, message="morning")))
    assert f'Owner reacted {UP} to your message: "The porch light is off."' in prompt
    [prompt], _ = _run(d, monkeypatch, _receive(d, _line(OWNER, NOW + 2, message="again")))
    assert "reacted" not in prompt


def test_unseen_reaction_survives_a_reload(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, "Done.")
    _receive(d, _react(OWNER, NOW, NOW - 60_000))
    d = _daemon(cfg, monkeypatch)
    [prompt], _ = _run(d, monkeypatch, _receive(d, _line(OWNER, NOW + 1, message="hi")))
    assert f'Owner reacted {UP} to your message: "Done."' in prompt


def test_reaction_stays_in_its_own_chat(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, "Your appointment moved.")
    _receive(d, _react(OWNER, NOW, NOW - 60_000))
    [prompt], _ = _run(d, monkeypatch, _receive(d, _line(FRIEND, NOW + 1, message="hi")))
    assert "reacted" not in prompt and "appointment" not in prompt


def test_unknown_target_is_an_earlier_message(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _receive(d, _react(OWNER, NOW, 5), _react(OWNER, NOW + 1, 6, author=OWNER))
    block = d.signal_transport.take_reaction_context(OWNER)
    assert f"Owner reacted {UP} to an earlier message of yours (" in block
    assert f"Owner reacted {UP} to an earlier message (" in block


def test_group_reaction_is_shown_then_kept_in_the_history(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    said = _receive(
        d,
        _line(CASEY, NOW - 5000, group=True, message="Look at @notes/plan.md"),
        _react(OWNER, NOW - 4000, NOW - 5000, group=True, author=CASEY, emoji="😂"),
        _react(CASEY, NOW - 3000, NOW - 5000, group=True, author=CASEY),
    )
    assert said == []
    ask = _receive(d, _line(CASEY, NOW, group=True, message="Alice, you there?"))
    [prompt], _ = _run(d, monkeypatch, ask)
    # The excerpt is somebody's text: the harness must not load files from it.
    assert """Owner reacted 😂 to Casey's message: "Look at @ notes/plan.md\"""" in prompt
    assert f"Casey reacted {UP} to their own message" in prompt
    assert prompt.count("reacted 😂") == 1

    d = _daemon(cfg, monkeypatch)  # the history outlives a reload
    ask = _receive(d, _line(CASEY, NOW + 30_000, group=True, message="Alice?"))
    [prompt], _ = _run(d, monkeypatch, ask)
    assert "since your last turn" not in prompt
    assert prompt.count("Owner: reacted 😂 to Casey's message") == 1


def test_reaction_does_not_end_the_exchange_for_a_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, GROUP, "Dinner is at six.")
    d.signal_transport.group_history.add(GID, "Owner", "reacted", at=time.time(), reaction=True)
    env = _parse_envelope(_line(CASEY, int(time.time() * 1000) + 50, group=True, message="Great, thanks"))
    assert d.signal_transport._is_follow_up(env, "Casey")


def test_reaction_taken_back_or_changed_before_she_saw_it(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, "Done.")
    _alice_says(d, OWNER, "Also done.", NOW - 50_000)
    _receive(
        d,
        _react(OWNER, NOW, NOW - 60_000),
        _react(OWNER, NOW + 1, NOW - 60_000, remove=True),
        _react(OWNER, NOW + 2, NOW - 50_000),
        _react(OWNER, NOW + 3, NOW - 50_000, emoji="🎉"),
    )
    block = d.signal_transport.take_reaction_context(OWNER)
    assert block.count("\n- ") == 1 and "Owner reacted 🎉" in block


def test_reaction_taken_back_after_she_saw_it_is_mentioned(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, "Done.")
    _receive(d, _react(OWNER, NOW, NOW - 60_000))
    d.signal_transport.take_reaction_context(OWNER)
    _receive(d, _react(OWNER, NOW + 1, NOW - 60_000, remove=True))
    assert f"Owner took back their {UP} on your message" in (
        d.signal_transport.take_reaction_context(OWNER)
    )


@pytest.mark.parametrize("source", [CASEY, BLOCKED, RELAYED])
def test_direct_reactions_from_others_leave_nothing_behind(cfg, monkeypatch, source):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, source, "Shall I go ahead?")
    assert _receive(d, _react(source, NOW, NOW - 60_000)) == []
    assert d.signal_transport.take_reaction_context(source) == ""
    assert d.signal_transport.reactions._s.pending == []


def test_group_reactions_need_an_allowed_group_and_person(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _receive(d, _react(BLOCKED, NOW, 5, group=True))
    cfg.signal_groups = ()
    _receive(d, _react(OWNER, NOW + 1, 5, group=True))
    assert d.signal_transport.reactions._s.pending == []


# ------------------------------------------- a reaction that is an answer

ASK = "Want me to order the filters?"


@pytest.mark.parametrize("who, name", [(OWNER, "Owner"), (FRIEND, "Robin")])
def test_dm_reaction_to_a_question_starts_a_turn(cfg, monkeypatch, who, name):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, who, ASK)
    [ev] = _receive(d, _react(who, NOW, NOW - 60_000))
    prompts, kinds = _run(d, monkeypatch, [ev])
    [prompt] = prompts
    assert f'reacted {UP} to your message: "{ASK}"' in prompt
    assert "still needs a yes in words" in prompt
    assert prompt.count(ASK) == 1  # not repeated as context
    # Quiet end: no apology, no emoji on the reaction.
    assert "silent_turn" in kinds and "missed_reply" not in kinds
    assert d.signal.sent == [] and d.signal.reactions == []
    assert d.signal_transport.take_reaction_context(who) == ""


def test_group_only_the_owners_reaction_starts_a_turn(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, GROUP, ASK)
    assert _receive(d, _react(CASEY, NOW, NOW - 60_000, group=True)) == []
    assert _receive(d, _react(FRIEND, NOW + 1, NOW - 60_000, group=True)) == []
    [ev] = _receive(d, _react(OWNER, NOW + 2, NOW - 60_000, group=True))
    assert ev.actionable
    [prompt], kinds = _run(d, monkeypatch, [ev])
    assert f'reacted {UP} to your message: "{ASK}"' in prompt
    assert f"Casey reacted {UP}" in prompt and "not a go-ahead" in prompt
    assert "signal_group_no_reply" not in kinds
    assert d.signal.sent == [] and d.signal.reactions == []


def test_group_question_for_somebody_else_is_not_the_owners_to_answer(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _receive(d, _line(CASEY, NOW - 90_000, group=True, message="hello all"))
    _alice_says(d, GROUP, "Casey, can you bring chips?")
    assert _receive(d, _react(OWNER, NOW, NOW - 60_000, group=True)) == []


@pytest.mark.parametrize("group", [False, True])
def test_no_turn_once_it_was_answered_in_words(cfg, monkeypatch, group):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, GROUP if group else OWNER, ASK)
    _receive(d, _line(OWNER, NOW - 1000, group=group, message="yes, go"))
    assert _receive(d, _react(OWNER, NOW, NOW - 60_000, group=group)) == []


def test_no_turn_for_an_old_question_or_a_statement(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    old = NOW - 25 * 3600 * 1000
    _alice_says(d, OWNER, ASK, old)
    _alice_says(d, OWNER, "All set.")
    assert _receive(d, _react(OWNER, NOW, old), _react(OWNER, NOW + 1, NOW - 60_000)) == []
    assert d.signal_transport.take_reaction_context(OWNER).count("\n- ") == 2


MEANS = {"👎": "hold off", "🤔": "explain it better"}


@pytest.mark.parametrize("emoji", ["👎", "👎🏿", "🤔"])
@pytest.mark.parametrize("group", [False, True])
def test_owner_thumbs_down_or_puzzled_starts_a_turn_on_any_message(cfg, monkeypatch, emoji, group):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, GROUP if group else OWNER, "I moved the meeting to noon.")
    [ev] = _receive(d, _react(OWNER, NOW, NOW - 60_000, group=group, emoji=emoji))
    [prompt], kinds = _run(d, monkeypatch, [ev])
    assert f'reacted {emoji} to your message: "I moved the meeting to noon."' in prompt
    assert MEANS[sr.plain(emoji)] in prompt
    assert "missed_reply" not in kinds and d.signal.sent == [] == d.signal.reactions


def test_only_the_owner_starts_a_turn_that_way(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    for chat in (FRIEND, GROUP):
        _alice_says(d, chat, ASK)
    lines = [
        _react(who, NOW + i, NOW - 60_000, group=group, emoji=emoji)
        for i, (who, group, emoji) in enumerate(
            (who, group, emoji)
            for who, group in [(FRIEND, False), (FRIEND, True), (CASEY, True)]
            for emoji in ("👎", "🤔")
        )
    ]
    assert _receive(d, *lines) == []


@pytest.mark.parametrize("emoji", ["❤️", "😂", "🎉", "👀"])
def test_other_reactions_to_a_question_start_nothing(cfg, monkeypatch, emoji):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    assert _receive(d, _react(OWNER, NOW, NOW - 60_000, emoji=emoji)) == []
    assert f"reacted {emoji}" in d.signal_transport.take_reaction_context(OWNER)


def test_skin_tones_count_as_the_plain_thumbs_up(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    [ev] = _receive(d, _react(OWNER, NOW, NOW - 60_000, emoji="👍🏽"))
    assert d.signal_transport._claim_reactions([ev]) == [ev]
    # Same answer in another tone: no second turn.
    assert _receive(d, _react(OWNER, NOW + 1, NOW - 60_000)) == []


def test_reaction_taken_back_or_changed_within_the_wait_does_not_count(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    back = _react(OWNER, NOW + 1, NOW - 60_000, remove=True)
    assert _receive(d, _react(OWNER, NOW, NOW - 60_000), back) == []
    changed = _react(OWNER, NOW + 3, NOW - 60_000, emoji="👎")
    [ev] = _receive(d, _react(OWNER, NOW + 2, NOW - 60_000), changed)
    assert ev.reaction.emoji == "👎"


def test_words_within_the_wait_take_over(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    [ev] = _receive(
        d,
        _react(OWNER, NOW, NOW - 60_000),
        _line(OWNER, NOW + 1, message="yes but the cheap ones"),
    )
    assert ev.reaction is None
    [prompt], _ = _run(d, monkeypatch, [ev])
    assert f"Owner reacted {UP} to your message" in prompt and "cheap ones" in prompt


def test_reload_during_the_wait_does_not_lose_the_reaction(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    monkeypatch.setattr(sr, "SETTLE_S", 60)
    _alice_says(d, OWNER, ASK)

    async def go():  # orderly shutdown: the turn still runs
        d.signal.lines = [_react(OWNER, NOW, NOW - 60_000)]
        t = d.signal_transport
        await t._produce(_dispatch_module.DaemonContext(d))
        drain = asyncio.create_task(t.drain())
        ev = await asyncio.wait_for(t._inbox.get(), 5)
        t._inbox.task_done()
        await drain
        return ev

    assert asyncio.run(go()).reaction is not None

    d.signal_transport._settle_now.clear()
    _alice_says(d, OWNER, "Shall I book it?", NOW - 30_000)
    d.signal.lines = [_react(OWNER, NOW + 1, NOW - 30_000)]
    asyncio.run(d.signal_transport._produce(_dispatch_module.DaemonContext(d)))
    d = _daemon(cfg, monkeypatch)  # killed: shown as context
    assert "Shall I book it?" in d.signal_transport.take_reaction_context(OWNER)


def test_consumer_skips_a_reaction_withdrawn_while_queued(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    ran = []

    async def handle(ctx, batch):
        ran.append(batch)

    monkeypatch.setattr(_dispatch_module, "handle_signal", handle)

    async def go():
        t, ctx = d.signal_transport, _dispatch_module.DaemonContext(d)
        d.signal.lines = [_react(OWNER, NOW, NOW - 60_000)]
        await t._produce(ctx)
        await asyncio.wait(set(t._settle_tasks))
        assert t._inbox.qsize() == 1
        d.signal.lines = [_react(OWNER, NOW + 1, NOW - 60_000, remove=True)]
        await t._produce(ctx)
        task = asyncio.create_task(t._consume(ctx))
        await asyncio.wait_for(t._inbox.join(), 5)
        task.cancel()

    asyncio.run(go())
    assert ran == [] and d._inbound_journal.load_all() == []


def test_answer_whose_turn_never_ran_is_recovered_once(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    _alice_says(d, OWNER, ASK)
    _receive(d, _react(OWNER, NOW, NOW - 60_000))
    [rec] = d._inbound_journal.load_all()
    assert ASK in rec["text"] and "yes in words" in rec["text"]
    d = _daemon(cfg, monkeypatch)
    assert d.signal_transport.take_reaction_context(OWNER) == ""


def test_question_written_during_a_reaction_turn_still_counts(cfg, monkeypatch):
    d = _daemon(cfg, monkeypatch)
    channel = ChannelRef(transport="signal", address=OWNER, durable=True)
    d._react_target = (channel, OWNER, 0)
    with pytest.raises(RuntimeError, match="no message to react to"):
        asyncio.run(d._react("❤️"))
    [late] = _receive(d, _line(OWNER, NOW, message="and what time is it?"))

    async def read():
        d._mid_turn_delivered(f"signal:{OWNER}", [("x", late, "e1")], "inbox")
        await asyncio.sleep(0)

    asyncio.run(read())
    assert d._turn_unanswered_ask and d._react_target[2] == NOW


def test_long_question_is_quoted_from_its_end_and_log_stays_small(tmp_path):
    path = tmp_path / "r.json"
    rl = sr.ReactionLog(path)
    for i in range(100):
        rl.sent("a", i, "word " * 200 + "Shall I?")
    assert rl.find_sent("a", 99) and rl.find_sent("a", 0) is None
    r = sr.Reaction("a", "b", "Bo", UP, 99, 100)
    assert 'Shall I?"]' in sr.turn_text(r, rl.find_sent("a", 99).text)
    path.write_text("{broken")
    assert sr.ReactionLog(path).take("a") == []
