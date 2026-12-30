"""What is told in a note stands in its event: :mod:`alice_thinking.note_event`, for both drains, and the count of the
events that lost it. All data is made up."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import pathlib
import subprocess
import sys
import types

import pytest

from alice_speaking.tools import inner
from alice_thinking import note_event
from alice_thinking._prompt_assembly import build_active_prompt
from alice_thinking.memory_worker import stage_b
from alice_thinking.phase import PromptFragmentLoader
from core.note_fields import NoteFields

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOLD = "2026-01-31T12:40:00-05:00"


@pytest.fixture
def mind(tmp_path):
    for sub in ("inner/notes", "memory", "cortex-memory/dailies", "config"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "personae.yml").write_text("agent:\n  name: Alice\nuser:\n  name: Olive\n")
    (tmp_path / "config/principals.yaml").write_text("principals:\n  owner:\n    display_name: Olive\n")
    return tmp_path


def note(mind, text, tag="meal", front="", name="2026-01-31-174000-x.md", created=TOLD):
    path = mind / "inner/notes" / name
    path.write_text(f'---\ntitle: "x"\ntag: {tag}\ncreated: {created}\nprincipal: "Pat"\nof: pat\nheard: alone\nring: home\n'
                    f"{front}note_type: fleeting\n---\n\n{text}\n")
    return path


def rows(mind):
    path = mind / "memory/events.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def lines(mind, day="2026-01-31"):
    path = mind / f"cortex-memory/dailies/{day}.md"
    return [x for x in path.read_text().splitlines() if x.startswith("- ")] if path.exists() else []


def worker(mind, path, tag):
    assert stage_b.run(mind).routed_event == 1


def thinking(mind, path, tag, *more):
    """As the prompt says it: a command of its own."""
    return subprocess.run([sys.executable, "-m", "alice_thinking.note_event", str(path), "--type", tag, "--mind", str(mind), *more],
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True)


@pytest.mark.parametrize("drain, source", [(worker, "memory-worker"), (thinking, "thinking")])
def test_what_append_note_wrote_is_in_the_event(mind, drain, source):
    cfg = types.SimpleNamespace(mind_dir=mind)
    [tool] = [t for t in inner.build(cfg, note_principal=lambda: "Pat", note_fields=lambda: NoteFields(("pat",), ("voice",)))
              if t.name == "append_note"]
    said = "Oatmeal and a banana, 350 kcal, 12 g protein.\nShe liked it."
    asyncio.run(tool.handler({"content": said, "tag": "meal", "ring": "home"}))
    [path] = (mind / "inner/notes").glob("*.md")
    drain(mind, path, "meal")
    [row] = rows(mind)
    assert row["data"] == {"text": said, "kcal": 350, "protein_g": 12}
    assert (row["subject"], row["heard"], row["ring"], row["source"], row["from_note"]) == ("pat", "voice", "home", source, path.name)
    [line] = lines(mind, row["ts"][:10])
    assert line.endswith("— meal: Oatmeal and a banana, 350 kcal, 12 g protein. (pat, home)") and row["ts"][11:16] in line


@pytest.mark.parametrize("tag, text, fields", [
    ("meal", "Breakfast: yogurt (1,200 kcal)", {"meal": "breakfast", "kcal": 1200}),
    ("meal", 'meal=lunch items="rice, beans" kcal=600 protein_g=24.5', {"meal": "lunch", "items": "rice, beans", "kcal": 600, "protein_g": 24.5}),
    ("meal", "Soup for dinner, 200 kcal, and bread, 150 kcal", {"meal": "dinner"}),       # two numbers: not added up
    ("meal", "Rice, 350-400 kcal", {}),
    ("workout", "workout: upper, 52 min, bench 100x8", {"split": "upper", "duration_min": 52}),
    ("workout", "Sore upper back, 10 min warmup", {}),
    ("workout", "split: lower\ncompleted: true\nnotes: knees fine, sleep bad", {"split": "lower", "completed": True, "notes": "knees fine, sleep bad"}),
    ("weight", "180.4 lbs this morning, down 2 lbs", {"lbs": 180.4}),
    ("weight", "weight: 81.5 kg", {"kg": 81.5}),
    ("weight", "180 today", {}),                                                       # of what?
    ("reminder", "Take out the bins", {}),
    ("error", "component: heat-pump\nmessage: no answer for an hour", {"component": "heat-pump", "message": "no answer for an hour"}),
])
def test_known_fields_the_text_gives(mind, tag, text, fields):
    worker(mind, note(mind, text, tag), tag)
    [row] = rows(mind)
    assert row["data"] == {"text": text, **fields} and row["type"] == tag


def test_fields_of_the_header(mind):
    worker(mind, note(mind, "Had 100 kcal", front='kcal: 470\nprotein_g: 44.5\nplace: porch\ntarget: soup\nkind: x\n'), "meal")
    assert rows(mind)[0]["data"] == {"text": "Had 100 kcal", "kcal": 470, "protein_g": 44.5, "place": "porch"}


def test_what_a_reminder_is_for(mind):
    worker(mind, note(mind, "Dentist at 2:30 pm", "reminder", "when: 2026-02-01T14:30:00-05:00\n"), "reminder")
    assert rows(mind)[0]["ts"] == TOLD and rows(mind)[0]["data"]["for_ts"] == "2026-02-01T14:30:00-05:00"


@pytest.mark.parametrize("text, front, created, ts", [
    ("Had soup", "", TOLD, TOLD),
    ("08:15 oatmeal", "", TOLD, "2026-01-31T08:15:00-05:00"),                            # begins like an activity
    ("Oatmeal at 8:15", "", TOLD, "2026-01-31T08:15:00-05:00"),
    ("Soup at 7:30", "", "2026-01-31T21:00:00-05:00", "2026-01-31T21:00:00-05:00"),     # morning or evening?
    ("Soup at 7:30 pm", "", "2026-02-01T00:20:00-05:00", "2026-01-31T19:30:00-05:00"),  # told after midnight
    ("Soup yesterday at 7:30 pm", "", TOLD, "2026-01-30T19:30:00-05:00"),
    ("Yesterday I had soup", "", TOLD, "2026-01-30T12:40:00-05:00"),
    ("Oatmeal at 7:00 am, a bagel at 9:00 am", "", TOLD, TOLD),
    ("Ran 5 km in 22:15", "", TOLD, TOLD),
    ("Soup", "when: 2026-01-29T18:00:00-05:00\n", TOLD, "2026-01-29T18:00:00-05:00"),
    ("Soup", "time: 08:05\n", TOLD, "2026-01-31T08:05:00-05:00"),
])
def test_the_time_it_happened(mind, text, front, created, ts):
    worker(mind, note(mind, text, front=front, created=created), "meal")
    assert rows(mind)[0]["ts"] == ts
    [line] = lines(mind, ts[:10])
    assert line.startswith(f"- **{ts[11:16]} ")


def test_without_created_the_name_tells_when_it_was_told(mind):
    path = note(mind, "Soup")
    path.write_text(path.read_text().replace(f"created: {TOLD}\n", ""))
    worker(mind, path, "meal")
    assert datetime.datetime.fromisoformat(rows(mind)[0]["ts"]) == datetime.datetime.fromisoformat(TOLD)


def test_thinking_adds_what_it_read(mind):
    path = note(mind, "Soup and bread around noon, some 400 kcal")
    ran = thinking(mind, path, "meal", "--when", "12:05", "--data", '{"meal": "lunch", "items": "soup, bread", "note_type": "fleeting", "text": "x"}')
    assert ran.returncode == 0 and ran.stdout.startswith("written: meal") and "oup" not in ran.stdout + ran.stderr
    [row] = rows(mind)
    assert row["ts"] == "2026-01-31T12:05:00-05:00"
    assert row["data"] == {"text": "Soup and bread around noon, some 400 kcal", "kcal": 400, "meal": "lunch", "items": "soup, bread"}


def test_several_in_one_note(mind):
    path = note(mind, "Had soup. Weighed 180.4 lbs.")
    for _again in range(2):
        assert thinking(mind, path, "meal", "--part", "1", "--text", "Had soup.").returncode == 0
        assert thinking(mind, path, "weight", "--part", "2", "--text", "Weighed 180.4 lbs.").returncode == 0
    assert [(r["type"], r["data"]) for r in rows(mind)] == [("meal", {"text": "Had soup."}), ("weight", {"text": "Weighed 180.4 lbs.", "lbs": 180.4})]
    assert len(lines(mind)) == 2


@pytest.mark.parametrize("more", [("--when", "noon"), ("--when", "2026-02-03T08:00:00-05:00"), ("--data", "[1]"), ("--text", "Had cake"), ("--part", "0")])
def test_what_it_refuses_changes_nothing(mind, more):
    ran = thinking(mind, note(mind, "Had soup"), "meal", *more)
    assert ran.returncode and "soup" not in ran.stdout + ran.stderr
    assert not rows(mind) and not lines(mind)


# -- both or neither, and once --------------------------------------------------------------------


def test_never_twice(mind, monkeypatch):
    path = note(mind, "Had soup")
    monkeypatch.setattr(stage_b, "_consume", lambda *a: (_ for _ in ()).throw(OSError("full")))
    assert stage_b.run(mind).errors == stage_b.run(mind).errors == 1              # it stays in the inbox
    ran = thinking(mind, path, "meal", "--when", "08:00")                         # and the other drain finds it
    assert ran.stdout.startswith("there already")
    assert len(rows(mind)) == len(lines(mind)) == 1


def test_two_alike_are_two(mind):
    note(mind, "Had soup", name="a.md")
    note(mind, "Had soup", name="a-2.md")
    stage_b.run(mind)
    assert len(rows(mind)) == len(lines(mind)) == 2


@pytest.mark.parametrize("there", [True, False])
def test_no_event_then_no_line(mind, monkeypatch, there):
    daily = mind / "cortex-memory/dailies/2026-01-31.md"
    if there:
        daily.write_text("# 2026-01-31\n\n- **07:00 EST** — up\n")
    before = daily.read_text() if there else None
    path = note(mind, "Had soup")
    with monkeypatch.context() as m:
        m.setattr(note_event, "_append", lambda *a: (_ for _ in ()).throw(OSError("full")))
        assert stage_b.run(mind).errors == 1
    assert path.exists() and not rows(mind) and (daily.read_text() if daily.exists() else None) == before
    assert not list(daily.parent.glob(".*.tmp"))
    worker(mind, path, "meal")
    assert len(rows(mind)) == 1 and len(lines(mind)) == 1 + there


def test_interrupted_between_the_two(mind, monkeypatch):
    """The next run adds the line that is missing, and no second event."""
    path = note(mind, "Had soup")
    with monkeypatch.context() as m:
        m.setattr(note_event.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("gone")))
        assert stage_b.run(mind).errors == 1
    assert len(rows(mind)) == 1 and not lines(mind) and path.exists()
    worker(mind, path, "meal")
    assert len(rows(mind)) == len(lines(mind)) == 1 and not path.exists()


def test_a_line_left_half_written_doesnt_swallow_the_next(mind):
    (mind / "memory/events.jsonl").write_text('{"type": "meal", "from_note": "2026-01-31-174000-x.md", "da')
    worker(mind, note(mind, "Had soup"), "meal")
    half, whole = (mind / "memory/events.jsonl").read_text().splitlines()
    assert json.loads(whole)["data"]["text"] == "Had soup"


# -- the prompt, and the count --------------------------------------------------------------------


def test_every_prompt_of_thinking_names_the_command():
    scaffold = (ROOT / "templates/mind-scaffold/prompts/thinking-bootstrap.md").read_text()
    for text in (PromptFragmentLoader().load_prelude(), build_active_prompt(), scaffold):
        assert "python3 -m alice_thinking.note_event ~/alice-mind/inner/notes/" in text and "using the existing schema" not in text


def test_the_count(mind):
    def event(ts, kind="meal", **data):
        return json.dumps({"ts": ts, "type": kind, "subject": "pat", "data": data, "source": "s"}) + "\n"

    empty = {"note_type": "fleeting"}
    (mind / "memory/events.jsonl").write_text(
        event("2026-01-05T08:00:10-05:00", **empty) + event("2026-01-05T12:00:00-05:00", **empty) + event("2026-01-05T12:00:20-05:00", **empty)
        + event("2026-01-06T08:00:00-05:00", **empty) + event("2026-01-05T09:00:00-05:00", kcal=3)
        + event("2026-02-01T08:00:00-05:00", "weight", principal="Pat", **empty) + event("2026-02-01T08:00:00-05:00", "vault_health", **empty)
        + json.dumps({"ts": "2026-02-02T08:00:00-05:00", "type": "workout", "subject": "pat", "note_type": "fleeting"}) + "\nbroken\n")
    dailies = mind / "cortex-memory/dailies"
    (dailies / "2026-01-05.md").write_text("- **08:00 EST** — meal: plum cake (pat, home)\n- **12:00 EST** — meal: plum soup\n")
    (dailies / "2026-02-01.md").write_text("- **08:04 EST** — plum weighed in\n")
    (dailies / "2026-02-02.md").write_text("- **08:00 EST** — workout: (pat, home)\n- 21:00 — plum\n")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in mind.rglob("*") if p.is_file()}

    def count(*more):
        return subprocess.run([sys.executable, str(ROOT / "scripts/count_empty_events.py"), "--mind", str(mind), *more],
                              capture_output=True, text=True, check=True).stdout

    found = json.loads(count("--json"))
    assert list(found["2026-01"].values()) == [5, 4, 0, 1, 2, 1]
    assert list(found["2026-02"].values()) == [2, 1, 1, 0, 2, 0]
    assert list(found["all"].values()) == [7, 5, 1, 1, 4, 1]
    text = count()
    assert "2026-01: 5 events, 4 with only note_type" in text and "plum" not in text and "pat" not in text.lower().replace("perhaps", "")
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in mind.rglob("*") if p.is_file()}
