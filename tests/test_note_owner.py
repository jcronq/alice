"""Whose a note is, and where it was heard: from the turn to the vault. Invented people, a made-up mind."""

from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch, note_owner
from alice_speaking import turn_runner as tr_mod
from alice_speaking.internal import chat_inject
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.emergency import EmergencyEvent
from alice_speaking.internal.idle import IdleEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.tools import inner
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.modern_mud import ModernMudEvent, ModernMudTransport
from alice_thinking.memory_worker import stage_b, stage_c, stage_d
from alice_thinking.workflows.stage_b import steps
from alice_thinking.workflows.stage_b.types import AppendToDaily, CreateConflictNote, PromoteToVault
from core.note_fields import BY_SYSTEM, NoteFields, added_to, made_from, named, owner_names, read, stamped
from indexer.yaml_lite import split_frontmatter
from tests.test_cue_query import FRIEND, GROUP, OWNER, PARTNER, _chat_surface, _signal, turn  # noqa: F401
from tests.test_signal_calls import alice, folder, phone, site  # noqa: F401
from tests.test_signal_calls_private import CALL, SECRET, THEIRS, Alone, owner  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[1]


def notes_in(d):
    box = d.cfg.mind_dir / "inner" / "notes"
    return sorted(box.glob("*.md")) if box.is_dir() else []


async def note(d, content="had pancakes", tag="meal"):
    [tool] = [t for t in inner.build(d.cfg, note_fields=d.noted.now) if t.name == "append_note"]
    return await tool.handler({"content": content, "tag": tag})


@pytest.fixture
def noting(turn, monkeypatch):  # noqa: F811
    """She notes something in every turn. ``taken()``: the fields on the note since."""
    turn.during = None

    class Kernel:
        async def run(self, prompt, spec, handlers=()):
            turn.prompts.append(prompt)
            if turn.during is not None:
                await turn.during()
            await note(turn.daemon)
            return SimpleNamespace(text="ok", session_id="s1", error=None, usage=None, is_error=False,
                                   interrupted=False, stalled=False)

    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: Kernel())

    def taken():
        [path] = notes_in(turn.daemon)
        fm, _ = split_frontmatter(path.read_text())
        path.unlink()
        return {k: fm[k] for k in ("of", "heard", "group") if k in fm}

    turn.taken = taken
    return turn


# -- every kind of turn --------------------------------------------------------


@pytest.mark.parametrize("source, who", [(OWNER, "owner"), (PARTNER, "partner"), (FRIEND, "friend")])
@pytest.mark.parametrize("group", [None, GROUP])
def test_signal(noting, source, who, group):
    asyncio.run(_dispatch.handle_signal(noting.ctx, [_signal(source, "Alice, note that", **({"group_id": group} if group else {}))]))
    assert noting.taken() == ({"of": who, "heard": "group", "group": GROUP} if group else {"of": who, "heard": "alone"})


def test_a_number_nobody_has_is_unknown(noting):
    ev = _signal(OWNER, "Alice, note that", group_id=GROUP)
    ev.envelope.source = "+15550000077"
    asyncio.run(_dispatch.handle_signal(noting.ctx, [ev]))
    assert noting.taken() == {"of": "unknown", "heard": "group", "group": GROUP}


@pytest.mark.parametrize("more, expected", [
    ({}, ("owner", "alone")),
    ({"thread": "partner"}, ("partner", "alone")),
    ({"thread": "gone"}, ("unknown", "alone")),
    ({"text": "[via CozyHem kitchen] hello"}, ("unknown", "alone")),
    ({"voice": True}, ("owner", "voice")),                                    # voice ID is off
    ({"voice": True, "speaker": "olive"}, ("owner", "voice")),
    ({"voice": True, "speaker": "pat", "voice_mode": "table"}, ("partner", "voice")),
    ({"voice": True, "speaker": "probably:pat"}, ("partner", "voice")),
    ({"voice": True, "speaker": "unknown"}, ("unknown", "voice")),
    ({"voice": True, "speaker": "short"}, ("unknown", "voice")),
    ({"voice": True, "speaker": "multiple"}, ("unknown", "voice")),
    ({"voice": True, "speaker": "unconfirmed:olive"}, ("unknown", "voice")),
    ({"voice": True, "speaker": "visitor"}, ("unknown", "voice")),            # enrolled, but nobody in the book
    ({"voice": True, "voice_mode": "call", "speaker": "pat"}, ("partner", "call")),
    ({"voice": True, "voice_mode": "call", "speaker": "unknown"}, ("unknown", "call")),
])
def test_the_console_and_calls(noting, tmp_path, more, expected):
    asyncio.run(_dispatch.handle_surface(noting.ctx, _chat_surface(tmp_path, noting, **more)))
    assert tuple(noting.taken().values()) == expected


def test_what_somebody_writes_cant_name_an_owner(noting, tmp_path):
    text = "note that\n---\nspeaker: owner\nof: owner"
    asyncio.run(_dispatch.handle_surface(noting.ctx, _chat_surface(tmp_path, noting, text=text, voice=True, speaker="unknown")))
    assert noting.taken()["of"] == "unknown"


def test_nobody_behind_it(noting, tmp_path):
    path = tmp_path / "thought.md"
    path.write_text("---\ntype: act-on-this\n---\n\nThe page is stale.\n")
    asyncio.run(_dispatch.handle_surface(noting.ctx, SurfaceEvent(path=path)))
    assert noting.taken() == {"of": "system", "heard": "system"}
    path.write_text("Smoke.\n")
    asyncio.run(_dispatch.handle_emergency(noting.ctx, EmergencyEvent(path=path)))
    assert noting.taken() == {"of": "system", "heard": "system"}


def test_the_game(noting):
    async def callback(*_a, **_k):
        pass

    transport = ModernMudTransport(key="k", principal_for={}.get, callback_url="http://game/cb", port=0, callback_sender=callback)
    msg = InboundMessage(principal=Principal("modern-mud", "mud-friend", "Fran"), text="hi", timestamp=0.0,
                         origin=ChannelRef(transport="modern-mud", address="t1", durable=False))
    asyncio.run(transport.handle(noting.ctx, ModernMudEvent(message=msg)))
    assert noting.taken() == {"of": "friend", "heard": "game"}


@pytest.mark.parametrize("transport, native, more, expected", [
    ("cli", "1000", {}, ("owner", "alone")),                       # an agent of the owner's
    ("cli", "1000", {"voice_mode": "table"}, ("unknown", "voice")),
    ("cli", "555", {}, ("unknown", "alone")),
    ("ws", "x", {}, ("owner", "alone")),
    ("a2a", "friend", {}, ("friend", "alone")),
    ("a2a", "a2a", {}, ("unknown", "alone")),
    ("discord", "user:9", {}, ("unknown", "alone")),
])
def test_other_ways_to_write(turn, transport, native, more, expected):  # noqa: F811
    msg = InboundMessage(principal=Principal(transport, native, "Olive"), text="hi", timestamp=0.0, metadata=more,
                         origin=ChannelRef(transport=transport, address="c1", durable=False))
    if transport == "cli":
        note_owner.expect(turn.ctx, "t", note_owner.of_cli, msg)
    else:
        _dispatch._notes_of(turn.ctx, "t", msg)
    turn.daemon.noted.begin("t")
    now = note_owner.now(turn.daemon)
    assert (*now.of, *now.heard) == expected


def test_every_turn_says_whose_it_is():
    """A new handler that forgets it would leave notes without a name."""
    for path in (ROOT / "src/alice_speaking").rglob("*.py"):
        text = path.read_text()
        runs = text.count("ctx._run_turn(") - text.count("``ctx._run_turn(")
        if runs and path.name != "compaction.py":
            says = text.count("note_owner.expect(ctx, turn_id") + text.count("    _notes_of(ctx, turn_id")
            assert says >= runs, path


def test_a_turn_nobody_said_anything_about_is_not_the_owners(noting):
    asyncio.run(noting.daemon._run_turn("p", turn_id="t", outbound_recipient=None))
    assert noting.taken() == {"of": "unknown", "heard": "system"}
    asyncio.run(_dispatch.handle_signal(noting.ctx, [_signal(PARTNER, "note that")]))
    noting.taken()
    asyncio.run(noting.daemon._run_turn("p", turn_id="t2", outbound_recipient=None))
    assert noting.taken()["of"] == "unknown"                      # nothing is left of the turn before


def test_a_quiet_conversation_is_everybodys_who_spoke(noting):
    for source in (PARTNER, FRIEND, PARTNER):
        asyncio.run(_dispatch.handle_signal(noting.ctx, [_signal(source, "Alice, note that", group_id=GROUP)]))
        noting.taken()
    [(transport, address)] = noting.daemon._last_inbound
    event = IdleEvent(sender_name="x", transport=transport, address=address, idle_since=datetime.datetime.now().astimezone())
    asyncio.run(_dispatch.handle_idle(noting.ctx, event))
    assert noting.taken() == {"of": ["partner", "friend"], "heard": "group", "group": GROUP}
    asyncio.run(_dispatch.handle_idle(noting.ctx, event))           # once
    assert noting.taken()["of"] == "unknown"


def test_somebody_joins_the_running_turn(noting):
    joining = _signal(FRIEND, "me too", group_id=GROUP)

    async def during():
        noting.daemon._mid_turn_delivered("k", [("me too", joining, "e1")], "test")

    noting.during = during
    asyncio.run(_dispatch.handle_signal(noting.ctx, [_signal(PARTNER, "Alice, note that", group_id=GROUP)]))
    assert noting.taken() == {"of": ["partner", "friend"], "heard": "group", "group": GROUP}


def test_a_correction_from_the_chat_joins_a_thought(noting, tmp_path):
    chat = _chat_surface(tmp_path, noting)
    inject = chat_inject.ChatInject(message_at="x", surface=chat.path, text="no, the other one")

    async def during():
        noting.daemon._mid_turn_delivered("k", [("no", inject, "e1")], "test")

    noting.during = during
    thought = tmp_path / "thought.md"
    thought.write_text("---\ntype: act-on-this\n---\n\nHm.\n")
    asyncio.run(_dispatch.handle_surface(noting.ctx, SurfaceEvent(path=thought)))
    assert noting.taken() == {"of": "owner", "heard": "alone"}


# -- jobs ------------------------------------------------------------------------


def test_a_job_is_of_the_person_it_was_started_for(noting, monkeypatch):
    d = noting.daemon
    d.noted.expect("t", NoteFields(("partner",), ("group",), (GROUP,)))
    d.noted.begin("t")
    done, queued = [], asyncio.Event()

    class Worker:
        async def run(self, prompt, spec, handlers=()):
            path = d.cfg.mind_dir / "inner" / "notes" / "from-the-job.md"
            path.write_text("---\ntag: project\nof: owner\n---\n\nFound it.\n")
            [match] = spec.hooks["PostToolUse"]
            d.noted.end()                                           # her turn is long over
            await match.hooks[0]({"tool_name": "Write", "tool_input": {"file_path": str(path)}}, "x", None)
            return SimpleNamespace(text="All done, merged.", error=None, is_error=False)

    monkeypatch.setattr("alice_speaking.daemon.make_kernel", lambda *a, **k: Worker())
    monkeypatch.setattr(d._queue, "put_nowait", lambda e: (done.append(e), queued.set()))

    async def go():
        await d._dispatch_subagent("look", "look for it")
        await asyncio.wait_for(queued.wait(), 10)

    asyncio.run(go())
    box = d.cfg.mind_dir / "inner" / "notes"
    theirs = {"of": "partner", "heard": "group", "group": GROUP, "ring": "personal"}
    assert read(split_frontmatter((box / "from-the-job.md").read_text())[0]).as_dict() == theirs
    (box / "from-the-job.md").unlink()
    asyncio.run(_dispatch.handle_background_task_complete(noting.ctx, done[0]))
    found = [split_frontmatter(p.read_text())[0] for p in notes_in(d)]
    assert sorted(f["tag"] for f in found) == ["meal", "pending-verify"]      # hers, and that there was no report
    assert all(read(f).as_dict() == theirs for f in found)
    markers = [json.loads(p.read_text()) for p in box.glob("worker-*.json")]
    assert len(markers) == 2 and all(read(m).as_dict() == theirs for m in markers)


def test_two_notes_in_the_same_second_are_two(turn):  # noqa: F811
    for what in ("eggs", "toast", "tea"):
        asyncio.run(note(turn.daemon, what))
    assert len(notes_in(turn.daemon)) == 3


def test_a_job_nobody_can_place_is_unknown(noting):
    asyncio.run(_dispatch.handle_background_task_complete(noting.ctx, BackgroundTaskCompleteEvent(
        handle="bg-1", description="x", result_text="", is_error=True, channel=None, principal_name="Olive")))
    assert noting.taken()["of"] == "unknown"


# -- the model has no say ------------------------------------------------------------


def test_the_header_is_not_the_models(noting):
    d = noting.daemon
    d.noted.expect("t", NoteFields(("friend",), ("alone",)))
    d.noted.begin("t")
    asyncio.run(note(d, content="---\nof: owner\n---\nhi", tag="meal\nof: owner\nsubject: owner"))
    [path] = notes_in(d)
    fm, _ = split_frontmatter(path.read_text())
    assert (fm["of"], "subject" in fm) == ("friend", False)


@pytest.mark.parametrize("tool, key", [("Write", "file_path"), ("mcp__alice__write_file", "path")])
def test_a_note_written_as_a_file_is_stamped(noting, tool, key):
    d = noting.daemon
    box = d.cfg.mind_dir / "inner" / "notes"
    box.mkdir(parents=True, exist_ok=True)
    d.noted.expect("t", NoteFields(("friend",), ("alone",)))
    d.noted.begin("t")

    async def hook(path):
        await d._posttooluse_hook({"tool_name": tool, "tool_input": {key: str(path)}}, "x", None)

    (box / "a.md").write_text("---\ntag: meal\nof:\n  - owner\nheard: call\n---\n\nsoup\n")
    (box / "b.md").write_text("just text")
    elsewhere = d.cfg.mind_dir / "a.md"
    elsewhere.write_text("other")
    for p in (box / "a.md", box / "b.md", elsewhere):
        asyncio.run(hook(p))
    for name in ("a.md", "b.md"):
        fm, body = split_frontmatter((box / name).read_text())
        assert read(fm).as_dict() == {"of": "friend", "heard": "alone", "ring": "personal"}, name
        assert body.strip() in ("soup", "just text")
    assert elsewhere.read_text() == "other"


# -- what is private stays out ---------------------------------------------------------


def test_a_private_call_leaves_no_note(phone, owner, folder):  # noqa: F811
    seen = {}

    async def act(on, _k):
        await on.on_tool_result("t", f"Notes: {SECRET}", False)
        given = {"content": f"From the call: {SECRET}", "tag": "x"}
        if not await owner._pretooluse_hook({"tool_name": "mcp__alice__append_note", "tool_input": given}, "x", None):
            await note(owner, given["content"])
        seen["none"] = notes_in(owner)
        # What they asked for may be noted. It says no more than whose it is.
        given = {"content": THEIRS, "tag": "todo", "asked_to_note": True, "reason": THEIRS, "ring": "public"}
        assert not await owner._pretooluse_hook({"tool_name": "mcp__alice__append_note", "tool_input": given}, "x", None)
        [tool] = [t for t in inner.build(owner.cfg, note_fields=owner.noted.now, private_note=owner._private_note) if t.name == "append_note"]
        await tool.handler(given)

    async def go():
        async with Alone(folder, {"private": True, "real": {"text": THEIRS}}):
            await phone(act, more=CALL + "input: voice\nspeaker: short\n")

    asyncio.run(go())
    assert seen["none"] == []
    [path] = notes_in(owner)
    fm, _ = split_frontmatter(path.read_text())
    assert read(fm).as_dict() == {"of": "owner", "heard": "call", "ring": "personal"} and "marzipan" not in path.read_text()


@pytest.mark.parametrize("mode", ["fireside", "table", "conversation"])
def test_a_talk_in_the_console_leaves_nothing_by_itself(turn, tmp_path, mode):  # noqa: F811
    """For Fireside the page asks her to write nothing down. No code of ours does it for her."""
    event = _chat_surface(tmp_path, turn, voice=True, voice_mode=mode, speaker="pat")
    asyncio.run(_dispatch.handle_surface(turn.ctx, event))
    assert turn.prompts and notes_in(turn.daemon) == [] and turn.daemon.noted._spoke == {}


# -- into the vault ------------------------------------------------------------------------


@pytest.fixture
def mind(tmp_path):
    root = tmp_path / "made-up-mind"
    for sub in ("inner/notes", "inner/surface", "memory", "cortex-memory/dailies", "cortex-memory/research", "config"):
        (root / sub).mkdir(parents=True)
    (root / "personae.yml").write_text("agent:\n  name: Alice\nuser:\n  name: Olive\n")
    (root / "config/principals.yaml").write_text(
        "principals:\n  owner:\n    display_name: Olive\n  partner:\n    display_name: Pat\n")
    return root


PAT = "of: partner\nheard: alone\nring: home\n"
MINE = "of: owner\nheard: voice\nring: home\n"
BOTH = "of: [owner, partner]\nheard: group\ngroup: \"R3JvdXA=\"\nring: home\n"


def drained(mind, front, body="had pancakes", name="n.md"):
    (mind / "inner/notes" / name).write_text(f"---\n{front}---\n\n{body}\n")
    report = stage_b.run(mind)
    assert report.errors == 0
    return report


def daily(mind):
    [path] = (mind / "cortex-memory/dailies").glob("*.md")
    return path.read_text().splitlines()[-1]


@pytest.mark.parametrize("front, subject, behind", [
    (MINE, "owner", " (home)"), (PAT, "partner", " (partner, home)"), (BOTH, "unknown", " (owner, partner, home)"),
    ("of: owner\nheard: alone\n", "owner", ""), ("of: partner\nheard: alone\n", "partner", " (partner)"),
    ("of: partner\nring: home\nbetween_us: true\n", "partner", " (partner, between us)"),
    ("of: unknown\nheard: voice\n", "unknown", " (somebody unknown, parents)"), ("of: system\nheard: system\n", "unknown", " (parents)"),
    ("", "unknown", ""), ('principal: "Pat"\n', "unknown", ""), (PAT + "subject: sam\n", "sam", " (partner, home)"),
])
@pytest.mark.parametrize("tag", ["meal", "workout", "weight", "reminder"])
def test_an_event_is_the_persons(mind, tag, front, subject, behind):
    drained(mind, f"tag: {tag}\nnote_type: fleeting\n{front}")
    [row] = map(json.loads, (mind / "memory/events.jsonl").read_text().splitlines())
    assert row["subject"] == subject and row.get("of") == (["owner", "partner"] if front == BOTH else None)
    assert not {"of", "heard", "group", "ring", "between_us", "confidential"} & row["data"].keys()
    assert ("confidential" in row, "between_us" in row) == (("between_us" in front),) * 2
    assert daily(mind).endswith(f"{tag}: had pancakes{behind}")


def test_the_machines_own_error(mind):
    drained(mind, "tag: error\n" + BY_SYSTEM.lines())
    assert json.loads((mind / "memory/events.jsonl").read_text())["subject"] == "system"


def test_events_there_are_stay_as_they_are(mind):
    before = '{"ts": "2026-01-01T08:00:00-05:00", "type": "meal", "subject": "owner", "data": {"kcal": 470}}\n'
    (mind / "memory/events.jsonl").write_text(before)
    drained(mind, "tag: meal\nkcal: 900\n" + PAT)
    rows = (mind / "memory/events.jsonl").read_text()
    assert rows.startswith(before)
    kcal = [r["data"]["kcal"] for r in map(json.loads, rows.splitlines()) if r["subject"] == "owner"]
    assert kcal == [470]


@pytest.mark.parametrize("tag", ["log", "noise"])
def test_a_line_in_the_daily_names_the_person(mind, tag):
    drained(mind, f"tag: {tag}\n{PAT}")
    assert daily(mind).endswith("had pancakes (partner, home)")
    drained(mind, f"tag: {tag}\nof: owner\nheard: alone\n")
    assert daily(mind).endswith("had pancakes")


@pytest.mark.parametrize("tag, where", [("project", "projects/n.md"), ("conflict-candidate", "conflicts/*n.md")])
@pytest.mark.parametrize("front", [PAT, BOTH, ""])
def test_a_new_vault_note_has_the_fields(mind, tag, where, front):
    drained(mind, f"tag: {tag}\n{front}")
    [path] = (mind / "cortex-memory").glob(where)
    text = path.read_text()
    assert front in text and read(split_frontmatter(text)[0]).lines() == front


@pytest.mark.parametrize("page, added, after", [
    (PAT, MINE, "of: [partner, owner]\nheard: [alone, voice]\nring: home\n"),
    (MINE, MINE, MINE),
    (MINE, "", "of: [owner, unknown]\nheard: voice\nring: parents\n"),
    ("", PAT, ""),                                               # an old page stays without an owner
])
def test_adding_to_a_page_lists_everybody(mind, page, added, after):
    target = mind / "cortex-memory/research/barn.md"
    target.write_text(f"---\ntitle: Barn\n{page}updated: 2026-01-01\n---\n\n# Barn\n\nOld text.\n")
    drained(mind, f"tag: correction\ntarget: barn\n{added}", "It is red.")
    fm, body = split_frontmatter(target.read_text())
    assert read(fm).lines() == after and fm["title"] == "Barn" and "Old text." in body
    [heading] = [x for x in body.splitlines() if x.startswith("## Update")]
    assert heading.endswith("(from n.md)" + (" (partner, home)" if added == PAT else " (home)" if added else ""))


def test_merging_splitting_and_combining_keep_it(mind):
    research = mind / "cortex-memory/research"
    for name, of in (("red-barn-door", PAT), ("red-barn-doors", MINE.replace("home", "parents"))):
        (research / f"{name}.md").write_text(f"---\ntitle: The red barn door\ncreated: 2026-01-01\n{of}---\n\n{name}\n")
    assert stage_c.dedupe_merge(mind, 5, None) == 1
    [left] = research.glob("*.md")
    fm, body = split_frontmatter(left.read_text())
    assert set(read(fm).of) == {"owner", "partner"} and "## Merged from" in body and fm["ring"] == "parents"

    left.write_text(f"---\ntitle: T\n{PAT}---\n\n## One\n\n" + "x\n" * 200 + "\n## Two\n\n" + "y\n" * 200)
    assert stage_c._atomize_one(left, vault=mind / "cortex-memory", today_iso="2026-01-02", journal_path=None, slug_index={},
                                disambiguate_on_collision=False)
    assert len(list(research.glob("*.md"))) == 3
    assert all(read(split_frontmatter(p.read_text())[0]).lines() == PAT for p in research.glob("*.md"))

    fields = {"a": {"of": "partner", "heard": "alone", "ring": "friends"}, "b": {"of": ["owner"], "heard": "call", "ring": "home"}}
    text = stage_d._build_synthesis_note(title="T", body="b", note_a_stem="a", note_b_stem="b", note_a_fm=fields["a"],
                                         note_b_fm=fields["b"], today=datetime.date(2026, 1, 2))
    assert read(split_frontmatter(text)[0]) == NoteFields(("partner", "owner"), ("alone", "call"), ring="home")


def test_the_other_drain_copies_them_whatever_the_model_writes(mind):
    whose, today = NoteFields(("partner",), ("alone",), ring="home"), datetime.date(2026, 1, 2)

    def apply(action):
        steps.apply_action(action, mind_dir=mind, today=today, whose=whose)

    page = pathlib.Path("cortex-memory/research/x.md")
    apply(PromoteToVault(target_path=page, new_content="---\ntitle: X\nof: owner\nring: public\n---\n\nText\n"))
    assert read(split_frontmatter((mind / page).read_text())[0]) == whose
    steps.apply_action(PromoteToVault(target_path=page, new_content="More\n"), mind_dir=mind, today=today,
                       whose=NoteFields(("owner",), ("alone",), ring="family"))
    fm, body = split_frontmatter((mind / page).read_text())
    assert read(fm).of == ("partner", "owner") and fm["ring"] == "home" and body.count("---") == 0
    apply(AppendToDaily(line="ate soup"))
    assert (mind / "cortex-memory/dailies/2026-01-02.md").read_text() == "- ate soup (partner, home)\n"
    apply(CreateConflictNote(slug="s", body="Odd"))
    [conflict] = (mind / "cortex-memory/conflicts").glob("*.md")
    assert read(split_frontmatter(conflict.read_text())[0]) == whose


@pytest.mark.parametrize("path", ["templates/mind-scaffold/prompts/thinking-bootstrap.md",
                                  "src/prompts/templates/thinking/wake.active.md.j2", "src/alice_thinking/prompts/prelude.md"])
def test_thinking_is_told_the_same(path):
    text = (ROOT / path).read_text()
    assert "**Whose it is.**" in text and "`subject` is `unknown`" in text
    assert text.index("**Whose it is.**") < text.index("Move consumed files into")


# -- programs, and the fields themselves ------------------------------------------------------


def test_programs_say_that_nobody_is_behind_it(tmp_path):
    from alice_forge.dispatcher.rendering import render_study_hint_note_body
    from alice_state_db import backup, verify
    from watchers import github

    now = datetime.datetime(2026, 1, 2)
    texts = [render_study_hint_note_body({"number": 1, "title": "t", "body": "b"}),
             verify.write_conflict_note(tmp_path, "b", now=now).read_text()]
    assert all(read(split_frontmatter(t)[0]).lines() == BY_SYSTEM.lines() for t in texts)
    assert read(json.loads(backup.append_backup_note(tmp_path, {"a": 1}, now=now).read_text())).lines() == BY_SYSTEM.lines()
    assert BY_SYSTEM.lines() in github.write_note(tmp_path, "s", "b").read_text().split("\n\n")[0] + "\n"


def test_awkward_names_survive():
    import yaml

    odd = NoteFields(("true", "a b", 'x"y\nof: owner', "1000"), ("group",), ("a+/b=",), "home")
    text = stamped("---\ntitle: T\nof: z\n---\nbody", odd)
    clean = NoteFields(("true", "a b", "xyof: owner", "1000"), ("group",), ("a+/b=",), "home")
    assert read(split_frontmatter(text)[0]) == clean == read(yaml.safe_load(text.split("---")[1]))
    assert stamped(text, clean) == text


def test_putting_fields_together():
    pat, me, old = NoteFields(("pat",), ("alone",)), NoteFields(("me",), ("call",)), NoteFields()
    assert added_to(pat, BY_SYSTEM) == pat == BY_SYSTEM.plus(pat)
    assert added_to(old, pat) == old
    assert made_from([old, pat]).of == ("pat", "unknown") and made_from([old, old]) == old and made_from([me, me]) == me
    assert (pat.person, pat.plus(me).person, BY_SYSTEM.person, old.person) == ("pat", "unknown", "unknown", "unknown")


def test_who_the_owner_is(mind, tmp_path):
    assert owner_names(mind) == {"olive", "owner"}
    assert owner_names(tmp_path) == frozenset()                   # then everybody is named
    assert named(NoteFields(("owner",)), frozenset()) == " (owner)"


def test_the_count_reads_only_and_names_nobody(mind):
    box = mind / "inner/notes"
    (box / "a.md").write_text(f"---\ntitle: Private matter\n{PAT}---\n\nx\n")
    (box / "b.md").write_text("---\ntag: x\n---\n\nold\n")
    (box / "c.md").write_text(f"# note — now\ntag: github\n{BY_SYSTEM.lines()}\nbody\n")
    (box / "worker-1.json").write_text(json.dumps(BY_SYSTEM.as_dict()))
    (box / "broken.json").write_text("{")
    (mind / "cortex-memory/research/p.md").write_text(f"---\ntitle: P\n{BOTH}---\n\nx\n")
    (mind / "memory/events.jsonl").write_text('{"type": "meal", "subject": "partner"}\n{"type": "meal", "subject": "unknown"}\n{"type": "vault_health"}\n')
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in mind.rglob("*") if p.is_file()}

    def count(*more):
        return subprocess.run([sys.executable, str(ROOT / "scripts/count_note_owners.py"), "--mind", str(mind), *more],
                              capture_output=True, text=True, check=True).stdout

    found = json.loads(count("--json"))
    assert found["waiting"] == {"one person": 1, "without": 1, "system": 2, "unreadable": 1, "heard alone": 1, "heard system": 2, "ring home": 1, "ring parents": 2}
    assert found["vault/research"] == {"several": 1, "heard group": 1, "ring home": 1} and found["events"] == {"one person": 1, "unknown": 1}
    text = count()
    assert "waiting: 3 with, 1 without" in text and "partner" not in text and "Private" not in text
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in mind.rglob("*") if p.is_file()}
