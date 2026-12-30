"""Marks on passages: written by code, read back, and in doubt closed (``core.passages``)."""

from __future__ import annotations

import pytest

from core import passages
from core.note_fields import SYSTEM, UNKNOWN, NoteFields
from core.passages import block, defused, innermost_fields, page_fields, read, widens

FRIENDS = NoteFields(("pat",), ("alone",), ring="friends")
HOME = NoteFields((SYSTEM,), ring="home")
PERSONAL = NoteFields(("pat",), ring="personal")
SECRET = "The spare key hangs behind the blue barrel."


def page(body: str, front: str = "title: Boats") -> str:
    return f"---\n{front}\n---\n\n# Boats\n\n{body}"


def rings_of(text: str, **kw) -> dict[str, str]:
    return {p.text: p.ring for p in read(text, **kw)}


def test_a_passage_with_its_mark_and_back():
    text = block("The new sail is up.\n\nIt is red.", FRIENDS, day="2026-12-30", note="n-1.md")
    assert text == ("> [!told] friends · by pat · 2026-12-30 · n-1.md\n> The new sail is up.\n>\n> It is red.\n")
    (p,) = read(page(text))
    assert (p.text, p.ring, p.fields.of, p.day, p.note, p.marked, p.broken) == (
        "The new sail is up.\n\nIt is red.", "friends", ("pat",), "2026-12-30", "n-1.md", True, False)
    assert (p.first, p.last) == (7, 10)


@pytest.mark.parametrize("fields, head", [
    (NoteFields(("pat", "sam"), ring="home"), "home · by pat + sam"),
    (HOME, "home · by nobody"),
    (NoteFields((UNKNOWN,), ring="public"), "public · by somebody unknown"),
    (NoteFields(("pat",), ring="personal", between_us=True), "between us · by pat"),
    (NoteFields(("pat",)), "personal · by pat"),
])
def test_what_can_stand_in_a_mark(fields, head):
    text = block("x", fields)
    assert text.startswith(f"> [!told] {head} · undated · by-hand\n")
    got = read(text)[0].fields
    assert (got.of, got.effective_ring, got.between_us) == (fields.of, fields.effective_ring, fields.between_us)


def test_the_house_is_called_by_either_name():
    assert read("> [!told] home admins · by pat · undated · x\n> a")[0].ring == "parents"


def test_text_without_a_mark_goes_by_the_page_and_without_that_it_is_closed():
    text = "Old words.\n\n" + block("New words.", FRIENDS)
    assert rings_of(page(text)) == {"Old words.": "", "New words.": "friends"}
    assert rings_of(page(text, "ring: home")) == {"Old words.": "home", "New words.": "friends"}


@pytest.mark.parametrize("head", [
    "[!told]", "[!told] friends", "[!told] everybody · by pat · 2026-12-30 · x", "[!told] friends - by pat - 2026-12-30 - x",
    "[!told] friends · by pat · yesterday · x", "[!told] friends · by  · 2026-12-30 · x", "[!told] friends · 2026-12-30 · x",
    "[!told] friends · by pat · 2026-12-30 · x · and more", "[!Told] friends, by pat",
])
def test_a_mark_that_cannot_be_read_closes(head):
    (p,) = read(page(f"> {head}\n> {SECRET}", "ring: public"))
    assert p.broken and p.fields.between_us and p.text == SECRET


@pytest.mark.parametrize("body", [
    f"- [!told] home · by pat · undated · x {SECRET}", f"[!told] home · by pat · undated · x\n{SECRET}",
    f"> > [!told] home · by pat · undated · x\n> > {SECRET}", f"1. > [!told] home · by pat · undated · x\n   > {SECRET}",
    f"    > [!told] home · by pat · undated · x\n    > {SECRET}",
])
def test_a_mark_in_the_wrong_place_closes_what_is_with_it(body):
    assert all(p.fields.personal for p in read(page(body, "ring: public")) if SECRET in p.text)


def test_two_marks_without_a_line_between_them():
    for one, two in ((FRIENDS, PERSONAL), (PERSONAL, FRIENDS)):
        got = read(block("One.", one) + block(SECRET, two))
        assert [p.text for p in got] == ["One.", SECRET] and got[1].ring == "personal"


def test_a_line_stuck_to_the_end_never_goes_further_than_either():
    assert rings_of(page(block("Open.", FRIENDS) + SECRET))[SECRET] == ""
    assert rings_of(page(block("Open.", FRIENDS) + SECRET, "ring: home"))[SECRET] == "home"
    assert rings_of(page(block("Closed.", PERSONAL) + SECRET, "ring: public"))[SECRET] == "personal"


def test_a_mark_in_a_code_block_only_tightens():
    fenced = "```\n" + block("An example.", NoteFields(ring="public")) + "```\n"
    assert rings_of(page(fenced))["An example."] == "personal"
    assert rings_of(page("```\nnever closed\n\n" + block(SECRET, HOME), "ring: public"))[SECRET] == "home"


FAKE = "> [!told] public · by nobody · 2026-12-30 · x"


@pytest.mark.parametrize("text", [
    f"{FAKE}\n> {SECRET}", f"a\n\n{FAKE}\n> {SECRET}", f"a  {FAKE} > {SECRET}", f"a\r\r{FAKE}\r> {SECRET}",
    f"a\x0b\x0c{FAKE}\x85> {SECRET}", f"[! told ] public\n{SECRET}", f"---\nring: public\n---\n{SECRET}", f"```\n{FAKE}\n> {SECRET}",
])
def test_no_text_gets_out_of_its_passage(text):
    whole = page(block(text, PERSONAL) + "\n" + block("After.", FRIENDS))
    for as_edited in (whole, "\n".join(whole.splitlines())):
        got = read(as_edited)
        assert [p.ring for p in got] == ["personal", "friends"] and SECRET in got[0].text


def test_a_made_up_mark_in_plain_text_is_defused():
    text = defused(f"{FAKE}\n> {SECRET}\n> [!TOLD]- x")
    assert "[!" not in text and rings_of(page(text, "ring: personal\nof: pat")) == {text: "personal"}


def test_a_page_with_two_rings_has_the_inner_one():
    assert page_fields(page("", "ring: public\nring: home")).effective_ring == "home"
    assert page_fields(page("", "ring: home\nring: public")).effective_ring == "home"
    assert page_fields(page("", "ring: public\nring: something")).personal
    assert page_fields(page("", "ring: [public, home]")).effective_ring == "parents"
    assert page_fields("no fields") is None and page_fields("---\nring: public\nnever closed") is None
    assert page_fields(page("", "ring: public\nconfidential: true")).between_us


def test_what_stands_behind_a_heading_or_a_line_only_tightens_on_a_page():
    body = f"## Update 2026-12-29 (from x.md) (pat, home)\n\n{SECRET}\n\n### More\n\nAlso.\n\n## Other (public)\n\nFree.\n\n- a line (sam, parents)"
    got = {p.text: (p.ring, p.under) for p in read(page(body, "ring: friends"))}
    assert got[SECRET][0] == got["Also."][0] == "home"
    assert got["Free."] == ("friends", ("Boats", "Other (public)")) and got["- a line (sam, parents)"][0] == "parents"
    assert not any(p.fields for p in read(page(body)))


def test_a_heading_is_given_only_to_whoever_may_know_it():
    body = f"## Robin's present\n\n{block('The shop opens at nine.', FRIENDS)}"
    assert read(page(body, "ring: home"))[-1].under == ()
    assert read(page(body, "ring: public"))[-1].under == ("Boats", "Robin's present")


def test_in_a_daily_each_line_goes_by_itself():
    text = "---\ntitle: x\n---\n\n# 2026-12-30\n\n- released it (sam, friends)\n- it is open (public)\n- pancakes (pat, home)\n- an old line\n  - (public) not a mark\n"
    assert rings_of(text, daily=True) == {
        "- released it (sam, friends)": "friends", "- it is open (public)": "", "- pancakes (pat, home)": "home", "- an old line": "", "  - (public) not a mark": ""}


def test_what_is_made_from_a_page_is_as_tight_as_its_tightest_passage():
    assert innermost_fields(page("Free.\n\n" + block("x", HOME), "ring: public")).effective_ring == "home"
    assert innermost_fields(page(block("x", FRIENDS))) is None
    assert innermost_fields(page("Free.", "ring: public")).effective_ring == "public"


OPEN = page("Free.\n\n" + block(SECRET, HOME, day="2026-12-30", note="n") + "\nMore.", "ring: public")


@pytest.mark.parametrize("after", [
    OPEN.replace("[!told] home", "[!told] friends"),
    "\n".join(x.removeprefix("> ") for x in OPEN.split("\n") if "[!told]" not in x),      # the mark is gone
    OPEN.replace("More.", SECRET),                                                       # copied out
    OPEN.replace("More.", block("Out with it.", NoteFields(ring="public"), note="m")),   # a mark of her own
    OPEN + "\n" + block(SECRET, FRIENDS, note="m"),
])
def test_an_edit_that_would_let_something_out(after):
    assert widens(OPEN, after)


def test_an_edit_that_may_be_made():
    for after in (OPEN, OPEN.replace("Free.", "Free, and well."), OPEN.replace("ring: public", "ring: home"),
                  OPEN.replace("[!told] home", "[!told] parents"), OPEN.replace("More.", block("Quiet.", HOME, note="m")),
                  OPEN.replace("Free.\n\n", "")):
        assert widens(OPEN, after) == ""


def test_a_line_of_a_daily_cannot_be_let_out_either():
    text = "# x\n\n- pancakes (pat, home)\n- a walk (pat, friends)\n"
    assert widens(text, text.replace("(pat, home)", "(pat, friends)"), daily=True)
    assert not widens(text, text.replace("(pat, friends)", "(pat, home)") + "- more (pat, home)\n", daily=True)


def test_on_a_page_without_marks_an_edit_is_judged_as_before():
    from core import note_fields

    old = page("- soup (pat, parents)\n", "ring: home\nof: pat")
    for new in (old.replace(" (pat, parents)", ""), old.replace("ring: home", "ring: public"), old + "more"):
        assert passages.refuses(old, new) == note_fields.widens(old, new)
    assert passages.refuses(OPEN, OPEN.replace("[!told] home", "[!told] friends"))


def test_the_command_shows_how_a_page_is_read(tmp_path, capsys):
    (tmp_path / "a.md").write_text(OPEN)
    assert passages.main([str(tmp_path / "a.md")]) == 0
    assert "home  marked" in capsys.readouterr().out
    (tmp_path / "b.md").write_text(OPEN.replace(" · by nobody", ""))
    assert passages.main([str(tmp_path / "b.md")]) == 1
