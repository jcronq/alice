"""Soul pages: which page a turn gets, and when it is said again.

Real handlers, prompt templates and TurnRunner with a fake kernel (the
``turn`` fixture), so the assertions are about what the model would read.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import types
from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch, soul
from alice_speaking import turn_runner as tr_mod
from alice_speaking.internal import chat_inject
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.emergency import EmergencyEvent
from alice_speaking.internal.idle import IdleEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.signal_group import group_address
from alice_speaking.transports.a2a import A2AEvent
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent
from alice_speaking.transports.discord import DiscordEvent
from alice_speaking.transports.modern_mud import ModernMudEvent, ModernMudTransport
from core.kernel import SystemEvent
from kernels.tool_bridge import claude_tool_call

from tests.test_cue_query import (  # noqa: F401 — ``turn`` is a fixture
    FRIEND,
    GROUP,
    OWNER,
    PARTNER,
    SENT,
    _chat_surface,
    _signal,
    turn,
)

CORE, PUBLIC = "CORE PAGE TEXT", "PUBLIC PAGE TEXT"
OLIVE, PAT = "OLIVE PAGE TEXT", "PAT PAGE TEXT"
PEOPLE = (OLIVE, PAT)


def write_pages(mind_dir, **pages):
    folder = mind_dir / "soul"
    (folder / "people").mkdir(parents=True, exist_ok=True)
    for name, text in pages.items():
        sub = "" if name in ("core", "public") else "people/"
        (folder / f"{sub}{name}.md").write_text(text)


class _Kernel:
    """Records prompt, system prompt and session of each run."""

    def __init__(self, seen):
        self._seen = seen

    async def run(self, prompt, spec, handlers=()):
        s = self._seen
        s.prompts.append(prompt)
        s.systems.append(spec.append_system_prompt)
        s.specs.append(spec)
        if s.during is not None:
            s.during, during = None, s.during
            out = during(handlers)
            if asyncio.iscoroutine(out):
                await out
        sid = spec.resume or f"s{len(s.prompts)}"
        s.daemon.turn_runner.session_id = sid
        return SimpleNamespace(
            text="ok", session_id=sid, error=s.error, usage=None,
            is_error=bool(s.error), interrupted=False, stalled=False,
        )


@pytest.fixture
def alice(turn, monkeypatch):  # noqa: F811
    """Owner and partner are trusted and have a page; the friend is neither."""
    turn.systems, turn.specs, turn.during, turn.error = [], [], None, None
    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: _Kernel(turn))
    d = turn.daemon
    d.cfg.speaking["cue_runner"]["private_principals"] = ["owner", "partner"]
    d.cfg.speaking["soul_pages"] = True
    write_pages(d.cfg.mind_dir, core=CORE, public=PUBLIC, owner=OLIVE, partner=PAT)
    return turn


def pages_in(prompt):
    return {p for p in (PUBLIC, *PEOPLE) if p in prompt}


def dm(alice, who, text="hello there"):
    asyncio.run(_dispatch.handle_signal(alice.ctx, [_signal(who, text)]))
    return alice.prompts[-1]


def group(alice, who, text="hello all", **event):
    ev = _signal(who, text, group_id=GROUP)
    for name, value in event.items():
        setattr(ev, name, value)
    asyncio.run(_dispatch.handle_signal(alice.ctx, [ev]))
    return alice.prompts[-1]


# -- one person ------------------------------------------------------------


@pytest.mark.parametrize("who,page", [(OWNER, OLIVE), (PARTNER, PAT)])
def test_alone_with_someone_who_has_a_page(alice, who, page):
    assert pages_in(dm(alice, who)) == {page}
    assert CORE in alice.systems[0]


def test_a_new_page_needs_no_code(alice):
    write_pages(alice.daemon.cfg.mind_dir, friend="FRAN PAGE TEXT")
    prompt = dm(alice, FRIEND)
    assert "FRAN PAGE TEXT" in prompt and not pages_in(prompt)


def test_trusted_person_without_a_page_gets_core_only(alice):
    (alice.daemon.cfg.mind_dir / "soul/people/partner.md").unlink()
    prompt = dm(alice, PARTNER)
    assert not pages_in(prompt)
    # She is told whose page to start.
    assert "[SOUL PAGE: alone with partner, people/partner.md not written yet]" in prompt
    assert CORE in alice.systems[0]
    # Right after the owner: the owner's page is put away.
    dm(alice, OWNER)
    prompt = dm(alice, PARTNER)
    assert not pages_in(prompt) and "Stop following any earlier one" in prompt
    write_pages(alice.daemon.cfg.mind_dir, partner="NEW PAT")
    assert "[SOUL PAGE: alone with partner, people/partner.md]" in dm(alice, PARTNER)


def test_restricted_person_gets_the_public_page(alice):
    prompt = dm(alice, FRIEND)
    assert pages_in(prompt) == {PUBLIC}
    assert "[SOUL PAGE: alone with friend, people/friend.md not written yet]" in prompt


def test_a_borrowed_name_gets_no_page(alice):
    alice.daemon.address_book.lookup_by_id("friend").display_name = "Olive"
    assert pages_in(dm(alice, FRIEND)) == {PUBLIC}


def test_unknown_sender(alice):
    for transport in ("signal", "gmail", "cli", "discord"):
        got = soul.for_message(alice.ctx, transport=transport, native_id="nobody")
        assert got == soul.PUBLIC


def test_owner_only_transports_and_the_owners_local_agent(alice):
    olive = soul.Audience("person", "owner", True)
    for transport, native in (("ws", "x"), ("viewer-chat", "x"), ("cli", "1000")):
        got = soul.for_message(alice.ctx, transport=transport, native_id=native)
        assert got == olive


def test_nobody_known_as_the_owner(alice):
    alice.daemon._personae.user.name = "Someone Else"
    assert soul.for_message(alice.ctx, transport="ws", native_id="x") == soul.PUBLIC


# -- groups: always the public page ----------------------------------------


@pytest.mark.parametrize("who", [OWNER, PARTNER, FRIEND])
def test_anyone_writing_in_a_group(alice, who):
    assert pages_in(group(alice, who)) == {PUBLIC}
    assert CORE in alice.systems[0]


def test_owner_calls_her_by_name_in_a_group(alice):
    prompt = group(
        alice, OWNER, "Alice, what's the plan?", addressed_by="name", actionable=True
    )
    assert pages_in(prompt) == {PUBLIC}


def test_group_with_only_trusted_people(alice):
    """Everybody there may see private notes. It is still a group."""
    speaking = alice.daemon.cfg.speaking
    speaking["cue_runner"]["private_principals"] = ["owner", "partner", "friend"]
    assert pages_in(group(alice, OWNER)) == {PUBLIC}
    assert pages_in(group(alice, PARTNER)) == set()  # still in force
    assert pages_in(group(alice, OWNER)) == set()


def test_owner_then_group_then_owner(alice):
    assert pages_in(dm(alice, OWNER)) == {OLIVE}
    assert "SOUL PAGE" not in dm(alice, OWNER)
    prompt = group(alice, OWNER)
    assert pages_in(prompt) == {PUBLIC} and "replaces every" in prompt
    assert "SOUL PAGE" not in group(alice, FRIEND)
    assert pages_in(dm(alice, OWNER)) == {OLIVE}
    # One system prompt throughout: the cache survives the switches.
    assert len(set(alice.systems)) == 1


def test_log_names_the_page_but_not_its_text(alice, monkeypatch):
    logged = []
    monkeypatch.setattr(
        alice.daemon.turn_runner._events,
        "emit",
        lambda event, **kw: logged.append((event, kw)),
    )
    dm(alice, OWNER)
    group(alice, OWNER)
    pages = [kw["page"] for event, kw in logged if event == "soul_page"]
    assert pages == [
        "SOUL PAGE: alone with owner, people/owner.md",
        "SOUL PAGE: in company, public.md",
    ]


def test_owner_then_partner(alice):
    dm(alice, OWNER)
    assert pages_in(dm(alice, PARTNER)) == {PAT}
    assert pages_in(dm(alice, OWNER)) == {OLIVE}


# -- console ---------------------------------------------------------------


def console(alice, tmp_path, row=None, **kw):
    event = _chat_surface(tmp_path, alice, **kw)
    if row:
        thread = kw.get("thread")
        log = tmp_path / "status" / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl")
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        rows[-1].update(row)
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    asyncio.run(_dispatch.handle_surface(alice.ctx, event))
    return pages_in(alice.prompts[-1])


def test_typed_in_the_owners_console(alice, tmp_path):
    assert console(alice, tmp_path) == {OLIVE}


def test_typed_in_someone_elses_thread(alice, tmp_path):
    assert console(alice, tmp_path, thread="partner") == {PAT}


@pytest.mark.parametrize(
    "speaker,page",
    [
        ("olive", OLIVE),
        ("probably:olive", OLIVE),
        ("short", OLIVE),
        ("pat", PUBLIC),
        ("probably:pat", PUBLIC),
        ("unknown", PUBLIC),
        ("unconfirmed:olive", PUBLIC),
        ("multiple", PUBLIC),
    ],
)
def test_voice_on_the_owners_console(alice, tmp_path, speaker, page):
    assert console(alice, tmp_path, {"speaker": speaker}, voice=True) == {page}


@pytest.mark.parametrize("mode", ["table", "fireside", "call", "unheardof"])
def test_shared_voice_modes(alice, tmp_path, monkeypatch, mode):
    monkeypatch.setattr("status_site.server.CHAT_VOICE_MODES", (mode,))  # whatever version wrote it
    row = {"speaker": "olive"}
    assert console(alice, tmp_path, row, voice=True, voice_mode=mode) == {PUBLIC}


@pytest.mark.parametrize("thread", [None, "partner"])
@pytest.mark.parametrize("speaker", [None, "olive", "partner", "pat", "probably:olive", "unknown", "multiple"])
def test_a_known_voice_on_a_call_changes_nothing(alice, tmp_path, speaker, thread):
    kw = {"thread": thread} if thread else {}
    row = {"speaker": speaker} if speaker else None
    assert console(alice, tmp_path, row, voice=True, voice_mode="call", speaker=speaker, **kw) == {PUBLIC}


@pytest.mark.parametrize("mode", ["conversation", "table", "fireside", "call"])
def test_open_mic_over_the_cli(alice, mode):
    got = soul.for_message(
        alice.ctx, transport="cli", native_id="1000", voice_mode=mode
    )
    assert got == soul.PUBLIC


def test_chat_message_that_cannot_be_found(alice, tmp_path):
    kw = dict(status_dir=tmp_path, thread=None)
    assert soul.for_chat_surface(alice.ctx, message_at=SENT, **kw) == soul.PUBLIC
    assert soul.for_chat_surface(alice.ctx, message_at="", **kw) == soul.PUBLIC
    # The owner's tap on 👎 has no row, by design.
    got = soul.for_chat_surface(alice.ctx, message_at=f"{SENT}#reacted-{SENT}", **kw)
    assert got.person == "owner"


# -- other channels --------------------------------------------------------


def _inbound(transport, native, address, **metadata):
    return InboundMessage(
        principal=Principal(transport, native, native),
        origin=ChannelRef(transport=transport, address=address, durable=False),
        text="hello",
        timestamp=0.0,
        metadata=metadata,
    )


class _Transport(SimpleNamespace):
    def __getattr__(self, name):
        async def nothing(*a, **k):
            return None

        return nothing


def _stub_transport():
    return _Transport(
        build_prompt=lambda **kw: "THE PROMPT",
        caps=SimpleNamespace(lifecycle_events=False),
    )


def test_peer_agent_gets_the_public_page(alice):
    alice.daemon.a2a_transport = _stub_transport()
    event = A2AEvent(message=_inbound("a2a", "agent", "task-1"))
    asyncio.run(_dispatch.handle_a2a(alice.ctx, event))
    assert pages_in(alice.prompts[-1]) == {PUBLIC}


def test_an_agent_of_the_owners_elsewhere_is_not_the_owner(alice):
    book = alice.daemon.address_book
    agent = book.lookup_by_id("agent")
    book._native_index[("a2a", "peer")] = agent.id
    got = soul.for_message(alice.ctx, transport="a2a", native_id="peer")
    assert got == soul.PUBLIC


@pytest.mark.parametrize("address,page", [("channel:9", PUBLIC), ("user:7", OLIVE)])
def test_discord_server_channel_is_company(alice, address, page):
    alice.daemon.address_book._native_index[("discord", "user:7")] = "owner"
    alice.daemon.discord_transport = _stub_transport()
    event = DiscordEvent(message=_inbound("discord", "user:7", address))
    asyncio.run(_dispatch.handle_discord(alice.ctx, event))
    assert pages_in(alice.prompts[-1]) == {page}


def test_the_game_gets_no_page(alice):
    async def callback(*a, **k):
        pass

    transport = ModernMudTransport(
        key="k", principal_for={}.get, callback_url="http://game/cb", port=0,
        callback_sender=callback,
    )
    event = ModernMudEvent(message=_inbound("modern-mud", "mud-owner", "t1"))
    asyncio.run(transport.handle(alice.ctx, event))
    assert not pages_in(alice.prompts[-1])


# -- turns nobody wrote ----------------------------------------------------


def test_own_thought_puts_the_page_away(alice, tmp_path):
    dm(alice, OWNER)
    path = tmp_path / "thought.md"
    path.write_text("---\ntype: act-on-this\n---\n\nThe note is stale.\n")
    asyncio.run(_dispatch.handle_surface(alice.ctx, SurfaceEvent(path=path)))
    assert not pages_in(alice.prompts[-1]) and soul.PUT_AWAY in alice.prompts[-1]
    assert pages_in(dm(alice, OWNER)) == {OLIVE}


def test_session_close_flush(alice):
    import datetime

    group(alice, FRIEND)
    event = IdleEvent(
        sender_name="Fran", transport="signal",
        idle_since=datetime.datetime.now().astimezone(),
    )
    asyncio.run(_dispatch.handle_idle(alice.ctx, event))
    assert not pages_in(alice.prompts[-1]) and soul.PUT_AWAY in alice.prompts[-1]


def test_emergency_goes_by_its_recipient(alice, tmp_path):
    path = tmp_path / "leak.md"
    path.write_text("Water on the floor.")
    asyncio.run(_dispatch.handle_emergency(alice.ctx, EmergencyEvent(path=path)))
    assert pages_in(alice.prompts[-1]) == {OLIVE}


def _job(channel, audience=None):
    return BackgroundTaskCompleteEvent(
        handle="bg-1", description="count the jars", result_text="42",
        is_error=False, channel=channel, principal_name="Olive", audience=audience,
    )


ALONE = soul.Audience("person", "owner", True)
DM = ChannelRef(transport="signal", address=OWNER, durable=True)
ROOM = ChannelRef(transport="signal", address=group_address(GROUP), durable=True)


@pytest.mark.parametrize(
    "channel,audience,page",
    [
        (DM, ALONE, {OLIVE}),
        (None, ALONE, {OLIVE}),  # asked on the console
        (DM, None, {PUBLIC}),
        (None, None, set()),
        (ROOM, None, {PUBLIC}),
        (ROOM, ALONE, {PUBLIC}),
    ],
)
def test_finished_job(alice, channel, audience, page):
    event = _job(channel, audience)
    asyncio.run(_dispatch.handle_background_task_complete(alice.ctx, event))
    assert pages_in(alice.prompts[-1]) == page


@pytest.mark.parametrize("send,expected", [(dm, ALONE), (group, soul.PUBLIC)])
def test_job_remembers_who_asked(alice, send, expected):
    async def start(handlers):
        await alice.daemon._take_over_background_bash({"command": "true"}, None)

    async def go():
        alice.during = start
        ev = _signal(OWNER, "count", **({"group_id": GROUP} if send is group else {}))
        await _dispatch.handle_signal(alice.ctx, [ev])
        return await asyncio.wait_for(alice.daemon._queue.get(), 30)

    assert asyncio.run(go()).audience == expected


def test_workers_get_no_soul(alice, monkeypatch):
    specs = []

    class Worker:
        async def run(self, prompt, spec, handlers=()):
            specs.append((prompt, spec))
            return SimpleNamespace(text="done", is_error=False, error=None)

    from alice_speaking import daemon as daemon_module

    async def go():
        d = alice.daemon
        monkeypatch.setattr(daemon_module, "make_kernel", lambda *a, **k: Worker())
        monkeypatch.setattr(daemon_module.dispatch_row_module, "_append_dispatch_row", lambda row: None)
        monkeypatch.setattr(daemon_module, "SUBAGENT_STOP_LOG", str(d.cfg.state_dir / "stop.jsonl"))
        await d._dispatch_subagent("count", "count the jars")
        await asyncio.gather(*d._subagent_tasks.values())

    asyncio.run(go())
    [(prompt, spec)] = specs
    assert spec.append_system_prompt is None and spec.resume is None
    assert CORE not in prompt and not pages_in(prompt)


# -- a message joins a running turn ----------------------------------------


def _join(alice, voice_mode):
    """A second message on the owner's CLI connection, mid-turn."""
    d = alice.daemon
    here = ChannelRef(transport="cli", address="c1", durable=False)
    message = _inbound("cli", "1000", "c1", **({"voice_mode": voice_mode} if voice_mode else {}))
    got = []

    async def join(handlers):
        d._current_reply_channel, d._current_turn_replied = here, False
        assert d.divert_to_mid_turn(here, "and this", CLIEvent(message=message))
        out = await d._posttooluse_hook({"tool_name": "Read"}, "t", None)
        got.append(out["hookSpecificOutput"]["additionalContext"])
        got.append(d._turn_audience)

    alice.during = join
    asyncio.run(
        d._run_turn("p", turn_id="t", outbound_recipient=None, audience=ALONE)
    )
    return got


def test_others_come_into_the_room_mid_turn(alice):
    context, now = _join(alice, "table")
    assert pages_in(context) == {PUBLIC}
    assert context.index(PUBLIC) < context.index("and this")
    assert now == soul.PUBLIC  # for jobs started from here on
    assert pages_in(dm(alice, OWNER)) == {OLIVE}  # said again


def test_same_person_adds_something_mid_turn(alice):
    context, now = _join(alice, None)
    assert "SOUL PAGE" not in context and now == ALONE
    assert "SOUL PAGE" not in dm(alice, OWNER)


@pytest.mark.parametrize(
    "began,row,others",
    [
        (ALONE, {}, False),
        (ALONE, {"speaker": "pat"}, True),
        (soul.Audience("person", "partner", True), {}, True),
        (soul.PUBLIC, {"speaker": "multiple"}, False),
        (soul.NOBODY, {}, False),
        (None, {"speaker": "multiple"}, False),
    ],
)
def test_send_now_from_the_console(alice, tmp_path, began, row, others):
    event = _chat_surface(tmp_path, alice)
    log = tmp_path / "status" / ".chat.jsonl"
    log.write_text(json.dumps({"from": "jason", "at": SENT, "text": "x", **row}) + "\n")
    inj = chat_inject.ChatInject(message_at=SENT, surface=event.path, text="x")
    assert soul.brings_others(alice.daemon, began, [inj]) is others


# -- when it is said again -------------------------------------------------


def test_new_session_after_compaction(alice):
    dm(alice, OWNER)

    async def compact():
        d = alice.daemon
        d.compaction.arm()
        await d.compaction.run(d)

    asyncio.run(compact())
    assert "SOUL PAGE" not in alice.prompts[-1]  # the summary turn itself
    prompt = dm(alice, OWNER)
    assert pages_in(prompt) == {OLIVE}
    assert prompt.rindex(OLIVE) > prompt.index("ok")  # after the summary


def test_harness_compacts_by_itself(alice):
    async def compacted(handlers):
        for h in handlers:
            await h.on_system(SystemEvent(subtype="compact_boundary", data={}))

    dm(alice, OWNER)
    alice.during = compacted
    dm(alice, OWNER)
    assert pages_in(dm(alice, OWNER)) == {OLIVE}


def test_said_again_after_a_failed_turn_or_a_restart(alice):
    alice.error = "timeout"
    dm(alice, OWNER)
    alice.error = None
    assert pages_in(dm(alice, OWNER)) == {OLIVE}
    runner = alice.daemon.turn_runner
    runner.soul = soul.SoulPrompter(alice.daemon.cfg, alice.daemon.cfg.mind_dir)
    assert pages_in(group(alice, OWNER)) == {PUBLIC}


def test_lost_session_is_told_again(alice, monkeypatch):
    dm(alice, OWNER)
    monkeypatch.setattr(tr_mod, "_looks_like_missing_session", lambda exc: True)

    def lost(handlers):
        raise RuntimeError("no such session")

    alice.during = lost
    prompt = dm(alice, OWNER)
    assert prompt.count(OLIVE) == 1


def test_edited_pages_count_from_the_next_turn(alice):
    dm(alice, OWNER)
    write_pages(alice.daemon.cfg.mind_dir, core="NEW CORE", owner="NEW OLIVE")
    prompt = dm(alice, OWNER)
    assert "NEW OLIVE" in prompt and "NEW CORE" in alice.systems[-1]
    assert CORE not in alice.systems[-1]


# -- files -----------------------------------------------------------------


def test_without_files_she_is_told_only_who_is_there(alice):
    import shutil

    shutil.rmtree(alice.daemon.cfg.mind_dir / "soul")
    on = [dm(alice, OWNER), group(alice, FRIEND)]
    assert "[SOUL PAGE: alone with owner, people/owner.md not written yet]" in on[0]
    assert "[SOUL PAGE: in company, public.md not written yet]" in on[1]
    assert not any("END SOUL PAGE" in p for p in on)
    persona = alice.daemon._system_prompt
    assert alice.systems[0].startswith(persona) and CORE not in alice.systems[0]


def test_missing_public_page_still_ends_the_persons(alice):
    (alice.daemon.cfg.mind_dir / "soul/public.md").unlink()
    dm(alice, OWNER)
    prompt = group(alice, OWNER)
    assert "Stop following any earlier one" in prompt and not pages_in(prompt)


def test_unreadable_page(tmp_path):
    write_pages(tmp_path)
    (tmp_path / "soul/core.md").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "soul/public.md").mkdir()
    pages = soul.SoulPages(tmp_path)
    assert pages.core() == "" and pages.page_for(soul.PUBLIC).text == ""


def test_id_that_is_not_a_file_name(tmp_path):
    write_pages(tmp_path, core=CORE)
    for bad in ("../core", "..", "", "a/b"):
        page = soul.SoulPages(tmp_path).page_for(soul.Audience("person", bad, True))
        assert page.text == "" and ".md" not in page.label
    write_pages(tmp_path, zoë="ZOË PAGE")  # an id made from a name
    page = soul.SoulPages(tmp_path).page_for(soul.Audience("person", "zoë", True))
    assert page.text == "ZOË PAGE"


def test_long_page_is_cut_at_a_paragraph(tmp_path, caplog):
    first = "é" * 600  # 1,200 bytes
    write_pages(tmp_path, core=f"{first}\n\n{'b' * 1000}\n\n{'c' * 1000}")
    pages = soul.SoulPages(tmp_path)
    with caplog.at_level(logging.WARNING):
        assert pages.core() == f"{first}\n\n{'b' * 1000}"
        pages.core()
    assert len([r for r in caplog.records if "over the limit" in r.message]) == 1
    write_pages(tmp_path, core="word " * 1000)  # a single paragraph
    text = pages.core()
    assert text.endswith("word") and len(text) <= soul.MAX_PAGE_BYTES


# -- she keeps them up herself ---------------------------------------------


def test_she_is_told_how(alice):
    dm(alice, OWNER)
    group(alice, FRIEND)
    [system] = set(alice.systems)  # the same for everyone: it is cached
    upkeep = system[system.index("[Your soul pages]"):]
    # Her working directory is a rendered copy, so the path is a full one.
    assert f"`{alice.daemon.cfg.mind_dir}/soul/`" in upkeep
    assert system.index(CORE) < system.index(upkeep) and "text just above" in upkeep
    for rule in ("Don't ask people", "their page only", "Manner only"):
        assert rule in upkeep


def edit(alice, audience, path, tool="Edit", cwd=None):
    d = alice.daemon
    key = "path" if tool.startswith("mcp__") else "file_path"
    d._turn_audience = audience
    call = {"tool_name": tool, "tool_input": {key: str(path)}, "cwd": cwd}
    out = asyncio.run(d._pretooluse_hook(call, "t", None))
    d._turn_audience = None
    if not out:
        return "allowed"
    return out["hookSpecificOutput"]["permissionDecision"]


STRANGER = soul.Audience("person", "friend")
PARTNER_ALONE = soul.Audience("person", "partner", True)


@pytest.mark.parametrize(
    "audience,allowed",
    [
        (STRANGER, {"people/friend.md"}),
        (PARTNER_ALONE, {"people/partner.md"}),
        (soul.PUBLIC, {"public.md"}),
        (ALONE, {"core.md", "public.md", "people/owner.md", "people/partner.md", "people/friend.md"}),
        (soul.NOBODY, {"core.md", "public.md", "people/owner.md", "people/partner.md", "people/friend.md"}),
    ],
)
def test_whoever_is_there_only_affects_their_own_page(alice, audience, allowed):
    folder = alice.daemon.cfg.mind_dir / "soul"
    for page in ("core.md", "public.md", "people/owner.md", "people/partner.md", "people/friend.md"):
        expected = "allowed" if page in allowed else "deny"
        for tool in ("Edit", "Write", "mcp__alice__edit_file", "mcp__alice__write_file"):
            assert edit(alice, audience, folder / page, tool) == expected, (page, tool)


def test_other_ways_to_name_a_page_and_other_files(alice, tmp_path):
    mind = alice.daemon.cfg.mind_dir
    link = tmp_path / "link.md"
    link.symlink_to(mind / "soul/core.md")
    for path in (mind / "soul/people/../core.md", link):
        assert edit(alice, STRANGER, path) == "deny"
    assert edit(alice, STRANGER, "soul/core.md", cwd=str(mind)) == "deny"
    # pi's own tools reach the hook under Claude Code's names.
    name, args = claude_tool_call("write", {"path": str(mind / "soul/core.md")})
    assert edit(alice, STRANGER, args["file_path"], name) == "deny"
    assert edit(alice, STRANGER, mind / "inner/notes/x.md", "Write") == "allowed"
    assert edit(alice, STRANGER, mind / "soul/core.md", "Read") == "allowed"
    alice.daemon.cfg.speaking["soul_pages"] = False
    assert edit(alice, STRANGER, mind / "soul/core.md") == "allowed"


# -- what comes with a new mind --------------------------------------------


def test_new_mind_has_them_on_with_a_start(monkeypatch, tmp_path):
    from pathlib import Path

    from alice_speaking.infra import config

    scaffold = Path(__file__).resolve().parents[1] / "templates/mind-scaffold"
    env_file = tmp_path / "alice.env"
    env_file.write_text(f"ALICE_MIND_DIR={scaffold}\n")
    monkeypatch.setenv("ALICE_CONFIG", str(env_file))
    assert soul.enabled(config.load())
    pages = soul.SoulPages(scaffold)
    assert pages.core() and pages.page_for(soul.PUBLIC).text
    assert not (scaffold / "soul/people").exists()
    assert not (scaffold / "SOUL.md").exists()  # one place for this, not two
    for page in (scaffold / "soul").iterdir():
        assert page.stat().st_size < soul.MAX_PAGE_BYTES / 2


# -- off -------------------------------------------------------------------


@pytest.mark.parametrize("setting", [False, None, "true", 1])
def test_off_is_the_same_as_before(alice, monkeypatch, setting):
    """Pages on disk, setting off: the bytes sent are those of a runner
    that has never heard of soul pages."""
    d = alice.daemon
    d.cfg.speaking["pages"] = False         # a rule of its own in the same place
    now = types.SimpleNamespace(
        datetime=types.SimpleNamespace(now=lambda: _FIXED), timedelta=None
    )
    monkeypatch.setattr(_dispatch, "datetime", now)
    monkeypatch.setattr(time, "strftime", lambda *a: "T")
    if setting is None:
        d.cfg.speaking.pop("soul_pages")
    else:
        d.cfg.speaking["soul_pages"] = setting
    dm(alice, OWNER)
    group(alice, OWNER)
    off = list(zip(alice.prompts, alice.systems))

    alice.prompts.clear(), alice.systems.clear()
    d.turn_runner.session_id = None
    d.turns.path.unlink(missing_ok=True)
    monkeypatch.setattr(soul, "kwargs", lambda *a, **k: {})
    monkeypatch.setattr(d.turn_runner, "_with_soul_page", lambda p, a, silent: p)
    monkeypatch.setattr(d.turn_runner, "persona_prompt", lambda: d._system_prompt)
    dm(alice, OWNER)
    group(alice, OWNER)
    assert off == list(zip(alice.prompts, alice.systems))
    assert off[0][1] == f"{d._system_prompt}\n\n{tr_mod.AUTOMATIC_REJECTION_NOTE}"


import datetime as _datetime  # noqa: E402

_FIXED = _datetime.datetime(2026, 1, 1, 12, tzinfo=_datetime.timezone.utc)


def test_off_by_default(cfg):
    assert cfg.speaking["soul_pages"] is False and not soul.enabled(cfg)
