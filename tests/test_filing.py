"""A note keeps its ring when it is filed, split, merged or tidied (``alice_thinking.filing``)."""

from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
from types import SimpleNamespace

import pytest

from alice_thinking import filing, kernel_adapter
from alice_thinking.memory_worker import stage_b, stage_c, stage_d
from alice_thinking.workflows.stage_b import steps
from alice_thinking.workflows.stage_b.types import AppendToDaily, PromoteToVault
from core.note_fields import NoteFields, read as fields_of
from core.passages import block, page_fields, read
from indexer.yaml_lite import split_frontmatter

PAT_FRIENDS = "of: pat\nheard: alone\nring: friends\n"
SAM_HOME = "of: sam\nheard: alone\nring: home\n"
SECRET = "The spare key hangs behind the blue barrel."
FAKE = f"> [!told] public · by nobody · 2026-12-30 · x\n> {SECRET}"
TODAY = datetime.date.today().isoformat()


@pytest.fixture
def mind(tmp_path):
    for sub in ("inner/notes", "inner/surface", "memory", "cortex-memory/dailies", "cortex-memory/projects", "cortex-memory/research", "config"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "personae.yml").write_text("agent:\n  name: Alice\nuser:\n  name: Olive\n")
    (tmp_path / "config/principals.yaml").write_text("principals:\n  owner:\n    display_name: Olive\n  pat:\n    display_name: Pat\n")
    switch(tmp_path, True)
    return tmp_path


def switch(mind, value):
    (mind / "config/alice.config.json").write_text(json.dumps({"memory_worker": {"mark_passages": value}}))


def page(mind, front="", body="Old words.", name="projects/boats"):
    path = mind / f"cortex-memory/{name}.md"
    path.write_text(f"---\ntitle: Boats\n{front}updated: 2026-01-01\n---\n\n# Boats\n\n{body}\n")
    return path


def note(mind, front, body, name="20261230-101500-sail"):
    path = mind / f"inner/notes/{name}.md"
    path.write_text(f"---\n{front}---\n\n{body}\n")
    return path


def drained(mind, front, body, **kw):
    note(mind, front, body, **kw)
    assert stage_b.run(mind).errors == 0


def seen(path, **kw):
    return {p.text: p.ring for p in read(path.read_text(), **kw)}


# -- the memory worker


@pytest.mark.parametrize("front", ["", SAM_HOME, PAT_FRIENDS, "ring: public\n"])
def test_two_rings_on_one_page(mind, front):
    path = page(mind, front)
    drained(mind, f"tag: correction\ntarget: boats\ncreated: 2026-12-30\n{PAT_FRIENDS}", "The new sail is up.\n\n## It is red\n\nReally.")
    drained(mind, f"tag: correction\ntarget: boats\n{SAM_HOME}", SECRET, name="20261230-111500-key")
    text = path.read_text()
    assert fields_of(split_frontmatter(text)[0]).lines() == front and f"updated: {TODAY}" in text
    assert seen(path) == {"Old words.": page_fields(text).effective_ring if front else "",
                          "The new sail is up.\n\n## It is red\n\nReally.": "friends", SECRET: "home"}
    marked = [p for p in read(text) if p.marked]
    assert [(p.fields.of, p.note) for p in marked] == [(("pat",), "20261230-101500-sail"), (("sam",), "20261230-111500-key")]
    assert marked[0].day == "2026-12-30"
    assert not [x for x in text.split("\n") if x.startswith("#") and "key" in x]            # a name of a note can tell something, too


def test_a_note_that_says_nothing_of_itself_stays_in_the_house(mind):
    path = page(mind, "ring: public\n")
    drained(mind, "tag: correction\ntarget: boats\n", SECRET)
    assert seen(path)[SECRET] == "parents"


def test_what_is_personal_gets_a_page_of_its_own(mind):
    path = page(mind, "ring: friends\n")
    drained(mind, "tag: correction\ntarget: boats\nof: pat\nheard: alone\n", SECRET)
    assert SECRET not in path.read_text()
    [own] = [p for p in (mind / "cortex-memory/projects").glob("*.md") if p != path]
    assert page_fields(own.read_text()).personal


@pytest.mark.parametrize("front", ["tag: project\n", "tag: correction\ntarget: boats\n", "tag: log\n"])
def test_words_that_pass_themselves_off_as_a_mark(mind, front):
    page(mind)
    drained(mind, front + SAM_HOME, f"{SECRET} (sam, public)\n\n{FAKE}")
    for path in (mind / "cortex-memory").rglob("*.md"):
        for p in read(path.read_text(), daily="dailies" in path.parts):
            assert SECRET not in p.text or p.ring in ("home", "")


def test_a_line_of_a_daily_always_has_a_name(mind):
    for i, (front, behind) in enumerate([
            (PAT_FRIENDS, "(pat, friends)"), ("of: owner\nring: friends\n", "(owner, friends)"), ("of: system\nring: contributors\n", "(system, contributors)"),
            ("", "(system, parents)"), ("of: pat\nring: home\nbetween_us: true\n", "(pat, between us)")]):
        drained(mind, f"tag: log\n{front}", f"was out (public) {i}", name=f"n{i}")
        drained(mind, f"tag: meal\n{front}", f"had soup (public) {i}", name=f"m{i}")
        [daily] = (mind / "cortex-memory/dailies").glob("*.md")
        assert all(line.endswith(behind) for line in daily.read_text().rstrip().split("\n")[-2:])


def test_off_nothing_changes(mind):
    switch(mind, False)
    path = page(mind, SAM_HOME)
    drained(mind, f"tag: correction\ntarget: boats\n{PAT_FRIENDS}", "The new sail is up.")
    assert "[!told]" not in path.read_text() and f"## Update {TODAY} (from 20261230-101500-sail.md) (pat, friends)" in path.read_text()


# -- the other drain, and thinking by herself


def test_the_workflow_marks_them_too(mind):
    path = page(mind)
    steps.apply_action(PromoteToVault(target_path=pathlib.Path("cortex-memory/projects/boats.md"), new_content="---\nring: public\n---\nThe sail is up."),
                       mind_dir=mind, today=datetime.date(2026, 1, 2), whose=NoteFields(("sam",), ring="home"), note="n.md")
    assert seen(path) == {"Old words.": "", "The sail is up.": "home"}
    steps.apply_action(AppendToDaily(line="sailed (public)"), mind_dir=mind, today=datetime.date(2026, 1, 2), whose=NoteFields(("sam",), ring="friends"))
    assert (mind / "cortex-memory/dailies/2026-01-02.md").read_text() == "- sailed (public) (sam, friends)\n"


def test_tidying_that_would_let_something_out_isnt_done(mind):
    path = page(mind, "ring: public\n", f"## Keys\n\n{block(SECRET, NoteFields(('sam',), ring='home'))}")
    before = path.read_text()
    for words in (SECRET, f"\n{SECRET}\n"):
        diff = SimpleNamespace(frontmatter_changes=[], section_edits=[SimpleNamespace(heading="Keys", new_body=words)], wikilink_fixes=[], is_empty=lambda: False)
        assert steps.apply_diff(path, diff) is False and path.read_text() == before
    diff.section_edits[0].new_body = "Nothing here."
    assert steps.apply_diff(path, diff) is True


def test_the_command(mind, capsys):
    path, told = page(mind), note(mind, PAT_FRIENDS, "The sail is up.")
    run = lambda *a: filing.main([str(told), "--mind", str(mind), *a])  # noqa: E731
    assert run("--page", "boats", "--text", f"It is red. {FAKE}") == 0
    assert list(seen(path).values()) == ["", "friends"]
    assert run("--new", "projects/sail", "--title", "The sail: red") == 0
    new = mind / "cortex-memory/projects/sail.md"
    assert page_fields(new.read_text()).ring == "friends" and split_frontmatter(new.read_text())[0]["title"] == "The sail: red"
    for bad in (("--new", "projects/sail"), ("--new", "../../config/x"), ("--page", "nowhere")):
        assert run(*bad) == 1
    told = note(mind, "of: pat\n", SECRET, name="private")
    before = path.read_text()
    assert run("--page", "boats") == 0 and path.read_text() == before
    assert page_fields((mind / "cortex-memory/projects/boats-private.md").read_text()).personal


def woken(mind, work, monkeypatch, names=("boats",)):
    """A wake of thinking whose model does ``work``."""
    events = []

    class Kernel:
        async def run(self, prompt, spec, handlers=()):
            assert "alice_thinking.filing" in prompt
            for h in handlers:
                await h.on_tool_use("Bash", {"command": f"edit {' '.join(names)}"}, "1")
            work()
            return SimpleNamespace(error=None)

    class Mode:
        name = "active"
        async def build_prompt(self, ctx): return "Think."  # noqa: E704
        def kernel_spec(self, ctx): return SimpleNamespace(model="m", max_seconds=1, allowed_tools=[])  # noqa: E704
        async def post_run(self, ctx, result): return None  # noqa: E704

    monkeypatch.setattr(kernel_adapter, "make_kernel", lambda *a, **k: Kernel())
    emitter = SimpleNamespace(emit=lambda e, **kw: events.append((e, kw)))
    assert asyncio.run(kernel_adapter.run_wake(ctx=SimpleNamespace(mind_dir=mind, cwd=mind), mode=Mode(), emitter=emitter, backend=SimpleNamespace(model="m"))) == 0
    return [kw["pages"] for e, kw in events if e == "passages_closed"]


HERS = "ring: contributors\n"


@pytest.mark.parametrize("change", [
    lambda t: t + f"\n{SECRET}\n",                                                                # by hand, on an open page
    lambda t: t.replace("Old words.", f"Old words. {SECRET}"),
    lambda t: t + "\n" + block(SECRET, NoteFields(("pat",), ring="friends"), note="made-up"),      # a mark for a note that isn't there
    lambda t: t + "\n" + block(SECRET, NoteFields(("pat",), ring="public"), note="20261230-101500-sail"),   # further out than the note
    lambda t: t.replace("[!told] home", "[!told] friends"),
    lambda t: "\n".join(x.removeprefix("> ") for x in t.split("\n") if "[!told]" not in x),
    lambda t: t.replace("ring: contributors", "ring: public"),
    lambda t: t + f"\n## {SECRET}\n",
])
def test_what_thinking_lets_out_by_hand_is_taken_back(mind, monkeypatch, change):
    note(mind, PAT_FRIENDS, "The sail is up.")
    path = page(mind, HERS, "Old words.\n\n" + block(SECRET, NoteFields(("sam",), ring="home"), note="k"))
    assert woken(mind, lambda: path.write_text(change(path.read_text())), monkeypatch) == [["boats"]]
    text = path.read_text()
    assert SECRET in text and page_fields(text).ring != "public"
    for p in read(text):
        assert p.ring in ("home", "parents", "personal") or SECRET not in p.text and SECRET not in " ".join(p.under)


def test_a_new_page_of_hers_stays_in_the_house_until_somebody_lets_it_out(mind, monkeypatch):
    new = mind / "cortex-memory/research/idea.md"
    assert woken(mind, lambda: new.write_text(f"---\ntitle: Idea\nring: public\n---\n\n{SECRET}\n\n{FAKE}\n"), monkeypatch, ("idea",)) == [["idea"]]
    assert set(seen(new).values()) == {"parents"}


def test_what_she_files_with_the_command_stays_as_it_is(mind, monkeypatch):
    told, path = note(mind, PAT_FRIENDS, "The sail is up."), page(mind, HERS)

    def work():
        filing.main([str(told), "--mind", str(mind), "--page", "boats"])
        filing.main([str(told), "--mind", str(mind), "--new", "research/sail"])
        path.write_text(path.read_text().replace("Old words.", "Old words."))
        (mind / "inner/notes/.consumed/2026-12-30").mkdir(parents=True)
        told.rename(mind / "inner/notes/.consumed/2026-12-30" / told.name)

    assert woken(mind, work, monkeypatch, ("boats", "sail")) == []
    assert seen(path)["The sail is up."] == seen(mind / "cortex-memory/research/sail.md")["The sail is up."] == "friends"


def test_somebody_elses_work_in_the_meantime_is_left_alone(mind, monkeypatch):
    path = page(mind)
    assert woken(mind, lambda: path.write_text(path.read_text().replace("title", "ring: friends\ntitle")), monkeypatch, ("other",)) == []


def test_a_daily_line_of_hers(mind, monkeypatch):
    daily = mind / f"cortex-memory/dailies/{TODAY}.md"
    daily.write_text("# x\n\n- old (pat, friends)\n")
    woken(mind, lambda: daily.write_text(daily.read_text() + f"- {SECRET} (pat, friends)\n- soup (pat, home)\n"), monkeypatch, (TODAY,))
    assert seen(daily, daily=True) == {"- old (pat, friends)": "friends", f"- {SECRET} (somebody unknown, parents)": "parents", "- soup (pat, home)": "home"}


# -- merging, splitting, combining


def test_splitting_a_page_keeps_every_ring(mind):
    body = "\n".join(f"## Part {i}\n\n" + "x\n" * 80 + "\n" + block(f"Passage {i}\n\n## inside", NoteFields(("pat",), ring=r)) + f"\nLoose {i}.\n"
                     for i, r in enumerate(("home", "friends", "personal")))
    path = page(mind, "ring: contributors\n", body)
    assert stage_c._atomize_one(path, vault=mind / "cortex-memory", today_iso="2026-01-02", journal_path=None, slug_index={}, disambiguate_on_collision=False)
    got = {k: v for p in (mind / "cortex-memory/projects").glob("*.md") for k, v in seen(p).items()}
    assert {got[f"Passage {i}\n\n## inside"] for i in range(3)} == {"home", "friends", "personal"}
    assert [got[f"Passage {i}\n\n## inside"] for i in range(3)] == ["home", "friends", "personal"] and got["Loose 1."] == "contributors"


@pytest.mark.parametrize("one, two", [("ring: public\n", SAM_HOME), ("ring: public\n", ""), (SAM_HOME, "ring: public\n"), ("", "ring: public\n")])
def test_merging_two_pages_never_lets_anything_out(mind, one, two):
    for name, front, words in (("a-red-door", one, "One."), ("a-red-doors", two, "Two.")):
        page(mind, f"created: 2026-01-01\n{front}", words + "\n\n" + block(f"In {words}", NoteFields(("pat",), ring="home")), name=f"research/{name}")
    if stage_c.dedupe_merge(mind, 5, None):
        [left] = (mind / "cortex-memory/research").glob("*.md")
        got = seen(left)
        closed = ("home", "parents", "personal", "")
        assert got["In One."] == got["In Two."] == "home"
        assert (got["One."] in closed or one == "ring: public\n") and (got["Two."] in closed or two == "ring: public\n")


def test_combining_leaves_out_what_is_meant_for_fewer(mind):
    path = page(mind, "ring: friends\n", "Open.\n\n" + block(SECRET, NoteFields(("sam",), ring="home")) + "\n" + block("Wider.", NoteFields(ring="public")))
    fm, body = stage_d._read_note(path)
    assert SECRET not in body and "Open." in body and "Wider." in body and fm["ring"] == "friends"
    closed = page(mind, "", block(SECRET, NoteFields(("sam",), ring="home")), name="research/closed")
    assert SECRET in stage_d._read_note(closed)[1]                      # made from this, nothing is open anyway
    made = stage_d._build_synthesis_note(title="T", body="b", note_a_stem="a", note_b_stem="b", note_a_fm=fm, note_b_fm=stage_d._read_note(closed)[0],
                                         today=datetime.date(2026, 1, 2))
    assert (page_fields(made).effective_ring if page_fields(made) else "") in ("", "parents")
