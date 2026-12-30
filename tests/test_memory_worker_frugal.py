"""Memory costs no model and no turn of hers, and loses nothing, also after weeks switched off."""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import time

import pytest

from alice_speaking.retrieval import note_search
from alice_thinking.memory_worker import stage_b, stage_c, stage_d, today, wake
from indexer import build_index

REPO = pathlib.Path(__file__).resolve().parents[1]
HER_TAGS = ("decision", "design-decision", "garden", "correction", "observation", "idea", "signal-calls", "two words")


@pytest.fixture
def mind(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    for sub in ("inner/notes", "inner/state", "inner/surface", "cortex-memory/dailies", "memory", "config"):
        (tmp_path / "mind" / sub).mkdir(parents=True)
    monkeypatch.setattr(wake, "MEMORY_WORKER_LIVENESS_PATH", tmp_path / "alive")

    def no_model(*_args):
        raise AssertionError("asked a model")
    monkeypatch.setattr(stage_d, "_default_synthesizer", no_model)
    return tmp_path / "mind"


def note(mind: pathlib.Path, name: str, tag: str, text: str, created: str | None = None, more: str = "") -> pathlib.Path:
    """As append_note writes it."""
    path = mind / "inner/notes" / f"{name}.md"
    created = created or datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    path.write_text(f'---\ntitle: "{text[:40]}"\n' + (f"tag: {tag}\n" if tag else "")
                    + f"created: {created}\n{more}note_type: fleeting\n---\n\n{text}\n")
    return path


def run(mind: pathlib.Path, monkeypatch) -> dict:
    log = mind.parent / "mw.log"
    monkeypatch.setattr(sys, "argv", ["w", "--mind", str(mind), "--log", str(log), "--state-dir", str(mind.parent),
                                      "--journal", str(mind / "inner/state/j.jsonl")])
    before = log.read_text().count("\n") if log.exists() else 0
    assert wake.main() == 0
    lines = log.read_text().splitlines() if log.exists() else []
    return json.loads(lines[-1]) if len(lines) > before else {}


def surfaces(mind: pathlib.Path) -> list[str]:
    return [p.name for p in (mind / "inner/surface").glob("*.md")]


def found(mind: pathlib.Path, words: str) -> list[str]:
    db = mind / "inner/state/cortex-index.db"
    build_index.build(mind / "cortex-memory", db)
    import asyncio

    got = asyncio.run(note_search.search_notes(words, {"observability": False}, mind_dir=mind))
    return [hit.path.name for hit in got.hits]


def test_whatever_she_notes_is_filed_and_found_without_a_turn(mind, monkeypatch) -> None:
    for n, tag in enumerate(HER_TAGS):
        note(mind, f"2026-12-30-10000{n}-x", tag, f"The quince hedge number {n} was planted by the marmalade gate")
    beat = run(mind, monkeypatch)
    assert beat["stage_b_routed_concept"] == len(HER_TAGS) and beat["stage_b_unclassified"] == 0
    assert surfaces(mind) == [] and not list((mind / "inner/notes").glob("*.md"))
    assert any("x.md" in name for name in found(mind, "quince marmalade hedge"))
    filed = next((mind / "cortex-memory").rglob("2026-12-30-100000-x.md")).read_text()
    assert "tags: [decision]" in filed


def test_nothing_new_costs_nothing(mind, monkeypatch) -> None:
    note(mind, "2026-12-30-100000-a", "project", "One fact about the barn")
    note(mind, "2026-12-30-100001-b", "feedback", "Another about the kiln, quite different")
    for _ in range(48):                                               # a whole day, tidying each time
        beat = run(mind, monkeypatch)
        assert beat["stage_b_error"] is beat["stage_c_error"] is beat["stage_d_error"] is None
    assert surfaces(mind) == []


def test_what_a_program_wrote_still_asks_her(mind, monkeypatch) -> None:
    note(mind, "2026-12-30-100000-pending-verify-x", "pending-verify", "Did that job really work?")
    (mind / "inner/notes/2026-12-30-gh.md").write_text("# note — now\ntag: github\n\nAn issue was opened.\n")
    run(mind, monkeypatch)
    assert len(surfaces(mind)) == 2


def test_weeks_switched_off_lose_nothing(mind, monkeypatch) -> None:
    (mind / "config/alice.config.json").write_text('{"memory_worker": {"enabled": false}}')
    day = datetime.date.today() - datetime.timedelta(days=20)
    for n in range(300):
        note(mind, f"{day}-{100000 + n}-n", ("project", "garden", "activity", "meal")[n % 4], f"lost word zq{n}zq",
             created=f"{day}T08:30:00-05:00")
    assert run(mind, monkeypatch) == {}
    assert len(list((mind / "inner/notes").glob("*.md"))) == 300
    (mind / "config/alice.config.json").write_text('{"memory_worker": {"enabled": true}}')
    assert run(mind, monkeypatch)["stage_b_errors"] == 0
    everything = "\n".join(p.read_text() for p in (mind / "cortex-memory").rglob("*.md")) + (mind / "memory/events.jsonl").read_text()
    assert [n for n in range(300) if f"zq{n}zq" not in everything] == []
    assert f"created: {day}" in (mind / f"cortex-memory/projects/{day}-100000-n.md").read_text()
    daily = (mind / f"cortex-memory/dailies/{day}.md").read_text()
    assert "zq2zq" in daily and surfaces(mind) == []


def test_a_date_that_cannot_be_is_today() -> None:
    now = datetime.date.today()
    for created in (None, "soon", "2999-01-01T00:00:00Z", 7):
        assert stage_b._noted_on({"created": created}) == now


@pytest.mark.parametrize("thinking, left", [(False, 1), (True, 2)])
def test_old_job_records_are_put_away_when_thinking_does_not(mind, thinking, left) -> None:
    (mind / "config/model.yml").write_text(f"thinking:\n  enabled: {str(thinking).lower()}\n")
    for name, age in (("worker-bg-1.json", 3 * 86400), ("worker-bg-2.json", 60)):
        path = mind / "inner/notes" / name
        path.write_text("{}")
        os.utime(path, (time.time() - age,) * 2)
    stage_b.run(mind)
    assert len(list((mind / "inner/notes").glob("*.json"))) == left
    assert len(list((mind / "inner/notes/.consumed").rglob("*.json"))) == 2 - left


def research(mind: pathlib.Path, n: int = 24) -> None:
    now = datetime.date.today().isoformat()
    (mind / "cortex-memory/research").mkdir(exist_ok=True)
    for i in range(n):
        word = chr(97 + i) * 14
        (mind / f"cortex-memory/research/{word}.md").write_text(
            f"---\ntitle: {word}\ntags: [{word}]\ncreated: {now}\nupdated: {now}\nlast_accessed: {now}\n---\n\nText of {word}.\n")


def test_a_new_install_asks_no_model(mind) -> None:
    (mind / "config/alice.config.json").write_text((REPO / "templates/mind-scaffold/config/alice.config.json").read_text())
    now = datetime.date.today().isoformat()
    (mind / "cortex-memory/research").mkdir(exist_ok=True)
    for word in ("barn", "kiln", "quince"):
        (mind / f"cortex-memory/research/{word}.md").write_text(
            f"---\ntitle: {word}\ntags: [{word}]\ncreated: {now}\nupdated: {now}\nlast_accessed: {now}\n---\n\nText.\n")
    assert stage_d.run(mind).skipped_reason == "combining is switched off"     # else the fixture's model complains


def test_the_count_of_a_day(tmp_path) -> None:
    day = datetime.date(2026, 12, 30)
    assert [today.take(tmp_path, "x", 2, today=day) for _ in range(4)] == [True, True, False, False]
    assert today.take(tmp_path, "y", 1, today=day)
    assert today.take(tmp_path, "x", 2, today=day + datetime.timedelta(days=1))
    (tmp_path / today.FILE).write_text("broken")
    assert today.take(tmp_path, "x", 1, today=day)


def test_like_titles_alone_make_no_duplicate(mind) -> None:
    for name, text in (("night 7", "All was quiet by the barn."), ("night 9", "All was quiet by the barn."),
                       ("Dentist of Anna", "At four on Monday."), ("Dentist of Hanna", "Moved to the new house in May."),
                       ("The old kiln", "It cracks above a thousand degrees."), ("The old kilns", "It cracks above a thousand degrees.")):
        (mind / f"cortex-memory/{name.replace(' ', '-')}.md").write_text(f"---\ntitle: {name}\ncreated: 2026-12-01\n---\n\n{text}\n")
    assert stage_c.dedupe_merge(mind, 20, mind / "inner/state/j.jsonl") == 1
    assert len(list((mind / "cortex-memory").glob("*.md"))) == 5


def test_tidying_is_done_once_a_day(mind, monkeypatch) -> None:
    done = []
    monkeypatch.setattr(stage_c, "run", lambda *a, **k: done.append(1) or stage_c.StageCReport())
    for _ in range(5):
        run(mind, monkeypatch)
    assert done == [1]
