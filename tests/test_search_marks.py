"""The words of a passage's mark (ring, names, "told", the day, the note's name) aren't searched, and those of the passage are, as if it had none."""

from __future__ import annotations

import asyncio
import json

import pytest

from alice_speaking.retrieval import cue_runner
from alice_speaking.retrieval.note_search import search_notes
from alice_speaking.retrieval.readers import Sight
from core.note_fields import SYSTEM, UNKNOWN, NoteFields, rings
from core.passages import block, read
from indexer.build_index import build
from indexer.marks import without

PAGES = {
    "projects/boat": ["The boat is painted blue and lies in the barn.", "- [[pier]]\n- [[barn]]", "It was launched near the [[pier]] on a windy day.\n\n- two oars\n- one anchor"],
    "projects/barn": ["The barn has a new roof of red tiles.", "The heat pump in the barn went offline twice."],
    "people/robin": ["Robin collects lamps from old boats.", "The lamps stand in the barn."],
    "reference/pier": ["Friends of the pier meet on Sunday.", "A seal was seen there by the keeper."],
}
QUESTIONS = ["blue boat barn", "red tiles roof", "heat pump offline", "lamps", "seal keeper", "two oars one anchor", "windy day launched", "friends pier Sunday", "boat"]


def vault(tmp_path, name, marked):
    root = tmp_path / name / "cortex-memory"
    fields = [NoteFields(("pat",), ring="friends"), NoteFields((SYSTEM,), ring="home"), NoteFields(("sam", UNKNOWN), ring="contributors")]
    for i, (page, parts) in enumerate(PAGES.items()):
        path = root / f"{page}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n\n".join(block(p, fields[(i + j) % 3], day="2026-12-30", note="20261230-101500-keyboard").rstrip("\n") if marked else p for j, p in enumerate(parts))
        path.write_text(f"---\ntitle: {page.split('/')[1].title()}\ncreated: 2026-01-01\n---\n\n{body}\n")
    db = tmp_path / f"{name}.db"
    build(root, db)
    return root, db


def found(root, db, question, sight=None):
    words = cue_runner._tokenize_query(question)
    got = cue_runner._search(db, words, [], limit=5, line_cap=2, min_score=0.0, sight=sight or Sight(()), vault=root)
    return [(c.slug, round(c.score, 9), [line["text"] for line in c.matched_lines]) for c in got]


@pytest.mark.parametrize("question", QUESTIONS)
def test_the_same_notes_scores_and_lines_as_without_marks(tmp_path, question):
    plain = found(*vault(tmp_path, "plain", False), question)
    assert plain and plain == found(*vault(tmp_path, "marked", True), question)


@pytest.mark.parametrize("question", ["told", "contributors", "nobody", "pat", "sam", "somebody unknown", "2026-12-30", "keyboard", "20261230-101500-keyboard"])
def test_the_words_of_the_marks_find_nothing(tmp_path, question):
    assert found(*vault(tmp_path, "marked", True), question) == []


def test_what_is_shown_can_be_read_and_what_isnt_theirs_stays_out(tmp_path):
    root, db = vault(tmp_path, "marked", True)
    [hit] = asyncio.run(search_notes("blue boat", {"db_path": str(db), "observability": False}, mind_dir=root.parent, sight=Sight(("sam",), ring=lambda p: "friends"))).hits[:1]
    assert hit.lines[0] == "The boat is painted blue and lies in the barn." and not any(">" in x or "[!told]" in x for x in hit.lines)
    assert found(root, db, "lamps stand", Sight(("x",), ring=lambda p: "public")) == [], "none of it is public"
    outside = found(root, db, "boat barn", Sight(("x",), ring=lambda p: "friends"))
    assert "red tiles" not in json.dumps(outside) and "blue" in json.dumps(outside)


def test_a_page_about_the_marks_is_still_found(tmp_path):
    path = tmp_path / "v/reference/marks.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\ntitle: How it is written\n---\n\n```\n> [!told] friends · by pat · 2026-12-30 · an-example\n> Words.\n```\n\n> [!told] is what every xylophone begins with.\n")
    build(tmp_path / "v", tmp_path / "v.db")
    for question in ("contributors", "nobody"):
        assert found(tmp_path / "v", tmp_path / "v.db", question) == []
    assert found(tmp_path / "v", tmp_path / "v.db", "example")
    assert found(tmp_path / "v", tmp_path / "v.db", "xylophone"), "a mark that can't be read may be somebody's words"


def test_every_mark_that_filing_writes_is_taken_out():
    for ring in [r.name for r in rings()]:
        for of in (("pat",), ("pat", "sam"), (SYSTEM,), (UNKNOWN,), (), ("pat", UNKNOWN), ("+1 555",)):
            for between in (False, True):
                told = block("One.\n\n> quoted\n```\ncode", NoteFields(of, ring=ring, between_us=between), day="2026-12-30" if between else "", note="a b.md")
                text = f"Before.\n\n{told}\nAfter.\n"
                assert read(text)[1].marked and not read(text)[1].broken
                assert without(text) == "Before.\n\n\nOne.\n\n> quoted\n```\ncode\n\nAfter.\n"
    assert without("No marks.\n> quoted") == "No marks.\n> quoted"
