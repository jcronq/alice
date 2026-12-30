"""Who is shown which note (alice_speaking/retrieval/readers.py): by the automatic lookup, ``search_notes`` and
``read_memory``. The real daemon, drain and index. People and notes are made up."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from mcp import types as mcp_types

from alice_speaking import _dispatch, note_owner
from alice_speaking import turn_runner as tr_mod
from alice_speaking.internal import chat_inject
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.retrieval import cue_runner, note_search
from alice_speaking.retrieval.cue_query import CueQuery
from alice_speaking.retrieval.readers import ANYBODY, HOUSE, OWNER_WITHOUT_ID, Sight, for_owner, ring_of
from alice_speaking.session_fork import Fork
from alice_speaking.tools import inner
from alice_thinking.memory_worker import stage_b
from core.note_fields import KEYS, NoteFields, checked_ring, line_fields, named, rings
from indexer import build_index
from tests.test_cue_query import FRIEND, OWNER, PARTNER, _chat_surface, _signal, turn  # noqa: F401 — a fixture
from tests.test_signal_calls import alice, folder, phone, site  # noqa: F401
from tests.test_signal_calls_private import CALL, Alone, owner  # noqa: F401

NAMES = [r.name for r in rings()]
WORDS = "copper kettle"


# -- the rule -----------------------------------------------------------------------


@pytest.mark.parametrize("ring", NAMES)
def test_who_may_know_a_note_of_pats(ring):
    """The table of the pull request, both ways round."""
    note = NoteFields(("pat",), ("alone",), ring=ring)
    assert note.known_to("pat", "public")                                              # who told it
    for i, theirs in enumerate(NAMES):
        assert note.known_to("sam", theirs) is (ring != "personal" and NAMES.index(ring) >= i)


@pytest.mark.parametrize("fields, parents, anybody", [
    (NoteFields(("unknown",)), True, False), (NoteFields(("system",)), True, False), (NoteFields(("unknown",), ring="personal"), False, False),
    (NoteFields(("pat",)), False, False), (NoteFields(("pat",), ring="public", between_us=True), False, False)])
def test_a_note_that_nobody_told_is_the_two_parents(fields, parents, anybody):
    assert (fields.known_to("sam", "parents"), fields.known_to("sam", "public")) == (parents, anybody)


def test_whose_ring_is_which(turn, caplog):  # noqa: F811
    book = turn.daemon.address_book
    speaking = {"cue_runner": {"private_principals": ["partner"]}}

    def rings_now(*people):
        return [ring_of(p, speaking=speaking, book=book, owner="owner") for p in people]

    assert rings_now("owner", "partner", "agent", OWNER_WITHOUT_ID, "friend", "nobody", ANYBODY) == ["parents"] * 4 + ["", "", ""]
    speaking["people_rings"] = {"partner": "home", "friend": "Friends", "owner": "hom", "nobody": 3, ANYBODY: "parents"}
    assert rings_now("partner", "friend", "owner", "nobody", ANYBODY) == ["home", "friends", "", "", ""]
    assert "hom" in caplog.text
    speaking["people_rings"] = ["owner"]                                               # not a mapping: as if it weren't there
    assert rings_now("owner") == ["parents"]


def test_all_of_them_have_to_know():
    ring = {"owner": "parents", "partner": "parents", "child": "home"}.get
    house, home = NoteFields(("owner",), ring="parents"), NoteFields(("owner",), ring="home")
    for readers, sees in ((("owner", "partner"), [True, True]), (("owner", "partner", "child"), [False, True]), (("owner", ANYBODY), [False, False]),
                          ((), [True, True])):
        sight = Sight(readers, ring=lambda p: ring(p, ""))
        assert [sight.may(house), sight.may(home)] == sees and sight.may(None)
    assert Sight(()).may(NoteFields(("owner",)))


# -- the notes, all the way ------------------------------------------------------------


def tell(d, fields, ring, body, tag="reference"):
    [tool] = [t for t in inner.build(d.cfg, note_fields=lambda: fields) if t.name == "append_note"]
    asyncio.run(tool.handler({"content": body, "tag": tag, **({"ring": ring} if ring else {})}))


OF = {"owner": NoteFields(("owner",), ("call",)), "partner": NoteFields(("partner",), ("alone",)), "unknown": NoteFields(("unknown",), ("voice",))}
#: What is noted: whose, the ring, and who of the two is shown it.
TOLD = [("owner", None, "owner"), ("partner", None, "partner"), ("owner", "parents", "both"), ("partner", "home", "both"), ("unknown", None, "both"),
        ("partner", "public", "both")]


def drain(mind):
    assert stage_b.run(mind).errors == 0
    assert not list((mind / "inner/notes").glob("*.md"))


def about(whose, ring):
    return f"{WORDS} {whose} {ring or 'personal'}"


@pytest.fixture
def house(turn, monkeypatch):  # noqa: F811
    """Notes from ``append_note`` through the drain into the index, and one from before there were fields. Every turn
    looks up, searches and reads."""
    d = turn.daemon
    mind = d.cfg.mind_dir
    vault = mind / "cortex-memory"
    (mind / "config").mkdir(parents=True, exist_ok=True)
    (mind / "personae.yml").write_text("agent:\n  name: Alice\nuser:\n  name: Olive\n")
    (mind / "config/principals.yaml").write_text("principals:\n  owner:\n    display_name: Olive\n  partner:\n    display_name: Pat\n")
    for whose, ring, _ in TOLD:
        tell(d, OF[whose], ring, about(whose, ring))
    drain(mind)
    old = vault / "reference/old.md"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(f"---\ntitle: Old one\ncreated: 2026-01-02\n---\n\n{WORDS} from long ago\n")
    turn.vault, turn.db = vault, mind / "inner/state/cortex-index.db"
    build_index.build(vault, turn.db)
    d.cfg.speaking["cue_runner"].update(min_score=0, top_n=20, packet_token_ceiling=9999, private_principals=["owner", "partner"])
    turn.seen, turn.during = [], lambda: None

    async def call(servers, name, args):
        handler = servers["alice"]["instance"].request_handlers[mcp_types.CallToolRequest]
        got = await handler(mcp_types.CallToolRequest(method="tools/call", params=mcp_types.CallToolRequestParams(name=name, arguments=args)))
        return got.root.content[0].text

    class Kernel:
        async def run(self, prompt, spec, handlers=()):
            import types

            turn.during()
            turn.seen.append(types.SimpleNamespace(
                prompt=prompt, search=await call(spec.mcp_servers, "search_notes", {"query": WORDS, "limit": 8}),
                listing=await call(spec.mcp_servers, "read_memory", {"pattern": "**/*.md"}),
                files={p.stem: await call(spec.mcp_servers, "read_memory", {"pattern": str(p.relative_to(vault))}) for p in sorted(vault.rglob("*.md"))}))
            return types.SimpleNamespace(text="ok", session_id="s1", error=None, usage=None, is_error=False, interrupted=False, stalled=False)

    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: Kernel())
    monkeypatch.setattr(tr_mod, "build_cue_context", lambda q, cfg, **kw: cue_runner.build_cue_context(
        q, cfg, db_path=turn.db, **{**kw, "vault_root": vault}))
    monkeypatch.setattr(cue_runner, "_spawn_bump", lambda *a, **k: None)
    return turn


def shown(text):
    return {(w, r) for w, r, _ in TOLD if about(w, r) in text} | ({"old"} if "from long ago" in text else set())


def of(*who):
    return {(w, r) for w, r, sees in TOLD if sees in who} | {"old"}


def the_same_everywhere(seen, want):
    assert shown(seen.search) == want
    assert shown("\n".join(seen.files.values())) == want


@pytest.mark.parametrize("who, me", [(OWNER, "owner"), (PARTNER, "partner")])
def test_a_text_message(house, who, me):
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(who, f"where is the {WORDS}")]))
    [seen] = house.seen
    the_same_everywhere(seen, of(me, "both"))
    assert shown(seen.prompt) == of(me, "both")
    # She is told that there is one more, and not what about or whose.
    other = "partner" if me == "owner" else "owner"
    for text in (seen.search, seen.prompt, seen.listing):
        assert text.count("1 note is somebody else's") == 1
        assert about(other, None) not in text and f"{WORDS.replace(' ', '-')}-{other}-personal" not in text


def test_the_index_is_rebuilt_and_carries_them(house):
    conn = sqlite3.connect(house.db)
    rows = dict(conn.execute("SELECT body, fields_json FROM notes"))
    conn.close()
    for whose, ring, _ in TOLD:
        [fields] = [json.loads(f) for body, f in rows.items() if about(whose, ring) in body]
        want = OF[whose].told(ring).as_dict()
        assert fields == want                                                            # and what the note says is in the vault
    assert [f for body, f in rows.items() if "long ago" in body] == ["{}"]
    assert build_index.NOTE_FIELDS == KEYS


def test_an_index_from_before(house):
    """Until it is built again, the notes themselves say it."""
    assert not build_index.needs_rebuild(house.vault, house.db)
    conn = sqlite3.connect(house.db)
    conn.execute("ALTER TABLE notes DROP COLUMN fields_json")
    conn.execute("UPDATE meta SET schema_version = 2")
    conn.commit()
    conn.close()
    assert build_index.needs_rebuild(house.vault, house.db)
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(OWNER, WORDS)]))
    the_same_everywhere(house.seen[0], of("owner", "both"))


def test_a_note_that_was_moved_in_after_the_index_was_built(house):
    [path] = [p for p in house.vault.rglob("*.md") if about("partner", "home") in p.read_text()]
    path.write_text(path.read_text().replace("ring: home", "ring: personal"))
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(OWNER, WORDS)]))
    the_same_everywhere(house.seen[0], of("owner", "both") - {("partner", "home")})
    # One that can't be read where it was is judged by the index.
    sight = for_owner("owner")
    assert not sight.file(house.vault / "gone.md", '{"of": "partner"}') and sight.file(house.vault / "gone.md", "{}")
    assert not sight.file(house.vault / "gone.md", "broken")


def test_somebody_else_has_no_lookup(house):
    house.daemon.cfg.speaking["people_rings"] = {"friend": "home"}                       # a ring alone opens nothing
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(FRIEND, WORDS)]))
    [seen] = house.seen
    assert seen.search.startswith("Not available") and shown(seen.prompt) == set()


def test_a_person_put_further_out(house):
    house.daemon.cfg.speaking["people_rings"] = {"partner": "home"}
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(PARTNER, WORDS)]))
    the_same_everywhere(house.seen[0], of("partner") | {("partner", "home"), ("partner", "public")})


PUBLIC = {("partner", "public"), "old"}


@pytest.mark.parametrize("speaker, mode, want", [
    ("olive", "conversation", of("owner", "both")), ("short", None, of("owner", "both")), ("probably:olive", None, of("owner", "both")),
    ("partner", "conversation", of("both")), ("friend", "conversation", PUBLIC)])
def test_who_speaks_at_the_owners_console(house, tmp_path, speaker, mode, want):
    """The owner reads his chat, and whoever spoke hears the answer."""
    house.daemon.address_book.lookup_by_id("friend")
    event = _chat_surface(tmp_path, house, voice=True, voice_mode=mode, speaker=speaker)
    log = tmp_path / "status/.chat.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    rows[-1].update(speaker=speaker, text=WORDS)
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    asyncio.run(_dispatch.handle_surface(house.ctx, event))
    the_same_everywhere(house.seen[0], want)


@pytest.mark.parametrize("head, thread, alone, want", [
    ("", None, False, ("owner",)), ("COZYHEM", None, False, ("owner", ANYBODY)), ("", "partner", False, ("partner",)), ("", "nobody", False, (ANYBODY,)),
    ("input: voice\nspeaker: unknown\nvoice_mode: conversation\n", None, False, ("owner", ANYBODY)),
    ("input: voice\nspeaker: owner\nvoice_mode: call\n", None, False, ("owner", ANYBODY)),
    ("input: voice\nspeaker: owner\nvoice_mode: call\n", None, True, ("owner",)),
    ("input: voice\nspeaker: partner\nvoice_mode: call\n", None, True, ("owner", "partner")),
    ("input: voice\nspeaker: owner\nvoice_mode: table\n", None, False, ("owner", ANYBODY)),
    ("input: voice\nspeaker: owner\nvoice_mode: fireside\n", None, False, ("owner", ANYBODY))])
def test_readers_of_a_console_message(turn, head, thread, alone, want):  # noqa: F811
    said = WORDS if head != "COZYHEM" else f"[via CozyHem] {WORDS}"
    body = f"---\ntype: status-chat\n{head if head != 'COZYHEM' else ''}---\n\nHis new message:\n{said}\n\nAttachments"
    assert note_owner.chat_readers(turn.ctx, body, thread, alone=alone) == want
    assert note_owner.chat_readers(None, body, thread, alone=alone) == (ANYBODY,)        # can't tell


@pytest.mark.parametrize("private", [True, False])
def test_on_a_call(phone, owner, folder, private):  # noqa: F811
    seen = []

    async def act(_on, _k):
        seen.append(owner._readers())

    async def go():
        async with Alone(folder, {"private": private, "real": {"text": "x"}}):
            await phone(act, more=CALL + "input: voice\nspeaker: owner\n")

    asyncio.run(go())
    assert seen == [("owner",) if private else ("owner", ANYBODY)]


def test_somebody_joins_the_turn(house, tmp_path):
    """The owner's message is put into the partner's turn: from then on both read."""
    path = tmp_path / "x.md"
    path.write_text(f"---\ntype: status-chat\n---\n\nHis new message:\n{WORDS}\n\nAttachments")
    house.during = lambda: note_owner.joined(house.daemon, [chat_inject.ChatInject("at", path, WORDS)])
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(PARTNER, WORDS)]))
    the_same_everywhere(house.seen[0], of("both"))
    house.during = house.daemon._others_may_hear
    asyncio.run(_dispatch.handle_signal(house.ctx, [_signal(PARTNER, WORDS)]))
    assert shown("\n".join(house.seen[1].files.values())) == PUBLIC and house.seen[1].search.startswith("Not available")
    assert house.daemon._readers() == (ANYBODY,)                                          # no turn


EVERYTHING = {(w, r) for w, r, _ in TOLD} | {"old"}


def test_a_turn_of_her_own_sees_everything(house, tmp_path):
    path = tmp_path / "thought.md"
    path.write_text(f"---\ntype: act-on-this\n---\n\n{WORDS}\n")
    asyncio.run(_dispatch.handle_surface(house.ctx, SurfaceEvent(path=path)))
    the_same_everywhere(house.seen[0], EVERYTHING)
    assert "somebody else's" not in house.seen[0].search


def job(**kw):
    return BackgroundTaskCompleteEvent(handle="bg-1", description=WORDS, result_text="done", is_error=False, channel=None, principal_name="x", **kw)


@pytest.mark.parametrize("event, want", [
    (job(readers=("partner",), noted=OF["partner"], may_look_up=True, may_search=True), of("partner", "both")),
    (job(readers=(), noted=note_owner.BY_SYSTEM), EVERYTHING),
    (job(noted=note_owner.BY_SYSTEM), EVERYTHING),
    (job(noted=note_owner.of_person("partner", "alone"), may_look_up=True, may_search=True), of("partner", "both"))])
def test_what_comes_of_a_job(house, event, want):
    asyncio.run(_dispatch.handle_background_task_complete(house.ctx, event))
    the_same_everywhere(house.seen[0], want)
    kept = Fork.from_json(json.loads(json.dumps(Fork("f", event).to_json()))).event
    assert kept.readers == event.readers


def test_a_job_keeps_the_readers_of_its_turn(house):
    got = []

    async def go(source):
        async def start():
            await house.daemon._take_over_background_bash({"command": "true"}, None)

        tasks = []
        house.during = lambda: tasks.append(asyncio.ensure_future(start()))
        await _dispatch.handle_signal(house.ctx, [_signal(source, WORDS)])
        await asyncio.gather(*tasks)
        got.append((await asyncio.wait_for(house.daemon._queue.get(), 30)).readers)

    asyncio.run(go(PARTNER))
    assert got == [("partner",)]


# -- single lines ------------------------------------------------------------------------


def test_the_mark_of_a_line_is_read_back():
    me, ids = frozenset({"owner", "olive"}), frozenset({"owner", "partner"})
    for f in (OF["owner"].told("home"), OF["owner"].told(None), OF["partner"].told("family"), OF["partner"].told(None, True), OF["unknown"].told(None),
              NoteFields(("owner", "partner"), ring="home")):
        back = line_fields("- **08:00 EST** — ate soup" + named(f, me), "owner", ids)
        assert (back.of, back.effective_ring, back.between_us) == (f.of, f.effective_ring, f.between_us)
    assert line_fields("- ate soup (partner)", "owner", ids).effective_ring == "personal"     # from before the ring was always named
    for old in ("- ate soup", "- ate soup (with butter)", "- called (555) 0100", ""):
        assert line_fields(old, "owner", ids) is None


def test_the_lines_of_a_daily_and_the_events(house):
    """A meal of each, personal and for the house. The day before there were no marks."""
    d = house.daemon
    mind = d.cfg.mind_dir
    for whose in ("owner", "partner"):
        for ring in (None, "home"):
            tell(d, OF[whose], ring, f"ate a waffle {about(whose, ring)}", tag="meal")
    drain(mind)
    [daily] = (mind / "cortex-memory/dailies").glob("*.md")
    daily.write_text(daily.read_text() + f"- a waffle, {WORDS} from long ago\n")
    build_index.build(house.vault, house.db)
    d.address_book.lookup_by_id("owner")

    def read(readers, pattern):
        from alice_speaking.tools import memory

        [tool] = memory.build(d.cfg, sight=lambda: Sight(readers, ring=lambda p: checked_ring(HOUSE), owner="owner", people=frozenset({"owner", "partner"})))
        return asyncio.run(tool.handler({"pattern": pattern}))["content"][0]["text"]

    everybody = {("owner", None), ("partner", None), ("owner", "home"), ("partner", "home")}

    def meals(text):
        return {(w, r) for w, r in everybody if f"waffle {about(w, r)}" in text}

    for me, other in (("owner", "partner"), ("partner", "owner")):
        assert meals(read((me,), f"dailies/{daily.name}")) == everybody - {(other, None)}
        events = [json.loads(x) for x in read((me,), "events.jsonl").splitlines()]
        assert sorted((e["subject"], e["ring"]) for e in events) == sorted([("owner", "home"), ("partner", "home"), (me, "personal")])
        assert "long ago" in read((me,), f"dailies/{daily.name}")
        got = asyncio.run(note_search.search_notes("waffle", {"min_score": 0, "observability": False}, mind_dir=mind,
                                                   sight=Sight((me,), ring=lambda p: "parents", owner="owner", people=frozenset({"owner", "partner"}))))
        assert (other, None) not in meals(" ".join(line for h in got.hits for line in h.lines))
    assert meals(read((), f"dailies/{daily.name}")) == everybody


def test_a_daily_where_only_somebody_elses_line_fits(house):
    daily = house.vault / "dailies/2026-01-02.md"
    daily.parent.mkdir(exist_ok=True)
    daily.write_text("---\ntitle: 2026-01-02\n---\n\n- the zeppelin is a surprise (partner, personal)\n- soup\n")
    build_index.build(house.vault, house.db)
    for readers, outcome in ((("owner",), "nothing"), (("partner",), "found")):
        sight = Sight(readers, ring=lambda p: "parents", owner="owner")
        got = asyncio.run(note_search.search_notes("zeppelin", {"min_score": 0, "observability": False}, mind_dir=house.daemon.cfg.mind_dir, sight=sight))
        assert got.outcome == outcome and ("1 note is somebody else's" in got.left_out) is (outcome == "nothing")


# -- what others get for theirs -------------------------------------------------------------


def test_the_next_note_takes_the_place(tmp_path):
    """Notes of somebody else don't use up the few that are shown."""
    vault, db = tmp_path / "cortex-memory", tmp_path / "x.db"
    vault.mkdir()
    for i in range(12):
        (vault / f"a{i}.md").write_text(f"---\ntitle: kettle kettle {i}\nof: partner\nring: personal\n---\n\nkettle kettle kettle\n")
    (vault / "z.md").write_text("---\ntitle: Kitchen\n---\n\nThe kettle is on the stove, next to the spoons and the pans.\n")
    build_index.build(vault, db)
    sight = for_owner("owner")
    got = cue_runner._search(db, ["kettle"], [], limit=1, line_cap=1, min_score=0, sight=sight)
    assert [c.slug for c in got] == ["z"] and sight.withheld == 12 and "12 notes are somebody else's" in sight.left_out()
    assert [c.slug for c in cue_runner._search(db, ["kettle"], [], limit=1, line_cap=1, min_score=0)] == ["z"]      # nobody said who reads


def test_a_caller_that_doesnt_say_who_reads(house):
    got = asyncio.run(note_search.search_notes(WORDS, {"min_score": 0, "observability": False}, mind_dir=house.daemon.cfg.mind_dir, limit=8))
    assert shown(" ".join(line for h in got.hits for line in h.lines)) == PUBLIC


def test_an_old_note_marked_as_a_confidence_is_still_there(tmp_path):
    path = tmp_path / "a.md"
    path.write_text("---\ntitle: x\nconfidential: true\n---\n\nx\n")
    assert for_owner("owner").file(path)


def test_an_owner_without_an_id_sees_his_own():
    sight = Sight((OWNER_WITHOUT_ID,), ring=lambda p: ring_of(p, speaking={}, book=None, owner=OWNER_WITHOUT_ID))
    assert sight.may(NoteFields(("unknown",), ring="personal")) and sight.may(NoteFields(("unknown",)))
    assert not sight.may(NoteFields(("partner",)))


def test_it_stays_within_the_time_of_a_lookup(house):
    query = CueQuery(WORDS, sight=Sight(("owner",)))
    began = time.monotonic()
    asyncio.run(cue_runner.build_cue_context(query.text, {"enabled": True, "observability": False}, db_path=house.db, vault_root=house.vault, sight=query.sight))
    assert time.monotonic() - began < 0.5
