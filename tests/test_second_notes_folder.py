"""The second folder of notes, ``cortex-memory-research`` (``indexer/folders.py``): pages that move there are found, linked and
counted as before, are never changed by the tidying, and aren't in the everyday lookup. All notes are invented."""

from __future__ import annotations

import asyncio
import datetime
import json
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from alice_forge.dispatcher.helpers import _find_resolving_research_note
from alice_forge.sm.legacy.handlers import designed
from alice_speaking import note_owner, private_notes
from alice_speaking.outbound_privacy import sources as privacy
from alice_speaking.retrieval import cue_runner, note_search
from alice_speaking.retrieval.readers import Sight
from alice_speaking.tools import memory as memory_tool
from alice_speaking.tools.search_notes import render
from alice_thinking.memory_worker import correction_cascade, stage_b, stage_c, stage_d
from alice_thinking.memory_worker.vault_index import VaultIndex
from alice_thinking.vault_state import _has_recent_research_corpus
from alice_thinking.workflow import harness
from indexer import folders
from indexer.build_index import build, needs_rebuild
from indexer.yaml_lite import split_frontmatter
from metrics import vault_health as vh
from metrics.pagerank_metric import compute_weighted_sum
from tests.test_memory_worker_vault_index import a_vault, mind, note  # noqa: F401 — ``mind`` is a fixture
from viewer import cluster_registry, sources as viewer
from watchers import github

TODAY = datetime.date(2026, 1, 31)


def move(mind, *names):  # noqa: F811
    """The pages of these names out of ``research/``, their times kept."""
    there = mind / folders.SECOND / "research"
    there.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.move(mind / f"cortex-memory/research/{name}.md", there / f"{name}.md")
    return there


def index_of(mind):  # noqa: F811
    db = mind / "inner/state/cortex-index.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    build(mind / "cortex-memory", db)
    return db


def snapshot(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.name.endswith(".lock")}


# ---- nothing changes for the pages that stay -----------------------------------


def seen(mind):  # noqa: F811
    """What the programs say, by page."""
    vault = mind / "cortex-memory"
    index = VaultIndex(vault)
    db = index_of(mind)
    own = {n.rel for n in index}
    linked = vh.count_inbound_links(vault)
    return {
        "broken": [(n.rel, t) for n in index for t in n.links if t and t.lower() not in index.stems()],
        "orphans": [n.rel for n in index if stage_c._groomable(n) and stage_c._is_orphan(n, index)],
        "decay": [(p.relative_to(vault).as_posix(), s) for s, p in stage_d._iter_decay_candidates(vault, TODAY, 0.0, index)],
        "degree": {n.rel: index.all_links_degree(n.path) for n in index},
        "vh broken": vh.count_broken_wikilinks(vault)[1], "vh orphans": vh.count_orphans(vault)[1],
        "vh links": {k: v for k, v in linked.items() if k in own},
        "structural": {n.rel: vh._count_structural_inbound(n.stem, db) for n in index},
        "linked at all": {k: v > 0 for k, v in compute_weighted_sum(db).items()},
    }


def test_the_pages_that_stay_are_seen_as_before(mind):  # noqa: F811
    a_vault(mind, 160)
    before = seen(mind)
    ratio = vh.count_tier1_ratio(mind / "cortex-memory")
    names = sorted(p.stem for p in (mind / "cortex-memory/research").glob("*.md"))[::2]
    move(mind, *names)
    gone = {f"research/{n}.md" for n in names}
    after = seen(mind)
    assert len(names) > 15 and before["orphans"] and before["broken"] and before["vh links"]
    for key, was in before.items():
        if isinstance(was, dict):
            stays = {k: v for k, v in was.items() if k not in gone and k not in names}
        else:
            stays = [x for x in was if (x if isinstance(x, str) else x[0]) not in gone]
        assert after[key] == stays, key
    assert vh.count_tier1_ratio(mind / "cortex-memory") == ratio


@pytest.mark.parametrize("empty", [False, True])
def test_without_the_folder_or_with_an_empty_one(mind, empty):  # noqa: F811
    a_vault(mind, 60)
    before = seen(mind)
    assert folders.self_study(mind) == mind / "cortex-memory/research"
    if empty:
        (mind / folders.SECOND).mkdir()
    assert seen(mind) == before
    assert (mind / "inner/state/cortex-research-index.db").exists() == empty


# ---- the tidying ----------------------------------------------------------------


def test_the_tidying_changes_nothing_there(mind):  # noqa: F811
    text = "one two three four five six seven eight nine ten " * 4
    note(mind, "dailies/2025-01-02.md")
    note(mind, "projects/barn.md", "The barn.")
    note(mind, "research/copy-a.md", text, "title: Same\ntags: [barn]\n")
    note(mind, "research/copy-b.md", text, "title: Same\n")
    note(mind, "research/far.md", "[[2025-01-02]] [[copy-b]] [[old]]")
    note(mind, "projects/old.md", "[[barn]]", "status: resolved\n")
    there = move(mind, "far")
    before = snapshot(there)
    cfg = stage_c.StageCConfig(max_items_per_category=9, archive_stale_open_dry_run=False)
    report = stage_c.run(mind, config=cfg)
    stage_d.run(mind, config=stage_d.StageDConfig(enabled=False), today=TODAY)
    assert snapshot(there) == before and report.archive == 1
    vault = mind / "cortex-memory"
    assert (vault / "research/copy-b.md").exists()          # its link couldn't be changed
    assert (vault / "projects/old.md").exists()             # linked from there, so not put away
    assert vh.count_broken_wikilinks(vault)[0] == 0


def test_a_copy_nobody_there_links_to_is_merged_and_labels_stay(mind):  # noqa: F811
    text = "one two three four five six seven eight nine ten " * 4
    note(mind, "research/one.md", text, 'title: Same\ntopics: [barn]\nstate: replaced\nreplaced_by: "two"\nof: pat\nring: home\n')
    note(mind, "research/two.md", text, 'title: Same\ncreated: 2025-12-01\ntopics: [barn, well]\nkind: fact\nstate: current\n'
         'summary: "Doors: \\"red\\" and blue"\nof: pat\nring: home\n')
    assert stage_c.dedupe_merge(mind, 5, None) == 1
    fm, _ = split_frontmatter((mind / "cortex-memory/research/one.md").read_text())
    assert fm["topics"] == ["barn", "well"] and (fm["kind"], fm["state"], fm["ring"], fm["of"]) == ("fact", "current", "home", "pat")
    assert "replaced_by" not in fm and fm["summary"] == 'Doors: \\"red\\" and blue'


@pytest.mark.parametrize("pages, changed", [
    ([{"state": "current"}, {"state": "replaced", "replaced_by": "a"}], {}),
    ([{}, {"state": "replaced", "replaced_by": "c"}], {"state": "replaced", "replaced_by": "c"}),
    ([{"state": "done"}, {"state": "replaced", "replaced_by": "c", "kind": "log"}], {"kind": "log"}),
    ([{"state": "replaced", "replaced_by": "[[b]]"}, {}], {"state": None, "replaced_by": None}),
])
def test_labels_of_a_merged_page(pages, changed):
    assert stage_c._labels_together(list(zip("ab", pages))) == changed


def test_a_part_keeps_the_labels(mind):  # noqa: F811
    part = "\n".join(["words"] * 150)
    note(mind, "research/long.md", f"Start.\n\n## Doors\n{part}\n\n## Roof\n{part}",
         'topics: [barn, well]\nkind: fact\nstate: replaced\nreplaced_by: "newer"\nsummary: "On doors: and roofs"\nof: pat\nring: home\n')
    assert stage_c.atomize(mind, 1, None) == 1
    for name in ("long-doors", "long-roof", "long"):
        fm, _ = split_frontmatter((mind / f"cortex-memory/research/{name}.md").read_text())
        assert fm["topics"] == ["barn", "well"] and (fm["kind"], fm["state"], fm["replaced_by"]) == ("fact", "replaced", "newer")
        assert (fm["summary"], fm["of"], fm["ring"]) == ("On doors: and roofs", "pat", "home")


def test_a_correction_finds_a_page_that_moved(mind):  # noqa: F811
    note(mind, "research/2026-01-01-count.md", "There are 5.")
    note(mind, "research/count-correction.md", "That was wrong.", "note_type: correction\nsupersedes: count\n")
    citing = note(mind, "projects/barn.md", "See [[2026-01-01-count]].")
    note(mind, "research/also.md", "See [[2026-01-01-count]].")
    there = move(mind, "2026-01-01-count", "also")
    before = snapshot(there)
    report = correction_cascade.detect_corrections(mind)
    assert [(u.corrected_slug, u.referencing_slug) for u in report.unpropagated] == [("2026-01-01-count", "barn")]
    stage_c.run(mind, config=stage_c.StageCConfig(max_items_per_category=0, max_items={"corrections": 5}))
    assert "[[count-correction" in citing.read_text() and snapshot(there) == before


@pytest.mark.parametrize("target", ["count", "research/count", "cortex-memory/research/count.md", "cortex-memory-research/research/count.md",
                                    "count. Now there are 6"])
@pytest.mark.parametrize("indexed", [False, True])
def test_an_addition_goes_on_the_page_that_moved(mind, target, indexed):  # noqa: F811
    note(mind, "research/count.md", "There are 5.")
    there = move(mind, "count")
    if indexed:
        index_of(mind)
    (mind / "inner/notes/n.md").write_text(f"---\ntag: finding\n---\n\nTarget: {target}\n\nNow there are 6.\n")
    stage_b.run(mind)
    assert "Now there are 6" in (there / "count.md").read_text()
    assert not list((mind / "cortex-memory").rglob("count*.md"))


def test_what_may_not_go_on_that_page_is_a_note_of_the_vault(mind):  # noqa: F811
    note(mind, "research/count.md", "There are 5.", "of: sam\nring: public\n")
    there = move(mind, "count")
    (mind / "inner/notes/n.md").write_text("---\ntag: finding\nof: pat\nring: personal\n---\n\nTarget: count\n\nFor me alone.\n")
    before = snapshot(there)
    stage_b.run(mind)
    assert snapshot(there) == before
    [beside] = (mind / "cortex-memory/research").glob("count-*.md")
    assert "ring: personal" in beside.read_text()


def test_combining_two_notes_writes_there(mind):  # noqa: F811
    front = "updated: 2026-01-30\n"
    note(mind, "research/a.md", "x", front), note(mind, "research/b.md", "y", front)
    move(mind, "a")
    journal = mind / "journal.jsonl"
    done = stage_d.run(mind, config=stage_d.StageDConfig(archive_enabled=False), today=TODAY, journal_path=journal,
                       synthesizer=lambda *_a: stage_d.SynthesizerOutput(null=False, title="Both", body="Text."))
    [page] = (mind / folders.SECOND / "research").glob("*recombination*.md")
    assert (mind / "cortex-memory" / done.synthesis_path).resolve() == page.resolve()
    assert not list((mind / "cortex-memory").rglob("*recombination*.md"))
    stage_d.register_verifiers(mind)
    entry = SimpleNamespace(detail=json.loads(journal.read_text().splitlines()[0])["detail"])
    assert stage_d.journal_mod._VERIFIERS["recombination"](entry)


# ---- the index and the search ------------------------------------------------------


def a_small_one(mind):  # noqa: F811
    note(mind, "projects/barn.md", "The barn has a red door. [[night-seven]] [[nowhere]]")
    note(mind, "research/night-seven.md", "Decay of notes about doors, night seven. [[barn]] [[lost]]")
    note(mind, "research/secret.md", "Decay, for pat alone.", "of: pat\nring: personal\n")
    move(mind, "night-seven", "secret")
    return index_of(mind)


def test_two_indexes(mind):  # noqa: F811
    db = a_small_one(mind)
    second = mind / "inner/state/cortex-research-index.db"
    ask = lambda d, q: sqlite3.connect(d).execute(q).fetchall()  # noqa: E731
    assert ask(db, "SELECT slug FROM notes") == [("barn",)]
    assert sorted(ask(second, "SELECT slug FROM notes")) == [("night-seven",), ("secret",)]
    assert ask(db, "SELECT target_slug FROM links WHERE resolved = 0") == [("nowhere",)]
    assert ask(second, "SELECT target_slug FROM links WHERE resolved = 0") == [("lost",)]
    vault = mind / "cortex-memory"
    assert not needs_rebuild(vault, db)
    (mind / folders.SECOND / "research/new.md").write_text("new")
    assert needs_rebuild(vault, db)
    build(vault, db)
    shutil.rmtree(mind / folders.SECOND)
    assert needs_rebuild(vault, db)
    build(vault, db)
    assert not second.exists() and not needs_rebuild(vault, db)


def search(mind, query, readers=(), **kw):  # noqa: F811
    return asyncio.run(note_search.search_notes(query, {"min_score": 0, "observability": False}, mind_dir=mind, sight=Sight(readers), **kw))


def test_she_finds_them_on_purpose_or_when_nothing_else_fits(mind):  # noqa: F811
    db = a_small_one(mind)
    slugs = lambda r: [h.slug for h in r.hits]  # noqa: E731
    assert slugs(search(mind, "door")) == ["barn"]
    found = search(mind, "door", self_study=True)
    assert slugs(found) == ["night-seven"] and found.hits[0].path.is_file()
    assert slugs(search(mind, "decay")) != [] and "own memory" in render("decay", search(mind, "decay"), mind)
    assert search(mind, "submarine").outcome == "nothing"
    assert [c.slug for c in cue_runner._search(db, ["decay"], [], limit=5, line_cap=1, min_score=0, sight=Sight(()))] == []
    others = search(mind, "decay", readers=("sam",))
    assert slugs(others) == ["night-seven"] and "somebody else's" in others.left_out
    shutil.rmtree(mind / folders.SECOND)
    assert slugs(search(mind, "door", self_study=True)) == ["barn"] and search(mind, "decay").outcome == "nothing"


def test_read_memory(mind):  # noqa: F811
    a_small_one(mind)
    note(mind, "research/stays.md", "Here.")

    def read(pattern, readers=()):
        [tool] = memory_tool.build(SimpleNamespace(mind_dir=mind), sight=lambda: Sight(readers))
        return asyncio.run(tool.handler({"pattern": pattern}))["content"][0]["text"]

    for pattern in ("research/night-seven.md", "cortex-memory/research/night-seven.md", "cortex-memory-research/research/night-seven.md"):
        assert "night seven" in read(pattern)
    assert "night-seven" not in read("research/*") and "night-seven" in read("cortex-memory-research/research/*")
    assert "for pat alone" in read("research/secret.md") and "for pat alone" not in read("research/secret.md", ("sam",))


# ---- whoever goes by a path ----------------------------------------------------------


def test_what_guards_the_notes_guards_these_too(mind):  # noqa: F811
    there = move(mind)
    page = there / "x.md"
    page.write_text("---\nof: pat\nring: home\n---\n\nHello\n")
    assert private_notes.place(str(page), None, mind) == "note"
    given = {"file_path": str(page), "old_string": "ring: home", "new_string": "ring: public"}
    assert "from home to public" in note_owner.refuse_widening(SimpleNamespace(cfg=SimpleNamespace(mind_dir=mind)), "Edit", given)
    assert privacy._note_paths([], {"x"}, mind) == privacy._note_paths(["research/x.md"], set(), mind) == {page.resolve()}


def test_helpers_find_a_page_that_moved(mind, monkeypatch):  # noqa: F811
    note(mind, "research/done.md", "Done.", "resolves_workflow_item: ITEM-1\nresolves_issue: 7\ncanvas_paper: true\n")
    note(mind, "research/other.md", "Other.")
    research = mind / "cortex-memory/research"
    there = move(mind, "done", "other")
    assert harness._research_note_resolves(SimpleNamespace(id="ITEM-1"), mind)
    assert _find_resolving_research_note(7, research) == there / "done.md"
    monkeypatch.setattr(designed, "DESIGNS_DIR", mind / "cortex-memory/designs")
    monkeypatch.setattr(designed, "RESEARCH_NOTES_DIR", research)
    assert designed._resolve_design_note_path("done") == there / "done.md"
    assert "Done." in github._read_design_note(mind, "done")
    assert _has_recent_research_corpus(mind, now=datetime.datetime.now())[0]
    assert [p["slug"] for p in viewer.list_research_papers(mind)] == ["done"]
    assert viewer.read_research_paper(mind, "done") and viewer.read_research_note(mind, "other")


def test_the_graph_has_them_where_they_were(mind):  # noqa: F811
    note(mind, "projects/barn.md", "[[night]]"), note(mind, "research/night.md", "[[barn]]")
    move(mind, "night")
    nodes, edges = viewer.read_memory_graph(mind)
    assert {n.id: n.folder for n in nodes} == {"cortex-memory/projects/barn": "cortex-memory/projects",
                                              "cortex-memory-research/research/night": "cortex-memory/research"}
    assert len(edges) == 2 and [r["label"] for r in viewer.search_memory(mind, "night")][:1] == ["night"]


def test_a_cluster_keeps_its_name_when_its_pages_move():
    def rebuild(ids, before):
        return cluster_registry.rebuild(cluster_members={"c0": ids}, cluster_top_hubs={"c0": ids[:1]}, label_by_id={i: "barn" for i in ids},
                                        prev_registry=before)[0]["entries"]

    first = rebuild([f"cortex-memory/research/{i}" for i in range(5)], {})
    second = rebuild([f"cortex-memory-research/research/{i}" for i in range(5)], {"entries": first})
    assert list(second) == list(first) and second["cl-barn"]["drift"] == 0
