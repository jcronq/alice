"""How far out a note may go: chosen by the model, checked by code, and only ever moved inwards."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from alice_speaking import note_owner
from alice_speaking.tools import inner
from alice_thinking._prompt_assembly import build_active_prompt
from alice_thinking.memory_worker import stage_c, stage_d
from alice_thinking.phase import PromptFragmentLoader
from alice_thinking.workflows.stage_b import steps
from alice_thinking.workflows.stage_b.types import Diff, FrontmatterChange, PromoteToVault
from core import note_fields
from core.note_fields import BY_SYSTEM, NoteFields, explained, innermost, moved_in, moved_out, named, read, rings, widens
from indexer.yaml_lite import split_frontmatter
from tests.test_cue_query import turn  # noqa: F401
from tests.test_note_owner import ROOT, drained, mind  # noqa: F401

ORDER = ["personal", "parents", "home", "family", "friends", "contributors", "public"]
PAT = NoteFields(("pat",), ("alone",))
MARKED = "between_us: true\nconfidential: true\n"


def fm_of(path):
    return split_frontmatter(path.read_text())[0]


def page(fields="", body="Old text."):
    return f"---\ntitle: Barn\n{fields}---\n\n{body}\n"


# -- the list ------------------------------------------------------------------


def test_the_order_and_two_examples_each():
    assert [r.name for r in rings()] == ORDER
    assert all(r.who and len(r.examples) == 2 for r in rings())


@pytest.fixture
def other_rings(tmp_path, monkeypatch):
    def use(text):
        path = tmp_path / "rings.yaml"
        path.write_text(text)
        monkeypatch.setattr(note_fields, "RINGS_FILE", path)
        note_fields._rings_file.cache_clear()

    yield use
    monkeypatch.undo()
    note_fields._rings_file.cache_clear()


def test_a_ring_can_be_put_in_without_touching_code(other_rings):
    before = PAT.told("family").lines()
    text = note_fields.RINGS_FILE.read_text()
    other_rings(text.replace("  - name: friends\n", "  - name: neighbours\n    who: next door\n    examples: [a, b]\n  - name: friends\n"))
    assert PAT.told("neighbours").ring == "neighbours" and innermost("friends", "neighbours") == "neighbours"
    assert read(split_frontmatter(f"---\n{before}---\n")[0]).lines() == before        # its name, not its place


@pytest.mark.parametrize("text", ["rings: [", "rings: []\nnobody_told: x", "nobody_told: personal"])
def test_a_broken_list_makes_everything_personal(other_rings, text):
    other_rings(text)
    assert PAT.told("public").effective_ring == "personal" == BY_SYSTEM.effective_ring


# -- the way in ------------------------------------------------------------------


@pytest.mark.parametrize("ring, stored", [("home", "home"), (" Family ", "family"), (None, "personal"), ("", "personal"),
                                          ("everyone", "personal"), ("hom", "personal"), (["home", "public"], "personal"), (3, "personal")])
def test_append_note(cfg, ring, stored):
    [tool] = [t for t in inner.build(cfg, note_fields=lambda: PAT) if t.name == "append_note"]
    out = asyncio.run(tool.handler({"content": "x", "tag": "t", **({} if ring is None else {"ring": ring})}))
    assert not out.get("isError")
    [path] = (cfg.mind_dir / "inner/notes").glob("*.md")
    assert fm_of(path)["ring"] == stored and "between_us" not in path.read_text()


def test_between_us_is_personal_and_a_confidence(cfg):
    import yaml

    [tool] = [t for t in inner.build(cfg, note_fields=lambda: PAT) if t.name == "append_note"]
    asyncio.run(tool.handler({"content": "x", "tag": "t", "ring": "public", "between_us": True}))
    [path] = (cfg.mind_dir / "inner/notes").glob("*.md")
    head = yaml.safe_load(path.read_text().split("---")[1])
    assert (head["ring"], head["between_us"], head["confidential"]) == ("personal", True, True)


def test_the_tool_explains_them(cfg):
    [tool] = [t for t in inner.build(cfg) if t.name == "append_note"]
    assert explained() in tool.description and tool.input_schema["required"] == ["content", "tag"]
    assert tool.input_schema["properties"]["ring"]["enum"] == ORDER


@pytest.mark.parametrize("of, ring, stored", [("system", "", "parents"), ("unknown", "", "parents"), ("unknown", "nonsense", "parents"),
                                              ("system", "contributors", "contributors"), ("pat", "", "personal")])
def test_what_nobody_told(of, ring, stored):
    assert NoteFields((of,), ("system",)).told(ring).as_dict()["ring"] == stored


def test_a_note_written_as_a_file_may_choose_only_the_ring(cfg):
    ctx = SimpleNamespace(cfg=cfg, noted=SimpleNamespace(now=lambda: PAT))
    box = cfg.mind_dir / "inner/notes"
    box.mkdir(parents=True, exist_ok=True)
    for name, said, stored in (("a", "of: sam\nring: home\n", "home"), ("b", "ring: all\n", "personal"), ("c", "ring: home\nbetween_us: yes\n", "personal")):
        (box / f"{name}.md").write_text(page(said))
        note_owner.stamp_written(ctx, {"tool_name": "Write", "tool_input": {"file_path": str(box / f"{name}.md")}})
        fm = fm_of(box / f"{name}.md")
        assert (fm["of"], fm["ring"], "confidential" in fm) == ("pat", stored, name == "c")


# -- the drain ----------------------------------------------------------------------


@pytest.mark.parametrize("front, after", [
    ("of: partner\nring: family\n", "of: partner\nring: family\n"),
    ("of: partner\nring: whoever\n", "of: partner\nring: personal\n"),
    ("of: partner\n", "of: partner\nring: personal\n"),
    ("of: unknown\n", "of: unknown\nring: parents\n"),
    ("of: partner\nring: public\nbetween_us: true\n", "of: partner\nring: personal\n" + MARKED),
    ("of: partner\nring: public\nconfidential: true\n", "of: partner\nring: personal\n" + MARKED),
    ("", ""),                                                                       # written past the code
])
def test_a_new_vault_note(mind, front, after):  # noqa: F811
    drained(mind, f"tag: project\n{front}")
    assert read(fm_of(mind / "cortex-memory/projects/n.md")).lines() == after
    assert after in (mind / "cortex-memory/projects/n.md").read_text()


@pytest.mark.parametrize("there, added, ring", [
    ("home", "public", "home"), ("home", "home", "home"), ("public", "home", None), ("friends", "nonsense", None), ("personal", "home", None), ("home", "personal", None)])
def test_adding_somebody_elses_to_a_page(mind, there, added, ring):  # noqa: F811
    """Nothing goes on a page that more people may see than it. None: a note beside the page."""
    target = mind / "cortex-memory/research/barn.md"
    before = page(f"of: owner\nheard: alone\nring: {there}\n")
    target.write_text(before)
    drained(mind, f"tag: correction\ntarget: barn\nof: partner\nheard: alone\nring: {added}\n", "It is red.")
    if ring:
        assert (fm_of(target)["ring"], fm_of(target)["of"]) == (ring, ["owner", "partner"]) and "It is red." in target.read_text()
        return
    assert target.read_text() == before
    [beside] = [p for p in target.parent.glob("*.md") if p != target]
    assert (beside.stem, fm_of(beside)["of"]) == ("barn-n", "partner")
    assert "It is red." in beside.read_text() and "[[barn]]" in beside.read_text()
    [consumed] = (mind / "inner/notes/.consumed").rglob("n.md")
    assert "became: [[barn-n]] (beside the page)" in consumed.read_text()


def test_the_same_persons_come_together_and_keep_the_mark(mind):  # noqa: F811
    target = mind / "cortex-memory/research/barn.md"
    target.write_text(page("of: partner\nheard: alone\nring: personal\n"))
    drained(mind, "tag: correction\ntarget: barn\nof: partner\nheard: alone\nring: personal\n" + MARKED, "It is red.")
    assert read(fm_of(target)).lines() == "of: partner\nheard: alone\nring: personal\n" + MARKED
    drained(mind, "tag: correction\ntarget: barn\nof: partner\nheard: alone\nring: public\n", "Very red.", "m.md")
    assert read(fm_of(target)).lines() == "of: partner\nheard: alone\nring: personal\n" + MARKED


def test_an_old_page_takes_what_isnt_personal_and_stays_as_it_is(mind):  # noqa: F811
    target = mind / "cortex-memory/research/barn.md"
    target.write_text(page())
    drained(mind, "tag: correction\ntarget: barn\nof: owner\nring: home\n", "It is red.")
    text = target.read_text()
    assert "It is red." in text and "(from n.md) (home)" in text and not read(fm_of(target))
    drained(mind, "tag: correction\ntarget: barn\nof: owner\n", "I dread it.", "m.md")
    assert target.read_text() == text and "I dread it." in (target.parent / "barn-m.md").read_text()


def test_an_event_and_its_line(mind):  # noqa: F811
    drained(mind, "tag: meal\nof: partner\nring: home\n")
    drained(mind, "tag: meal\nof: partner\nring: home\n" + MARKED, name="m.md")
    first, second = map(json.loads, (mind / "memory/events.jsonl").read_text().splitlines())
    assert first["ring"] == "home" and "between_us" not in first
    assert (second["ring"], second["between_us"], second["confidential"]) == ("personal", True, True)
    assert "note_type" not in first["data"] and "ring" not in first["data"]


def test_the_mark_behind_a_line():
    me = frozenset({"me"})
    mine = NoteFields(("me",))
    assert [named(f, me) for f in (mine, mine.told("home"), PAT, PAT.told("home"), PAT.told("home", True), NoteFields())] == [
        " (personal)", " (home)", " (pat, personal)", " (pat, home)", " (pat, between us)", ""]


@pytest.mark.parametrize("a, b, merged", [("home", "home", "home"), ("home", "friends", None), ("personal", "home", None), ("personal", "personal", None)])
def test_duplicates(mind, a, b, merged):  # noqa: F811
    research = mind / "cortex-memory/research"
    for name, of, ring in (("red-barn-door", "owner", a), ("red-barn-doors", "partner", b)):
        (research / f"{name}.md").write_text(f"---\ntitle: The red barn door\ncreated: 2026-01-01\nof: {of}\nring: {ring}\n---\n\nIt is red.\n")
    assert stage_c.dedupe_merge(mind, 5, None) == (1 if merged else 0)
    left = [fm_of(p) for p in research.glob("*.md")]
    assert [f["ring"] for f in left] == [merged] if merged else len(left) == 2


@pytest.mark.parametrize("fields, pair", [("of: partner\nring: personal\n", False), ("of: partner\nring: home\n", True), ("of: owner\nring: personal\n", True)])
def test_combining(mind, monkeypatch, fields, pair):  # noqa: F811
    monkeypatch.setattr(stage_d, "_graph_distant", lambda *_a: True)
    a, b = (mind / "cortex-memory/research" / n for n in ("a.md", "b.md"))
    a.write_text(page("of: owner\nring: home\n"))
    b.write_text(page(fields))
    assert bool(stage_d._select_pair([a, b], vault=mind / "cortex-memory", processed_pairs=set())) is pair


def test_the_other_drain(mind):  # noqa: F811
    import datetime
    import pathlib

    where, today = pathlib.Path("cortex-memory/research/x.md"), datetime.date(2026, 1, 2)
    target = mind / where
    target.write_text(before := page("of: owner\nring: home\n"))
    steps.apply_action(PromoteToVault(target_path=where, new_content="Hush\n"), mind_dir=mind, today=today, whose=PAT)
    assert target.read_text() == before and fm_of(target.with_stem("x-v2"))["of"] == "pat"
    changes = [FrontmatterChange(key="ring", new_value="public"), FrontmatterChange(key="title", new_value="Shed")]
    assert steps.apply_diff(target, Diff(frontmatter_changes=changes))
    assert (fm_of(target)["ring"], fm_of(target)["title"]) == ("home", "Shed")
    steps.apply_diff(target, Diff(frontmatter_changes=[FrontmatterChange(key="ring", new_value="parents")]))
    assert fm_of(target)["ring"] == "parents"


# -- after it is written -------------------------------------------------------------------


@pytest.mark.parametrize("before, after, ok", [
    ("of: pat\nring: home\n", "of: pat\nring: parents\n", True),
    ("of: pat\nring: home\n", "of: pat\nring: personal\n" + MARKED, True),
    ("of: pat\nring: home\n", "of: pat\nring: family\n", False),
    ("of: pat\nring: home\n", "of: pat\nring: whatever\n", True),                      # personal
    ("of: pat\n", "of: pat\nring: parents\n", False),                                 # it was personal
    ("of: pat\nring: personal\n" + MARKED, "of: pat\nring: personal\n", False),
    ("of: pat\nring: personal\n", "of: sam\nring: personal\n", False),
    ("of: pat\nring: personal\n", "", False),
    ("", "ring: public\n", False), ("", "ring: parents\n", True), ("", "", True),
    ("of:\n  - pat\n  - sam\nring: home\n", "of: [pat, sam]\nring: home\n", True),
])
def test_what_an_edit_may_do(before, after, ok):
    assert (widens(page(before), page(after, "Other text.")) == "") is ok


def test_file_tools_cant_move_a_note_out(cfg):
    ctx = SimpleNamespace(cfg=cfg)
    vault = cfg.mind_dir / "cortex-memory"
    vault.mkdir(parents=True, exist_ok=True)
    note = vault / "barn.md"
    note.write_text(page("of: pat\nring: home\n"))
    edit = {"file_path": str(note), "old_string": "ring: home", "new_string": "ring: public"}
    assert "from home to public" in note_owner.refuse_widening(ctx, "Edit", edit)
    assert note_owner.refuse_widening(ctx, "mcp__alice__edit_file", {**edit, "path": str(note)})
    assert note_owner.refuse_widening(ctx, "Write", {"file_path": "cortex-memory/barn.md", "content": page("of: pat\nring: public\n")}, str(cfg.mind_dir))
    assert not note_owner.refuse_widening(ctx, "Edit", {**edit, "new_string": "ring: parents"})
    assert not note_owner.refuse_widening(ctx, "Edit", {"file_path": str(note), "old_string": "Old", "new_string": "New"})
    assert not note_owner.refuse_widening(ctx, "Write", {"file_path": str(vault / "new.md"), "content": page("ring: public\n")})
    elsewhere = cfg.mind_dir / "x.md"
    elsewhere.write_text(note.read_text())
    assert not note_owner.refuse_widening(ctx, "Edit", {**edit, "file_path": str(elsewhere)})


def test_the_daemon_and_its_jobs_ask(turn):  # noqa: F811
    d = turn.daemon
    note = d.cfg.mind_dir / "cortex-memory/barn.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(page("of: pat\nring: home\n"))
    call = {"tool_name": "Edit", "tool_input": {"file_path": str(note), "old_string": "ring: home", "new_string": "ring: public"}}
    for hook in (d._pretooluse_hook, d._job_pretooluse_hook):
        out = asyncio.run(hook(call, "x", None))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert asyncio.run(hook({**call, "tool_input": {**call["tool_input"], "new_string": "ring: parents"}}, "x", None)) == {}


def test_only_those_who_told_it_move_it_out():
    text = page("of: pat\nheard: alone\nring: personal\n" + MARKED)
    out = moved_out(text, "family", asked_by=["pat"])
    assert "ring: family" in out and "between_us" not in out and "confidential" not in out and "Old text." in out
    for asked_by in ([], ["owner"], ["unknown"]):
        with pytest.raises(PermissionError):
            moved_out(text, "family", asked_by=asked_by)
    with pytest.raises(ValueError):
        moved_out(text, "everyone", asked_by=["pat"])
    both = page("of: [pat, sam]\nring: home\n")
    with pytest.raises(PermissionError):
        moved_out(both, "public", asked_by=["pat"])
    assert "ring: public" in moved_out(both, "public", asked_by=["sam", "pat"])
    for nobody in ("unknown", "system", "[pat, unknown]"):
        with pytest.raises(PermissionError):
            moved_out(page(f"of: {nobody}\nring: home\n"), "public", asked_by=["pat", "unknown", "system"])


def test_anybody_moves_it_in():
    text = page("of: pat\nring: friends\n")
    assert "ring: home" in moved_in(text, "home") and "confidential: true" in moved_in(text, between_us=True)
    with pytest.raises(PermissionError):
        moved_in(text, "public")


# -- thinking ------------------------------------------------------------------------------------


def test_thinking_gets_the_list_as_it_is():
    prelude, active = PromptFragmentLoader().load_prelude(), build_active_prompt()
    scaffold = (ROOT / "templates/mind-scaffold/prompts/thinking-bootstrap.md").read_text()
    for text in (prelude, active, scaffold):
        assert explained() in text and "never outwards" in text and "NOTE_RINGS" not in text


def test_a_note_between_us_is_a_confidence_for_the_privacy_check(turn):  # noqa: F811
    """What a stopped text rested on is shown to the owner, unless it was such a note (outbound_privacy)."""
    from alice_speaking.outbound_privacy.sources import _confidence

    [tool] = [t for t in inner.build(turn.daemon.cfg, note_fields=lambda: NoteFields(("friend",), ("alone",))) if t.name == "append_note"]
    for between_us in (True, False):
        asyncio.run(tool.handler({"content": f"plum {between_us}", "tag": "x", "ring": "home", "between_us": between_us}))
    found = {_confidence(p) for p in (turn.daemon.cfg.mind_dir / "inner/notes").glob("*.md")}
    assert found == {None, "\nplum True\n"}
