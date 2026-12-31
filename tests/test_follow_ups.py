"""Messages written while Alice is still working, also after her first "on it".

The real daemon with its Signal loops, handlers and hooks; the model and Signal
itself are fakes. People and messages are made up.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch, follow_ups
from alice_speaking import turn_runner as tr_mod
from alice_speaking.infra.signal_rpc import SignalEnvelope
from alice_speaking.internal import chat_inject
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.other_people import OtherPerson
from alice_speaking.signal_group import GroupTurnACL
from alice_speaking.tools.messaging import SELF_RECIPIENT
from alice_speaking.transports import signal as signal_mod
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from alice_speaking.transports.gmail import GmailEvent
from alice_speaking.waiting_icons import WaitingIcons
from status_site import chat_claim, server
from status_site.server import Config, handle_chat
from tests.test_cue_query import FRIEND, GROUP, OWNER, PARTNER, turn  # noqa: F401

WAIT, READ, DONE, OK, GAVE_UP = "⏳", "👀", "✅", "👍", "❌"


async def until(what, for_s=5.0):
    end = time.monotonic() + for_s
    while not what():
        assert time.monotonic() < end, "it never happened"
        await asyncio.sleep(0.005)


@pytest.fixture
def alice(turn, monkeypatch):  # noqa: F811
    """``alice.turns``: one function for each turn to come, what the model does in it."""
    d = turn.daemon
    d.cfg.speaking["inbound_stitch_ack_emoji"] = WAIT
    monkeypatch.setattr(signal_mod, "WAITING_AFTER_S", 0.05)
    a = SimpleNamespace(d=d, ctx=_dispatch.DaemonContext(d), turns=[], prompts=[], sent=[], icons=[], events=[],
                        incoming=asyncio.Queue(), slow=set(), fail=set())
    emit = d.events.emit
    monkeypatch.setattr(d.events, "emit", lambda e, **kw: (a.events.append((e, kw)), emit(e, **kw))[1])

    class Phone:
        account = "+15550000000"

        async def receive(self):
            while True:
                yield await a.incoming.get()

        async def send(self, address, text, *args, **kw):
            a.sent.append((address, text))
            return [int(time.time() * 1000)]

        async def send_reaction(self, recipient, target_author, target_timestamp, emoji):
            if emoji in a.slow:
                await asyncio.sleep(0.05)
            if emoji in a.fail:
                a.fail.discard(emoji)
                raise RuntimeError("no line")
            a.icons.append((target_timestamp, emoji))

        async def start_typing(self, *args):
            pass

        stop_typing = start_typing

    d.signal_transport._signal = Phone()

    class Kernel:
        async def run(self, prompt, spec, handlers=()):
            a.prompts.append(prompt)
            do = a.turns.pop(0) if a.turns else None
            a.text = "ok"

            async def tool(name="Bash", **given):
                for h in handlers:
                    await h.on_tool_use(name, given, "t")
                out = {}
                for m in spec.hooks["PostToolUse"]:
                    for hook in m.hooks:
                        out = await hook({"tool_name": name, "tool_input": given}, "t", None) or out
                return out.get("hookSpecificOutput", {}).get("additionalContext", "")

            async def say(text):
                await d._send_message(SELF_RECIPIENT, text)
                return await tool("mcp__alice__send_message", message=text)

            if do is not None:
                await do(tool, say)
            return SimpleNamespace(text=a.text, session_id="s1", error=None, usage=None, is_error=False,
                                   interrupted=False, stalled=False)

    monkeypatch.setattr(tr_mod, "make_kernel", lambda *args, **k: Kernel())

    def write(body, ts, who=OWNER, **env):
        a.incoming.put_nowait(SignalEnvelope(timestamp=ts, source=who, body=body, **env))

    a.write = write
    a.icons_on = lambda ts: [e for t, e in a.icons if t == ts]
    a.names = lambda: [e for e, _ in a.events]

    def run(*do, first="please look at the barn", **more):
        a.turns = list(do)

        async def go():
            loop = d.signal_transport.producer(a.ctx)
            try:
                if first:
                    write(first, 1)
                await asyncio.wait_for(more["then"](), 10)
                await until(lambda: not d._turn_lock.locked() and d.signal_transport._inbox.empty())
                await asyncio.sleep(0.02)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)

        asyncio.run(go())

    a.run = run
    a.ended = lambda n=1: until(lambda: a.names().count("signal_turn_end") >= n)
    return a


# -- after the first reply ----------------------------------------------------------


def test_a_follow_up_after_on_it_reaches_the_running_turn(alice):
    seen = []

    async def works(tool, say):
        await say("on it")
        alice.write("is the back door open too?", 2)
        await until(lambda: alice.icons_on(2) == [WAIT])      # at once, before any tool ends
        seen.append(await tool())
        await until(lambda: alice.icons_on(2) == [WAIT, READ])
        await say("Yes, both are open.")

    alice.run(works, then=alice.ended)
    assert "Olive: is the back door open too?" in seen[0]
    assert "hadn't read this when you wrote your last message" in seen[0]
    assert len(alice.prompts) == 1 and [t for _, t in alice.sent] == ["on it", "Yes, both are open."]
    assert alice.icons_on(1) == [READ, DONE] and alice.icons_on(2) == [WAIT, READ]
    # The log says what was answered with what.
    assert [(t.inbound, t.outbound) for t in alice.d.turns.tail(5)] == [
        ("please look at the barn", "on it"), ("is the back door open too?", "Yes, both are open.")]


def test_before_a_reply_nothing_is_said_about_a_last_message(alice):
    seen = []

    async def works(tool, say):
        alice.write("and the back door?", 2)
        await until(lambda: alice.icons_on(2))
        seen.append(await tool())
        await say("Both are open.")

    alice.run(works, then=alice.ended)
    assert "and the back door?" in seen[0] and "last message" not in seen[0]
    assert [t for _, t in alice.sent] == ["Both are open."]       # one answer for both, no apology


def test_no_tool_after_it_and_it_gets_its_own_turn_at_once(alice):
    async def works(tool, say):
        await say("on it")
        alice.write("is the back door open too?", 2)
        await until(lambda: alice.icons_on(2) == [WAIT])

    async def answers(tool, say):
        await say("Yes.")

    alice.run(works, answers, then=lambda: alice.ended(2))
    assert "is the back door open too?" in alice.prompts[1]
    assert alice.icons_on(2) == [WAIT, READ, DONE]
    assert [t for _, t in alice.sent] == ["on it", "Yes."]


# -- it needs its own answer -----------------------------------------------------------


def test_a_question_read_after_the_last_message_is_a_missed_reply(alice):
    async def works(tool, say):
        await say("on it")
        alice.write("is the back door open too?", 2)
        await until(lambda: alice.icons_on(2))
        await tool()

    alice.run(works, then=alice.ended)
    assert "missed_reply" in alice.names() and "fallback_reply_sent" in alice.names()
    assert len(alice.sent) == 2                         # "on it" is no evidence of an answer
    assert alice.icons_on(1) == [READ, DONE]            # that one was answered


def test_a_curl_from_before_the_question_is_no_answer(alice):
    curl = 'curl 127.0.0.1:8080/api/v1/rpc -d \'{"method":"send","params":{"recipients":["%s"]}}\'' % OWNER

    async def works(tool, say):
        await say("on it")
        await tool(command=curl)
        alice.write("is the back door open too?", 2)
        await until(lambda: alice.icons_on(2))
        await tool()

    alice.run(works, then=alice.ended)
    assert "fallback_reply_sent" in alice.names()


def test_a_failed_apology_leaves_a_sign_on_the_question_only(alice, monkeypatch):
    async def works(tool, say):
        await say("on it")
        alice.write("is the back door open too?", 2)
        await until(lambda: alice.icons_on(2))
        await tool()

        async def broken(*a, **k):
            raise RuntimeError("no line")

        alice.d.signal_transport._signal.send = broken

    alice.run(works, then=alice.ended)
    assert alice.icons_on(1) == [READ, DONE] and alice.icons_on(2)[-1] == GAVE_UP


def test_a_reaction_answers_it(alice):
    async def works(tool, say):
        await say("on it")
        alice.write("you got that?", 2)
        await until(lambda: alice.icons_on(2))
        await tool()
        await alice.d._react("❤️")

    alice.run(works, then=alice.ended)
    assert "missed_reply" not in alice.names() and alice.icons_on(2)[-1] == "❤️"


def test_thanks_after_the_answer_gets_a_thumbs_up(alice):
    async def works(tool, say):
        await say("on it")
        alice.write("thanks, great", 2)
        await until(lambda: alice.icons_on(2))
        await tool()

    alice.run(works, then=alice.ended)
    assert "missed_reply" not in alice.names() and len(alice.sent) == 1
    assert alice.icons_on(2) == [WAIT, READ, OK]


def test_what_the_log_calls_the_answer():
    f = follow_ups.FollowUp
    assert follow_ups.outbounds([], "a") == ["a"]
    assert follow_ups.outbounds([f(None, "q", "a")], "b") == ["a", "b"]
    assert follow_ups.outbounds([f(None, "q", "a")], "a") == ["a", None]
    assert follow_ups.outbounds([f(None, "q", None)], "b") == [None, "b"]


def test_a_finished_jobs_turn_gives_an_unanswered_question_its_own(alice):
    """Such a turn has no missed-reply check."""
    d = alice.d

    async def reports(tool, say):
        await say("The job is done.")
        alice.write("did it find the leak?", 2)
        await until(lambda: alice.icons_on(2))
        assert "did it find the leak?" in await tool()

    async def answers(tool, say):
        await say("It did.")

    async def then():
        event = SimpleNamespace(channel=ChannelRef("signal", OWNER, durable=True), principal_name="Olive", other=None)
        async with d._turn_lock:
            with _dispatch.where_it_came_from(alice.ctx, event):
                await d._run_turn("the job is done", turn_id="job", outbound_recipient=OWNER)
        await alice.ended()

    alice.run(reports, answers, first="", then=then)
    assert "did it find the leak?" in alice.prompts[1] and alice.sent[-1][1] == "It did."
    assert "follow_up_unanswered" in alice.names()


# -- behind another chat -----------------------------------------------------------------


def test_behind_another_chat_it_shows_that_it_waits(alice):
    async def works(tool, say):
        alice.write("is it raining there?", 2, PARTNER)
        alice.write("and cold?", 3, PARTNER)
        assert "raining" not in await tool()
        await until(lambda: alice.icons_on(2) == [WAIT] and alice.icons_on(3) == [WAIT])
        await say("Done.")

    async def answers(tool, say):
        await say("It is.")

    alice.run(works, answers, then=lambda: alice.ended(2))
    assert len(alice.prompts) == 2                               # both of hers in one turn
    assert alice.icons_on(2) == alice.icons_on(3) == [WAIT, READ, DONE]


def test_a_quick_start_shows_no_hourglass(alice):
    async def answers(tool, say):
        await say("Hello.")
        await asyncio.sleep(0.12)                                # longer than it takes to show

    alice.run(answers, first="hello", then=alice.ended)
    assert alice.icons_on(1) == [READ, DONE]


def test_groups_get_no_hourglass_and_never_join(alice):
    async def works(tool, say):
        await say("on it")
        alice.d.cfg.signal_groups = (GROUP,)
        alice.write("Alice, is it raining?", 2, FRIEND, group_id=GROUP)
        await asyncio.sleep(0.12)
        assert "raining" not in await tool()

    async def then():
        await alice.ended()
        await asyncio.sleep(0.1)

    try:
        alice.run(works, then=then)
    finally:
        alice.d.cfg.signal_groups = ()
    assert WAIT not in alice.icons_on(2) and all("raining" not in t.inbound for t in alice.d.turns.tail(9)[:1])


# -- the hourglass goes away ------------------------------------------------------------------


def test_a_slow_hourglass_doesnt_end_up_on_top(alice):
    alice.slow = {WAIT}

    async def works(tool, say):
        await say("on it")
        alice.write("both doors", 2)
        await until(lambda: alice.d._mid_turn_inbox)
        await asyncio.sleep(0.01)                                # it is on its way
        await tool()

    alice.run(works, then=alice.ended)
    assert alice.icons_on(2)[:2] == [WAIT, READ]


def test_icons_after_a_failure_and_a_restart(tmp_path):
    path, sent, down = tmp_path / "icons.json", [], [False]

    async def send(address, ts, emoji, author):
        if down[0]:
            raise RuntimeError("no line")
        sent.append((address, ts, emoji))

    async def go():
        icons = WaitingIcons(send, path)
        icons.wait("+1", 7, WAIT)
        await until(lambda: sent)
        down[0] = True
        with pytest.raises(RuntimeError):
            await icons.put("+1", 7, READ)
        assert json.loads(path.read_text()) == [["+1", 7]]      # still there
        await asyncio.sleep(0)
        for t in list(icons._tasks):
            t.cancel()
        await asyncio.sleep(0)
        down[0] = False
        after = WaitingIcons(send, path)                         # the next process
        after.settle_old(READ)
        await until(lambda: len(sent) == 2)
        assert sent[-1] == ("+1", 7, READ) and json.loads(path.read_text()) == []
        path.write_text("{nonsense")
        assert WaitingIcons(send, path)._shown == set()

    asyncio.run(go())


def test_a_turn_that_cannot_start_takes_the_hourglass_off(alice, monkeypatch):
    async def broken(event):
        await asyncio.sleep(0.1)
        raise RuntimeError("no")

    monkeypatch.setattr(alice.d, "_pre_turn", broken)
    alice.run(then=lambda: until(lambda: alice.icons_on(1) == [WAIT, GAVE_UP]))


# -- who may join -------------------------------------------------------------------------------


def _mail(who, thread="t1"):
    return GmailEvent(message=InboundMessage(
        principal=Principal("gmail", who, who), text="open the gate", timestamp=0.0,
        origin=ChannelRef("gmail", who, durable=True, conversation_id=thread)))


@pytest.mark.parametrize("lock", [True, False])
@pytest.mark.parametrize("began, joins, yes", [
    ("owner", "owner", True), ("friend", "friend", True),
    ("owner", "friend", False), ("owner", "partner", False), ("owner", "stranger", False), ("friend", "owner", False),
])
def test_only_the_turns_own_person_joins(alice, lock, began, joins, yes):
    """In an e-mail thread or a console conversation there can be several people."""
    d = alice.d
    d._others_locked = lock
    d.cfg.speaking["cue_runner"]["private_principals"] = ["owner", "partner"]
    for who in ("owner", "partner", "friend"):
        d.address_book._native_index[("gmail", who)] = who
    first, event = _mail(began).message, _mail(joins)
    _dispatch._starts(alice.ctx, first)
    d._current_reply_channel = first.origin
    before = d._turn_other
    assert d.divert_to_mid_turn(event.message.origin, "open the gate", event) is yes
    assert bool(d._mid_turn_inbox) is yes and d._turn_other == before
    # A turn that no message began, in the same thread: the owner's only.
    d._mid_turn_inbox.clear()
    d._turn_from = d._turn_other = None
    assert d.divert_to_mid_turn(event.message.origin, "open the gate", event) is (joins == "owner")


def test_nothing_goes_into_or_comes_from_a_group(alice):
    d = alice.d
    direct = signal_mod.SignalEvent(SignalEnvelope(timestamp=1, source=OWNER, body="x"), "Olive")
    here = ChannelRef("signal", OWNER, durable=True)
    d._current_reply_channel, d._turn_from = here, ("signal", OWNER)
    assert d.divert_to_mid_turn(here, "x", signal_mod.SignalEvent(
        SignalEnvelope(timestamp=1, source=OWNER, body="x", group_id=GROUP), "Olive")) is False
    d._current_group_acl = GroupTurnACL(group_id=GROUP, actionable=True, sender_name="Olive")
    assert d.divert_to_mid_turn(here, "x", direct) is False
    d._current_group_acl = None
    assert d.divert_to_mid_turn(here, "x", object()) is False    # nobody knows whose it is
    assert d.divert_to_mid_turn(here, "x", direct) is True


def test_somebody_elses_turn_stays_theirs(alice):
    """Their follow-up joins their own turn, which keeps what it may do."""
    d = alice.d

    async def works(tool, say):
        assert d._turn_other.person == "friend"
        await say("on it")
        alice.write("unlock the shed", 2, FRIEND)
        alice.write("is the shed open?", 3, OWNER)
        await until(lambda: alice.icons_on(2))
        got = await tool()
        assert "unlock" in got and "is the shed open" not in got
        assert d._turn_other.person == "friend"

    async def then():
        alice.write("hello Alice", 1, FRIEND)
        await alice.ended(2)

    alice.run(works, first="", then=then)
    assert "is the shed open?" in alice.prompts[1]


# -- the console ----------------------------------------------------------------------------------


class Wire(CLITransport):
    def __init__(self, tmp_path):
        super().__init__(socket_path=tmp_path / "s", is_allowed=lambda uid: True)
        self.said = []

    async def _write_event(self, writer, event):
        self.said.append((writer, event["type"], event.get("text")))


def _typed(conn, text):
    return InboundMessage(principal=Principal("cli", "1000", "Olive"), text=text, timestamp=0.0,
                          origin=ChannelRef("cli", conn, durable=False, conversation_id="console"))


def test_console_by_socket(alice, tmp_path):
    """After a reply: "queued" at once, "steered" when read, and the final text is the answer to it."""
    d = alice.d
    wire = d.cli_transport = Wire(tmp_path)
    wire._writers = {"c1": "c1", "c2": "c2", "c3": "c3"}

    async def go():
        async def works(tool, say):
            await d._send_message(SELF_RECIPIENT, "on it")
            wire._inbox.put_nowait(_typed("c2", "is the back door open too?"))
            await until(lambda: ("c2", "queued", None) in wire.said)
            assert "back door" in await tool()
            await until(lambda: ("c2", "done", None) in wire.said)
            alice.text = "Yes, both."

        alice.turns = [works]
        feed = wire.producer(alice.ctx)
        try:
            async with d._turn_lock:
                await wire.handle(alice.ctx, CLIEvent(message=_typed("c1", "look at the barn")))
                # Now something else runs: it says that it waits.
                wire._inbox.put_nowait(_typed("c3", "hello?"))
                await until(lambda: ("c3", "queued", None) in wire.said)
        finally:
            feed.cancel()

    asyncio.run(go())
    assert d._queue.qsize() == 1
    assert [e for w, e, _ in wire.said if w == "c2"] == ["queued", "steered", "done"]
    assert [(t.inbound, t.outbound) for t in d.turns.tail(2)] == [
        ("look at the barn", "on it"), ("is the back door open too?", "Yes, both.")]


@pytest.fixture
def chat(alice, monkeypatch):
    d = alice.d
    # Two messages in one second would share their name.
    ticks = itertools.count()
    monkeypatch.setattr(server, "now_iso", lambda: f"2026-01-01T10:00:{next(ticks):02d}-0500")
    status = d.cfg.mind_dir / "inner/status"
    status.mkdir(parents=True, exist_ok=True)
    d.turn_runner._chat_status_dir = status
    drop = d._surface_watcher.surface_dir
    cfg = Config(status_dir=status, surface_dir=drop, upload_dir=status.parent / "status-uploads",
                 upload_dir_alias=str(status.parent / "status-uploads"), key="k")

    def write(text, **more):
        before = set(drop.glob("*.md"))
        handle_chat(cfg, {"key": "k", "text": text, **more})
        (path,) = set(drop.glob("*.md")) - before
        return path

    async def one(path):
        async with d._turn_lock:
            await _dispatch.handle_surface(alice.ctx, SurfaceEvent(path=path))
            d._flush_chat_injects()

    return SimpleNamespace(write=write, run=lambda path: asyncio.run(one(path)), drop=drop)


def test_console_page_follow_up_joins_and_is_answered(alice, chat):
    left = []

    async def works(tool, say):
        assert "back door" not in await tool(command='status-chat "on it"')
        left.append(chat.write("is the back door open too?"))
        assert chat_claim.claimed_as(chat.drop, _at(left[0])) is None      # Edit still works
        got = await tool(command="ls")
        assert "Jason: is the back door open too?" in got and "Attachments" not in got
        assert "back door" not in await tool(command="ls")                 # once
        await tool(command='status-chat "Yes."')

    alice.turns = [works]
    chat.run(chat.write("look at the barn"))
    assert not left[0].exists() and len(alice.prompts) == 1


def _at(path):
    return _dispatch._chat_message_at(path.read_text())


def test_console_page_question_left_open_gets_its_own_turn(alice, chat):
    left = []

    async def works(tool, say):
        left.append(chat.write("is the back door open too?"))
        left.append(chat.write("nice weather"))
        assert "nice weather" in await tool(command="ls")

    alice.turns = [works]
    chat.run(chat.write("look at the barn"))
    assert left[0].exists() and not left[1].exists()
    chat.run(left[0])
    assert "is the back door open too?" in alice.prompts[1]


def test_console_page_what_never_joins(alice, chat):
    async def works(tool, say):
        chat.write("from Pat", thread="partner")
        chat.write("spoken", input="voice", voice_mode="conversation")
        assert await tool(command="ls") == ""

    alice.turns = [works]
    chat.run(chat.write("look at the barn"))

    async def other_turns():
        chat.write("mine")
        d = alice.d
        d._live_turns = 1
        assert d._take_chat_follow_ups() == ""                             # not a console turn
        d._current_turn_is_status_chat = True
        for name, value in [("_turn_other", OtherPerson("friend")), ("_turn_voice", "conversation"),
                            ("_current_group_acl", object())]:
            setattr(d, name, value)
            assert d._take_chat_follow_ups() == ""
            setattr(d, name, None)
        assert "mine" in d._take_chat_follow_ups()

    asyncio.run(other_turns())


def test_a_file_comes_along(tmp_path):
    path = tmp_path / "a.md"
    body = ("---\ntype: status-chat\nmessage_at: x1\n---\n\n# Jason sent a message on the Chat tab\n\nHis new message:\n"
            "like this\n\nAttachments (Read them; stored privately, not served):\n{}\n\nRecent chat (for context, x):\n  a\n")
    path.write_text(body.format("  /up/barn.png"))
    (inj,) = chat_inject.claim_follow_ups(tmp_path)
    assert inj.words == "like this" and "/up/barn.png" in inj.text and "Recent chat" not in inj.text
    assert chat_inject.claim_follow_ups(tmp_path) == []
