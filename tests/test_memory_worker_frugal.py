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
from core.note_fields import NoteFields
from indexer import build_index

HER_TAGS = ("decision", "design-decision", "garden", "correction", "observation", "idea", "signal-calls", "two words", "")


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

    from alice_speaking.retrieval.readers import for_owner
    got = asyncio.run(note_search.search_notes(words, {"observability": False}, mind_dir=mind, sight=for_owner("pat")))
    return [hit.path.name for hit in got.hits]


def test_whatever_she_notes_is_filed_and_found_without_a_turn(mind, monkeypatch) -> None:
    for n, tag in enumerate(HER_TAGS):
        note(mind, f"2026-12-30-10000{n}-x", tag, f"The quince hedge number {n} was planted by the marmalade gate")
    beat = run(mind, monkeypatch)
    assert beat["stage_b_routed_concept"] == len(HER_TAGS) and beat["stage_b_unclassified"] == 0
    assert surfaces(mind) == [] and not list((mind / "inner/notes").glob("*.md"))
    assert any("x.md" in name for name in found(mind, "quince marmalade hedge"))
    filed = (mind / "cortex-memory/reference/2026-12-30-100000-x.md").read_text()
    assert "tags: [decision]" in filed


def test_whose_a_note_is_goes_with_it(mind, monkeypatch) -> None:
    mine = NoteFields(of=("sam",), heard="alone", ring="personal", between_us=True)
    note(mind, "2026-12-30-100000-gift", "garden", "The surprise quince tree is for the birthday", more=mine.lines())
    run(mind, monkeypatch)
    filed = (mind / "cortex-memory/reference/2026-12-30-100000-gift.md").read_text()
    for line in mine.lines().splitlines():
        assert line in filed
    assert found(mind, "surprise quince birthday") == []             # the owner didn't tell it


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


@pytest.mark.parametrize("said, asked", [({}, 0), ({"tidying": "light"}, 0), ({"tidying": "full"}, today.MODEL_CALLS)])
def test_the_model_is_asked_only_if_wanted_and_so_often_a_day(mind, said, asked) -> None:
    (mind / "config/alice.config.json").write_text(json.dumps({"memory_worker": said}))
    research(mind)
    calls = []

    def answer(*args):
        calls.append(args)
        return stage_d.SynthesizerOutput(null=True, reason="made up")
    reports = [stage_d.run(mind, synthesizer=answer) for _ in range(today.MODEL_CALLS + 5)]
    assert len(calls) == asked
    assert reports[-1].skipped_reason == ("as often as allowed today" if asked else "combining notes is off")
    if asked:                                                         # and the next day goes on
        stage_d.run(mind, synthesizer=answer, today=datetime.date.today() + datetime.timedelta(days=1))
        assert len(calls) == asked + 1


@pytest.mark.parametrize("tidying, left", [("light", 2), ("full", 1)])
def test_similar_titles_are_merged_only_in_full(mind, tidying, left) -> None:
    (mind / "config/alice.config.json").write_text(json.dumps({"memory_worker": {"tidying": tidying}}))
    (mind / "cortex-memory/people").mkdir()
    for name in ("Dentist of Anna", "Dentist of Hanna"):
        (mind / f"cortex-memory/people/{name.replace(' ', '-')}.md").write_text(f"---\ntitle: {name}\ncreated: 2026-12-01\n---\n\nAt four.\n")
    stage_c.run(mind)
    assert len(list((mind / "cortex-memory/people").glob("*.md"))) == left


def test_the_count_of_a_day(tmp_path) -> None:
    day = datetime.date(2026, 12, 30)
    assert [today.take(tmp_path, "x", 2, today=day) for _ in range(4)] == [True, True, False, False]
    assert today.take(tmp_path, "y", 1, today=day)
    assert today.take(tmp_path, "x", 2, today=day + datetime.timedelta(days=1))
    (tmp_path / today.FILE).write_text("broken")
    assert today.take(tmp_path, "x", 1, today=day)
