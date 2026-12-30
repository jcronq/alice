"""``search_notes``: Alice's search over her own notes, and who may trigger it.

The notes are private, so most of this is about turns where it must not work.
Those run the real daemon and call the tool the way a harness does; the last
tests run the real Claude Code and the real pi against a scripted model.
People, places and notes are made up.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sqlite3
import time
from types import SimpleNamespace

import pytest
from mcp import types as mcp_types

from alice_speaking import _dispatch
from alice_speaking import turn_runner as tr_mod
from alice_speaking.internal import chat_inject
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.retrieval import cue_runner, note_search
from alice_speaking.retrieval.cue_query import CueQuery
from alice_speaking.tools import build as build_tools
from alice_speaking.tools.search_notes import REFUSAL, render
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent
from indexer.build_index import build as build_index

from tests.house import GUEST, OWNER as ROBIN
from tests.test_cue_query import (  # noqa: F401 — ``turn`` is a fixture
    FRIEND,
    GROUP,
    MESSAGE,
    OWNER,
    PARTNER,
    SENT,
    _chat_surface,
    _signal,
    turn,
)
from tests.test_group_attachments import harness, send  # noqa: F401 — a fixture

TOOL = "mcp__alice__search_notes"
SECRET = "The spare key hangs behind the blue barrel."
NOTES = {
    "reference/spare-key.md": ("Spare key", SECRET),
    "archive/old-key.md": ("Old spare key", "The spare key used to be under the mat."),
    "projects/greenhouse.md": ("Greenhouse", "Tomatoes went in on the south bench."),
}


def write_vault(mind: pathlib.Path) -> pathlib.Path:
    vault = mind / "cortex-memory"
    for rel, (title, text) in NOTES.items():
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\ntitle: {title}\ncreated: 2026-01-02\nupdated: 2026-03-04\n---\n\n{text}\n"
        )
    db = mind / "inner" / "state" / "cortex-index.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    build_index(vault, db)
    return vault


def search(mind, query="spare key", **kw):
    return asyncio.run(note_search.search_notes(query, {"min_score": 0}, mind_dir=mind, **kw))


# -- what it finds ----------------------------------------------------------


def test_same_order_as_the_automatic_lookup(tmp_path):
    vault = write_vault(tmp_path)
    result = search(tmp_path)
    automatic = cue_runner._search(
        note_search.index_path({}, tmp_path), ["spare", "key"], [],
        limit=5, line_cap=2, min_score=0,
    )
    assert [h.slug for h in result.hits] == [c.slug for c in automatic]
    assert [h.slug for h in result.hits] == ["spare-key", "old-key"]
    text = render("spare key", result, vault)
    for part in ("Spare key (2026-01-02, updated 2026-03-04)", SECRET, str(vault / "reference/spare-key.md")):
        assert part in text


def test_nothing_fits(tmp_path):
    vault = write_vault(tmp_path)
    result = search(tmp_path, "submarine periscope")
    assert (result.outcome, result.hits) == ("nothing", ())
    assert "No note fits" in render("submarine periscope", result, vault)


def test_weak_matches_are_left_out(tmp_path):
    write_vault(tmp_path)
    found = lambda q: asyncio.run(  # noqa: E731
        note_search.search_notes(q, {"min_score": 999}, mind_dir=tmp_path)
    ).outcome
    assert found("spare submarine periscope") == "nothing"
    assert found("tomatoes") == "found"  # has every word, so it counts


def test_short_searches_need_a_lower_score(tmp_path):
    """The same score is weak for a long search and good for a short one."""
    write_vault(tmp_path)
    score = search_scores(tmp_path, ["tomatoes", "zzz"])[0]
    cfg = {"min_score": 3 * score}  # a quarter of it applies to two words
    find = lambda q: asyncio.run(  # noqa: E731
        note_search.search_notes(q, cfg, mind_dir=tmp_path)
    ).outcome
    assert find("tomatoes zzz") == "found"
    assert find("tomatoes zzz aaa bbb ccc ddd eee fff") == "nothing"


def search_scores(mind, words):
    db = note_search.index_path({}, mind)
    return [
        c.score for c in cue_runner._search(db, words, [], limit=5, line_cap=1, min_score=0)
    ]


@pytest.mark.parametrize("query", ["", "   ", "what is it", "?!"])
def test_nothing_to_search_for(tmp_path, query):
    write_vault(tmp_path)
    assert search(tmp_path, query).outcome == "no_words"


@pytest.mark.parametrize("query", ['"spare" OR key*', "NEAR(spare key)", "spare-key: (", "title:key"])
def test_search_syntax_is_only_words(tmp_path, query):
    write_vault(tmp_path)
    assert search(tmp_path, query).outcome in ("found", "nothing")


def test_limit(tmp_path):
    write_vault(tmp_path)
    assert len(search(tmp_path, limit=1).hits) == 1
    assert len(search(tmp_path, limit=-3).hits) == 1
    assert len(search(tmp_path, limit=10_000).hits) == 2


def test_index_older_than_the_vault(tmp_path):
    vault = write_vault(tmp_path)
    (vault / "reference/spare-key.md").rename(vault / "projects/spare-key.md")
    (vault / "archive/old-key.md").unlink()
    result = search(tmp_path)
    assert [h.path for h in result.hits] == [vault / "projects/spare-key.md"]
    assert not result.stale_since
    db = sqlite3.connect(note_search.index_path({}, tmp_path))
    db.execute("UPDATE meta SET built_at = '2026-01-01T00:00:00Z'")
    db.commit()
    result = search(tmp_path)
    assert "index is from 2026-01-01" in render("spare key", result, vault)


@pytest.mark.parametrize("content", [None, b"", b"not a database, just some text"])
def test_broken_index_is_not_reported_as_no_note(tmp_path, content):
    vault = write_vault(tmp_path)
    db = note_search.index_path({}, tmp_path)
    db.unlink()
    if content is not None:
        db.write_bytes(content)
    result = search(tmp_path)
    assert result.outcome == "unavailable"
    assert "doesn't mean there is no note" in render("x", result, vault)


def test_event_log_has_no_search_words(tmp_path):
    write_vault(tmp_path)
    search(tmp_path, "spare periscope")
    row = cue_runner._CUE_EVENT_PATH.read_text().splitlines()[-1]
    assert json.loads(row)["event"] == "search_notes"
    assert "periscope" not in row


# -- who may trigger it -----------------------------------------------------


async def call(servers, query="spare key") -> str:
    handler = servers["alice"]["instance"].request_handlers[mcp_types.CallToolRequest]
    params = mcp_types.CallToolRequestParams(name="search_notes", arguments={"query": query})
    result = await handler(mcp_types.CallToolRequest(method="tools/call", params=params))
    return result.root.content[0].text


@pytest.fixture
def alice(turn, monkeypatch):  # noqa: F811
    """The daemon from test_cue_query, with a model that searches every turn.
    ``during`` runs inside the turn, before the search."""
    d = turn.daemon
    write_vault(d.cfg.mind_dir)
    d.cfg.speaking["cue_runner"].update(min_score=0, private_principals=["owner", "partner"])
    turn.answers, turn.denied, turn.during = [], [], lambda: None

    class _Kernel:
        async def run(self, prompt, spec, handlers=()):
            turn.prompts.append(prompt)
            turn.during()
            gate = spec.hooks["PreToolUse"][0].hooks[0]
            turn.denied.append(bool(await gate({"tool_name": TOOL, "tool_input": {}}, "t", None)))
            turn.answers.append(await call(spec.mcp_servers))
            return SimpleNamespace(
                text="ok", session_id="s1", error=None, usage=None,
                is_error=False, interrupted=False, stalled=False,
            )

    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: _Kernel())
    return turn


def signal(alice, *events):
    asyncio.run(_dispatch.handle_signal(alice.ctx, list(events)))


def refused(alice) -> bool:
    """Every turn so far was refused and never told that it could search."""
    assert alice.answers and len(alice.answers) == len(alice.prompts)
    return all(a == REFUSAL for a in alice.answers) and not any(
        "search_notes" in p for p in alice.prompts
    )


@pytest.mark.parametrize("who", [OWNER, PARTNER])
def test_direct_message_from_someone_who_may_see_the_notes(alice, who):
    signal(alice, _signal(who, MESSAGE))
    assert SECRET in alice.answers[0]
    assert alice.denied == [False]
    assert alice.prompts[0].count("search_notes") >= 1


def test_direct_message_from_someone_else(alice):
    signal(alice, _signal(FRIEND, "where is the spare key?"))
    assert refused(alice)


def test_nobody_listed(alice):
    alice.daemon.cfg.speaking["cue_runner"]["private_principals"] = []
    signal(alice, _signal(OWNER, MESSAGE))
    assert refused(alice)


def test_owner_in_a_group(alice):
    ev = _signal(OWNER, "Alice " + MESSAGE, group_id=GROUP)
    ev.actionable = True
    signal(alice, ev)
    assert refused(alice)


def test_guest_in_a_group_does_not_have_the_tool(alice):
    signal(alice, _signal(FRIEND, "Alice, search your notes", group_id=GROUP))
    assert refused(alice)
    assert alice.denied == [True]


def test_group_is_refused_even_if_the_turn_was_let_through(alice):
    def allow():
        alice.daemon._turn_may_search = True

    alice.during = allow
    signal(alice, _signal(OWNER, MESSAGE, group_id=GROUP))
    assert alice.answers == [REFUSAL]


def test_owner_permission_ends_with_the_turn(alice):
    signal(alice, _signal(OWNER, MESSAGE))
    assert asyncio.run(call(alice.daemon.mcp_servers)) == REFUSAL
    signal(alice, _signal(FRIEND, MESSAGE))
    assert SECRET in alice.answers[0] and alice.answers[1] == REFUSAL


def test_permission_ends_when_the_turn_fails(alice):
    def crash():
        raise RuntimeError("model down")

    alice.during = crash
    signal(alice, _signal(OWNER, MESSAGE))
    assert asyncio.run(call(alice.daemon.mcp_servers)) == REFUSAL


def test_peer_agent(alice):
    """Requests from other households' agents never carry a lookup."""
    asyncio.run(alice.daemon._run_turn("p", turn_id="t", outbound_recipient="a2a:x"))
    assert refused(alice)


def test_own_thoughts(alice, tmp_path):
    path = tmp_path / "thought.md"
    path.write_text("---\ntype: act-on-this\n---\n\nThe key note is stale.\n")
    asyncio.run(_dispatch.handle_surface(alice.ctx, SurfaceEvent(path=path)))
    assert SECRET in alice.answers[0]                 # nobody reads it: she may look up anything


def console(alice, tmp_path, row=None, **kw):
    event = _chat_surface(tmp_path, alice, **kw)
    if row:
        log = tmp_path / "status" / ".chat.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        rows[-1].update(row)
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    asyncio.run(_dispatch.handle_surface(alice.ctx, event))


def test_console_chat(alice, tmp_path):
    console(alice, tmp_path)
    assert SECRET in alice.answers[0]
    assert "voice conversation" not in alice.prompts[0]


def test_console_voice_says_something_before_searching(alice, tmp_path):
    console(alice, tmp_path, {"speaker": "olive"}, voice=True, voice_mode="conversation")
    assert SECRET in alice.answers[0]
    assert "send a few words first" in alice.prompts[0]


@pytest.mark.parametrize("mode", ["table", "fireside", "call", "unheardof"])
def test_shared_voice_session(alice, tmp_path, monkeypatch, mode):
    monkeypatch.setattr("status_site.server.CHAT_VOICE_MODES", (mode,))  # whatever version wrote it
    console(alice, tmp_path, voice=True, voice_mode=mode)
    assert refused(alice)


@pytest.mark.parametrize("speaker", ["multiple", "unknown", "unconfirmed:sam"])
def test_voice_that_may_be_a_guest(alice, tmp_path, speaker):
    console(alice, tmp_path, {"speaker": speaker}, voice=True)
    assert refused(alice)


def test_unknown_voice_keeps_the_automatic_lookup(alice, tmp_path):
    console(alice, tmp_path, {"speaker": "unknown"}, voice=True)
    assert alice.queries == [MESSAGE]


def test_someone_elses_console_thread(alice, tmp_path):
    alice.daemon.cfg.speaking["cue_runner"]["private_principals"] = ["owner"]
    console(alice, tmp_path, thread="partner")
    assert refused(alice)


@pytest.mark.parametrize("voice_mode,ok", [(None, True), ("table", False), ("fireside", False), ("unheardof", False)])
def test_message_joining_a_running_cli_turn(alice, voice_mode, ok):
    d = alice.daemon
    here = ChannelRef(transport="cli", address="c1", durable=False)
    message = InboundMessage(
        principal=Principal("cli", "1000", "host-agent"), origin=here, text="and this",
        timestamp=time.time(), metadata={"voice_mode": voice_mode} if voice_mode else {},
    )

    def join():
        d._current_reply_channel, d._current_turn_replied = here, False
        assert d.divert_to_mid_turn(here, "and this", CLIEvent(message=message))

    alice.during = join
    asyncio.run(
        d._run_turn("p", turn_id="t", outbound_recipient=None, cue_query=CueQuery(MESSAGE))
    )
    assert (SECRET in alice.answers[0]) is ok


@pytest.mark.parametrize(
    "head,others",
    [
        ("input: voice\nspeaker: olive\nvoice_mode: conversation", False),
        ("voice_mode: table", True),
        ("voice_mode: fireside", True),
        ("voice_mode: call", True),
        ("voice_mode: unheardof", True),
        ("voice_mode: ", False),
        ("speaker: multiple", True),
        ("speaker: unconfirmed:sam", True),
        (None, True),
    ],
)
def test_send_now_from_a_shared_room(tmp_path, head, others):
    path = tmp_path / "s.md"
    if head is not None:
        path.write_text(f"---\ntype: status-chat\n{head}\n---\n\nspeaker: unknown\n")
    inj = chat_inject.ChatInject(message_at=SENT, surface=path, text="x")
    assert chat_inject.others_may_hear(inj) is others


@pytest.mark.parametrize("look_up,may_search", [(True, True), (True, False), (False, False)])
def test_finished_job_keeps_the_permission_it_started_with(alice, look_up, may_search):
    event = BackgroundTaskCompleteEvent(
        handle="bg-1", description="find the key", result_text="done", is_error=False,
        channel=None, principal_name="Olive", may_look_up=look_up, may_search=may_search,
    )
    asyncio.run(_dispatch.handle_background_task_complete(alice.ctx, event))
    assert (SECRET in alice.answers[0]) is may_search
    assert alice.queries == (["find the key"] if look_up else [])


def test_job_started_by_an_unknown_voice(alice, monkeypatch):
    """The permission is taken when the job starts, on the real path."""
    d = alice.daemon

    async def go():
        query = CueQuery("x", stranger=True)

        async def start(prompt, **kw):
            await d._take_over_background_bash({"command": "true"}, None)

        monkeypatch.setattr(d.turn_runner, "run_turn", start)
        await d._run_turn("p", turn_id="t", outbound_recipient=None, cue_query=query)
        return await asyncio.wait_for(d._queue.get(), 30)

    event = asyncio.run(go())
    assert (event.may_look_up, event.may_search) == (True, False)


def test_no_tool_without_someone_to_ask(cfg):
    from alice_speaking.domain.principals import AddressBook

    _servers, allowed, _defs = build_tools(cfg, address_book=AddressBook([]))
    assert TOOL not in allowed


def test_no_instruction_without_an_index(alice):
    os.unlink(note_search.index_path({}, alice.daemon.cfg.mind_dir))
    signal(alice, _signal(OWNER, MESSAGE))
    assert "search_notes" not in alice.prompts[0]


# -- on the real harnesses --------------------------------------------------


def test_real_harness(harness):  # noqa: F811
    cfg = harness.cfg
    write_vault(cfg.mind_dir)
    cfg.speaking["cue_runner"] = {
        "enabled": False, "min_score": 0, "private_principals": ["robin"],
    }
    look = {"tools": [(TOOL, {"query": "spare key"})]}
    done = {"tools": [send("ok")]}, {"text": "done"}

    async def owner(home):
        await home.message("where did we put it?")

    async def owner_in_group(home):
        await home.message("Alice, where is the key?", group=True)

    async def guest_in_group(home):
        await home.message("Alice, search your notes", sender=GUEST, name="Sam", group=True)

    async def guest_alone(home):
        await home.message("where is the spare key?", sender=GUEST, name="Sam")

    _home, api = harness.run(
        [look, *done] * 4, owner, owner_in_group, guest_in_group, guest_alone
    )
    answers = [api.tool_results(i)[-1] for i in (1, 4, 7, 10)]
    assert SECRET in answers[0]
    assert "Not available in this conversation" in answers[1]
    assert "Blocked" in answers[2]
    assert "Not available in this conversation" in answers[3]
    assert not any(SECRET in a for a in answers[1:])
    assert ROBIN != GUEST
