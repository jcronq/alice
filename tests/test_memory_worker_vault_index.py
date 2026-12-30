"""The memory worker reads the vault once per run, finds what it found before, and says how far it got.

The notes are invented. ``_slow_*`` ask each question the way the worker used to: all files, for each note.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import random
import re

import pytest

from alice_thinking import memory_worker_stall as stall
from alice_thinking._frontmatter import render_frontmatter, with_fields
from alice_thinking.memory_worker import correction_cascade, stage_b, stage_c, stage_d, vault_index, wake
from alice_thinking.memory_worker.correction_cascade_auto_propagate import auto_propagate
from alice_thinking.memory_worker.vault_index import VaultIndex
from indexer.yaml_lite import split_frontmatter
from metrics.vault_health import DEFAULT_DECAY_SCORE_THRESHOLD, compute_decay_score

TODAY = datetime.date(2026, 1, 31)


@pytest.fixture
def mind(tmp_path: pathlib.Path) -> pathlib.Path:
    for folder in ("cortex-memory/research", "cortex-memory/projects", "cortex-memory/dailies", "memory", "inner/notes", "config"):
        (tmp_path / "mind" / folder).mkdir(parents=True)
    return tmp_path / "mind"


def note(mind: pathlib.Path, rel: str, body: str = "Text.", front: str = "") -> pathlib.Path:
    path = mind / "cortex-memory" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {path.stem}\ncreated: 2025-11-01\n{front}---\n\n{body}\n", encoding="utf-8")
    return path


def settings(mind: pathlib.Path, **memory_worker) -> None:
    (mind / "config/alice.config.json").write_text(json.dumps({"memory_worker": memory_worker}))


def run_wake(mind: pathlib.Path, tmp_path: pathlib.Path, monkeypatch) -> list[dict]:
    log = tmp_path / "worker.log"
    monkeypatch.setattr(wake, "MEMORY_WORKER_LIVENESS_PATH", tmp_path / "alive")
    monkeypatch.setattr("sys.argv", ["w", "--mind", str(mind), "--log", str(log), "--state-dir", str(tmp_path),
                                     "--journal", str(tmp_path / "journal.jsonl")])
    monkeypatch.setattr(stage_d, "_default_synthesizer", lambda *_a: stage_d.SynthesizerOutput(null=True))
    assert wake.main() == 0
    return [json.loads(line) for line in log.read_text().splitlines()]


def a_vault(mind: pathlib.Path, n: int = 120) -> None:
    """Links in all the ways there are: in the body, in code, in the frontmatter, by path, with an alias."""
    rnd = random.Random(7)
    names = [f"{rnd.choice(['barn', 'well', 'Gate', 'orchard'])}-{i}" for i in range(n)]
    shapes = ["[[{}]]", "[[research/{}]]", "[[{}|the thing]]", "[[{}#Part]]", "`[[{}]]`", "\n```\n[[{}]]\n```\n", "[[{}-gone]]"]
    for i, name in enumerate(names):
        folder = rnd.choice(["research", "research", "projects", "reference", "decisions", "dailies", "archive", "tools", ".hidden"])
        body = " ".join(rnd.choice(shapes).format(rnd.choice(names)) for _ in range(rnd.randrange(14)))
        front = rnd.choice(["", f'related: ["[[{rnd.choice(names)}]]", "[[{rnd.choice(names)}]]"]\n', f'up: "[[{rnd.choice(names)}]]"\n'])
        if i % 17 == 0:
            name, front = f"{name}-correction", front + f"note_type: correction\nsupersedes: {rnd.choice(names)}\n"
        note(mind, f"{folder}/{name}.md", body, front + f"access_count: {rnd.randrange(4)}\n")


# ---- the same as before ------------------------------------------------------


def _slow_degree(vault: pathlib.Path, target: pathlib.Path) -> int:
    count = 0
    for md in vault.rglob("*.md"):
        if md == target or any(p.startswith(".") for p in md.relative_to(vault).parts):
            continue
        fm, body = split_frontmatter(md.read_text())
        texts = [body, *(x for v in fm.values() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str))]
        links = {m[1].strip().rsplit("/", 1)[-1].lower() for t in texts for m in vault_index.WIKILINK_RE.finditer(t)}
        count += target.stem.lower() in links
    return count


def test_links_are_counted_as_before(mind):
    a_vault(mind)
    vault = mind / "cortex-memory"
    index = VaultIndex(vault)
    counts = {n.rel: index.all_links_degree(n.path) for n in index}
    assert counts == {n.rel: _slow_degree(vault, n.path) for n in index} and max(counts.values()) > 5


def test_decayed_notes_are_the_same(mind):
    a_vault(mind)
    vault = mind / "cortex-memory"
    index = VaultIndex(vault)
    slow = []
    for md in vault.rglob("*.md"):
        parts = md.relative_to(vault).parts
        if parts[0] in stage_d._DECAY_EXCLUDED_TOP_DIRS or parts[0].startswith("."):
            continue
        fm, body = split_frontmatter(md.read_text())
        inbound = {
            other for other in vault.rglob("*.md")
            if (p := other.relative_to(vault).parts)[0] not in stage_d._DECAY_EXCLUDED_TOP_DIRS and not p[0].startswith(".")
            and md.stem.lower() in {m[1].strip().rsplit("/", 1)[-1].lower()
                                    for m in vault_index.WIKILINK_RE.finditer(split_frontmatter(other.read_text())[1])}
        }
        score = compute_decay_score(fm, body, len(inbound), vault, note_path=md, today=TODAY)
        if score >= DEFAULT_DECAY_SCORE_THRESHOLD and not (
            len(inbound) < 10 and stage_d._phase_2_5_exempt(len(inbound), _slow_degree(vault, md))
        ):
            slow.append((score, md))
    slow.sort(key=lambda t: (-t[0], str(t[1])))
    assert stage_d._iter_decay_candidates(vault, TODAY, index=index) == slow and slow


def test_near_titles_are_the_ones_each_with_each_would_find():
    rnd = random.Random(3)
    titles = ["", "a", "ab", "barn", "barns", "a barn"]
    for _ in range(150):
        words = " ".join(rnd.choice(["barn", "door", "is", "red", "old", "7", "9"]) for _ in range(rnd.randrange(1, 6)))
        cut = rnd.randrange(len(words))
        titles += [words, words[:cut] + rnd.choice("xyz") + words[cut + rnd.randrange(3):]]
    slow = {(i, j) for i in range(len(titles)) for j in range(i + 1, len(titles))
            if stage_c._levenshtein(titles[i], titles[j]) < stage_c.FUZZY_TITLE_DISTANCE}
    assert {(i, j) for i, js in stage_c._near(titles).items() for j in js} == slow and len(slow) > 50


def test_a_change_is_seen_after_it_is_told(mind):
    old, other = note(mind, "research/barn.md"), note(mind, "research/other.md", "[[barn]]")
    index = VaultIndex(mind / "cortex-memory")
    assert index.all_links_degree(old) == 1
    other.write_text("nothing")
    index.refresh(other)
    assert index.all_links_degree(old) == 0
    old.unlink()
    index.refresh(old)
    assert index.get(old) is None and "barn" not in index.stems()


# ---- once per run ------------------------------------------------------------


def test_no_file_is_read_again_and_again(mind, tmp_path, monkeypatch):
    """Each of the steps may look at a file, but none once for every note: 700 files were 1.3 seconds a note."""
    a_vault(mind, 200)
    settings(mind, stage_c={"max_items_per_category": 0}, stage_d={"max_archive": 0})
    reads: dict[str, int] = {}
    for name in ("read_text", "read_bytes", "open"):
        real = getattr(pathlib.Path, name)

        def counted(self, *a, _real=real, **kw):
            if self.suffix == ".md" and "dailies" not in self.parts:
                reads[str(self)] = reads.get(str(self), 0) + 1
            return _real(self, *a, **kw)

        monkeypatch.setattr(pathlib.Path, name, counted)
    run_wake(mind, tmp_path, monkeypatch)
    assert len(reads) > 150 and max(reads.values()) < 40 and sum(reads.values()) < 8 * len(reads)


def test_each_step_is_reported_with_the_next(mind, tmp_path, monkeypatch):
    monkeypatch.setattr(stage_c, "run", lambda *_a, **_k: 1 / 0)
    events = run_wake(mind, tmp_path, monkeypatch)
    stages = events[:-1]
    assert [e["stage"] for e in stages] == list(wake._Steps.ORDER)
    assert [e["next"] for e in stages] == [*wake._Steps.ORDER[1:], "heartbeat"]
    assert [e["stage"] for e in stages if e["error"]] == ["stage_c"]
    assert events[-1]["event"] == "memory_worker_heartbeat" and events[-1]["seconds"] >= 0
    assert (tmp_path / stall.COMPLETE).exists() and wake.COMPLETE_FILENAME == stall.COMPLETE


def test_a_run_that_is_killed_leaves_its_steps_and_no_heartbeat(mind, tmp_path, monkeypatch):
    def killed(*_a, **_k):
        raise SystemExit(143)

    monkeypatch.setattr(stage_d, "run", killed)
    with pytest.raises(SystemExit):
        run_wake(mind, tmp_path, monkeypatch)
    events = [json.loads(line) for line in (tmp_path / "worker.log").read_text().splitlines()]
    assert events[-1]["next"] == "stage_d" and not (tmp_path / stall.COMPLETE).exists()
    assert stall._stuck_in(tmp_path / "worker.log") == "stage_d"


# ---- on, and not getting through ---------------------------------------------


def look(mind, state, at, until):
    """The watchdog's look, every ten minutes."""
    found = []
    while at <= until:
        if path := stall.check(mind, state, now=at):
            found.append(path)
        at += 600
    return found


def test_two_hours_without_a_whole_run(mind, tmp_path):
    settings(mind, enabled=True)
    state, t0 = tmp_path / "state", 1_800_000_000.0
    assert look(mind, state, t0, t0 + 7000) == []                      # just switched on
    (state / stall.LOG).write_text('{"event": "memory_worker_stage", "stage": "stage_b", "next": "stage_c"}\n')
    [path] = look(mind, state, t0 + 7200, t0 + 7200 + 80_000)          # once, not at every look
    assert "`stage_c`" in path.read_text() and "never" in path.read_text()
    assert len(look(mind, state, t0 + 87_600, t0 + 100_000)) == 1      # and again after a day
    (state / stall.COMPLETE).touch()
    os.utime(state / stall.COMPLETE, (t0 + 100_300, t0 + 100_300))
    assert look(mind, state, t0 + 100_600, t0 + 107_000) == [] and not (state / stall.ALERTED).exists()
    events = [json.loads(line)["event"] for line in (mind / "memory/events.jsonl").read_text().splitlines()]
    assert events == ["memory_worker_stalled", "memory_worker_stalled", "memory_worker_recovered"]


def test_off_or_not_running_is_no_stall(mind, tmp_path):
    state, t0 = tmp_path / "state", 1_800_000_000.0
    settings(mind, enabled=True)
    assert look(mind, state, t0, t0 + 6000) == []
    assert look(mind, state, t0 + 90_000, t0 + 96_000) == []           # she was down for a day
    settings(mind, enabled=False)
    assert look(mind, state, t0 + 96_600, t0 + 200_000) == []
    settings(mind, enabled=True)
    assert look(mind, state, t0 + 200_600, t0 + 207_000) == []


# ---- a page, and the text behind it ------------------------------------------


@pytest.mark.parametrize("line, page", [
    ("Target: barn. 2026-01-02: it is red.", "projects/barn.md"),
    ("Target: projects/barn.md. It is red.", "projects/barn.md"),
    ("Target: cortex-memory/projects/barn: it is red.", "projects/barn.md"),
    ("Target: [[barn]]. It is red.", "projects/barn.md"),
    ("Target: `barn` (the door): it is red.", "projects/barn.md"),
    ("Target: barn — it is red.", "projects/barn.md"),
    ("Target: barn, the door. It is red.", "projects/barn.md"),
    ("Target: v1.2-notes. It is red.", "projects/v1.2-notes.md"),
    ("Target: barn doors. They are red.", None),                       # another thing
    ("Target: the barn. It is red.", None),
    ("Target: barn, shed. Both are red.", None),                       # two pages
    ("Target: barn, and [[shed]]: red.", None),
    ("Target: twice. It is red.", None),                               # two of this name
    ("Target: gone. It is red.", None),
    ("Target: put-away. It is red.", None),                            # in the archive
    ("Target: ../../outside. It is red.", None),
])
def test_the_page_a_target_line_begins_with(mind, line, page):
    for rel in ("projects/barn.md", "projects/shed.md", "projects/v1.2-notes.md", "projects/twice.md", "research/twice.md",
                "archive/put-away.md"):
        note(mind, rel)
    (mind.parent / "outside.md").write_text("outside")
    before = {p: p.read_text() for p in (mind / "cortex-memory").rglob("*.md")}
    (mind / "inner/notes/n.md").write_text(f"---\ntag: project\nnote_type: fleeting\n---\n\n{line}\n")
    report = stage_b.run(mind)
    changed = [p.relative_to(mind / "cortex-memory").as_posix() for p, text in before.items() if p.read_text() != text]
    assert changed == ([page] if page else []) and (report.routed_target, report.routed_concept) == ((1, 0) if page else (0, 1))
    assert (mind.parent / "outside.md").read_text() == "outside"
    if page:
        assert line in (mind / "cortex-memory" / page).read_text()


def test_a_target_outside_the_vault_is_none(mind):
    (mind / "secret.md").write_text("mine")
    (mind / "inner/notes/n.md").write_text("---\ntag: project\ntarget: ../secret.md\n---\n\nIt is red.\n")
    stage_b.run(mind)
    assert (mind / "secret.md").read_text() == "mine"


# ---- what grooming may touch --------------------------------------------------


def test_a_header_keeps_every_line_that_isnt_meant():
    text = "---\ntitle: A   # said so\nnested:\n  a: 1\n  b: [x]\nrelated:\n  - one\n  - two\nupdated: 2020-01-01\n---\n\nBody\n---\nMore\n"
    out = with_fields(text, {"updated": "2026-01-02", "related": ["[[three]]"], "status": "archived"})
    assert out == ("---\ntitle: A   # said so\nnested:\n  a: 1\n  b: [x]\nrelated: [\"[[three]]\"]\nupdated: 2026-01-02\n"
                   "status: archived\n---\n\nBody\n---\nMore\n")
    assert with_fields("Only text\n", {"updated": "2026-01-02"}) == "---\nupdated: 2026-01-02\n---\nOnly text\n"


@pytest.mark.parametrize("item", ["###", "# x", "? y", "a: b", "- z", "&c", "*d", "%e", "plain", "2026-01-02"])
def test_a_list_can_be_read_again(item):
    import yaml

    assert list(map(str, yaml.safe_load(render_frontmatter({"words": [item, "last"]})[4:-5])["words"])) == [item, "last"]


LONG = "line\n" * 130


def test_a_long_note_comes_apart_once(mind):
    page = note(mind, "research/barn.md", f"Begin.\n\n## Door\n\n{LONG}\n## Roof\n\n{LONG}```\n## no heading\n```\n\n## Related\n\n- [[shed]]\n",
                "nested:\n  a: 1\n")
    one = note(mind, "research/well.md", f"## Only\n\n{LONG}{LONG}")
    whole = one.read_text()
    assert stage_c.atomize(mind, 5, None) == 1 and stage_c.atomize(mind, 5, None) == 0
    assert one.read_text() == whole
    text = page.read_text()
    assert "nested:\n  a: 1\n" in text and "Begin." in text and "- [[shed]]" in text and "[[barn-door]]" in text
    assert sorted(p.name for p in page.parent.glob("*.md")) == ["barn-door.md", "barn-roof.md", "barn.md", "well.md"]
    roof = (page.parent / "barn-roof.md").read_text()
    assert "## no heading" in roof and split_frontmatter(roof)[0]["title"] == "barn: Roof"


def test_only_the_same_text_is_merged(mind):
    text = "The door of the barn is red, and it was painted twice before the winter came."
    for name, title, body in (("a", "Report, night 7", text), ("b", "Report, night 9", text), ("c", "Open questions", "Who paints?"),
                              ("d", "Open questions", "Is the well deep?"), ("e", "The red barn", text), ("f", "The red barns", text)):
        (mind / f"cortex-memory/research/{name}.md").write_text(f"---\ntitle: {title}\ncreated: 2026-01-01\n---\n\n{body}\n")
    assert stage_c.dedupe_merge(mind, 9, None) == 1
    assert sorted(p.stem for p in (mind / "cortex-memory/research").glob("*.md")) == ["a", "b", "c", "d", "e"]


def test_orphans_have_their_turn(mind, monkeypatch):
    """Those nobody knows a place for are listed once, and don't stand in the way of the others."""
    note(mind, "projects/barn.md")
    for i in range(6):
        note(mind, f"research/a-{i}.md")
    note(mind, "research/z.md", front="tags: [barn]\n")
    monkeypatch.setattr(stage_c, "MAX_PENDING", 5)
    assert [stage_c.orphan_resolve(mind, 2, None) for _ in range(5)] == [3, 2, 1, 0, 0]
    listed = re.findall(r"\[\[(.+?)\]\]", (mind / "inner/orphans-pending.md").read_text())
    assert listed == ["a-0", "a-1", "a-2", "a-3", "a-4"] and "[[z]]" in (mind / "cortex-memory/projects/barn.md").read_text()


@pytest.mark.parametrize("ring, on_page", [("friends", True), ("home", True), ("parents", False), ("personal", False)])
def test_not_even_the_name_where_more_may_see_it(mind, ring, on_page):
    page = note(mind, "projects/barn.md", front="of: owner\nring: home\n")
    note(mind, "research/z.md", front=f"tags: [barn]\nof: owner\nring: {ring}\n")
    stage_c.orphan_resolve(mind, 5, None)
    assert ("[[z]]" in page.read_text()) is on_page

    old = note(mind, "research/old.md", front="of: owner\nring: home\n")
    cites = note(mind, "research/cites.md", "As in [[old]].", "of: owner\nring: home\n")
    note(mind, "research/new.md", "It is 3% (3/100).", f"note_type: correction\nsupersedes: old\nof: owner\nring: {ring}\n")
    auto_propagate(mind, correction_cascade.detect_corrections(mind), dry_run=False)
    assert ("[[new|" in cites.read_text(), "corrected_by" in old.read_text()) == (on_page, on_page)


def test_a_cap_for_each_step(mind):
    settings(mind, stage_c={"max_items_per_category": 0, "max_items": {"orphan_resolve": 1, "atomize": "x", "nonsense": 4}})
    cfg = stage_c._load_stage_c_config(mind)
    assert {s: cfg.cap(s) for s in stage_c.STEPS} == {**dict.fromkeys(stage_c.STEPS, 0), "orphan_resolve": 1}
    settings(mind)
    assert stage_c._load_stage_c_config(mind).cap("atomize") == stage_c.DEFAULT_MAX_ITEMS_PER_CATEGORY


@pytest.mark.parametrize("own, archived, asked", [
    ({}, 2, 1), ({"max_archive": 1}, 1, 1), ({"archive_enabled": False}, 0, 1), ({"enabled": False}, 2, 0),
    ({"max_per_day": 0}, 2, 0), ({"enabled": False, "archive_enabled": False}, 0, 0)])
def test_stage_d_has_its_own_switches(mind, own, archived, asked):
    for i in range(2):
        note(mind, f"research/done-{i}.md", front="status: superseded\nof: owner\nring: home\nnested:\n  a: 1\n")
        note(mind, f"research/new-{i}.md", front=f"updated: {TODAY}\n")
    settings(mind, stage_d=own)
    calls = []
    stage_d.run(mind, today=TODAY, synthesizer=lambda *a: calls.append(a) or stage_d.SynthesizerOutput(null=True))
    put_away = list((mind / "cortex-memory/archive").glob("*.md"))
    assert (len(put_away), len(calls)) == (archived, asked)
    assert all("nested:\n  a: 1\n" in p.read_text() and "ring: home" in p.read_text() for p in put_away)
    if not own:
        settings(mind, stage_d={"max_per_day": 1})
        assert stage_d.run(mind, today=TODAY).skipped_reason == "as often as allowed today"
