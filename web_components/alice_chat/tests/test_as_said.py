"""as-said.js: her words come with the sound that says them, stop with it, and never get lost.
Pure Node, a made-up clock and sound."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

PRELUDE = f"""
const A = await import({json.dumps((SRC / 'as-said.js').as_uri())});
const out = (x) => console.log(JSON.stringify(x));
let clock = 0, frames = [], calm = false;
const drawn = {{}}, lines = [], sound = {{currentTime: 0}};
let held = false;
const S = new A.AsSaid({{now: () => clock, frame: f => frames.push(f), calm: () => calm, held: () => held, line: x => lines.push(x),
  draw: t => {{ drawn[t.key] = t.whole ? "ALL" : A.visible(t.text, t.upto); }}}});
// ``ms`` go by; the sound runs along, or doesn't.
const go = (ms, runs = true) => {{ for (let i = 0; i < ms; i += 20) {{ clock += 20; if (runs) sound.currentTime += .02;
  const f = frames; frames = []; f.forEach(x => x()); }} }};
const play = (p, at) => {{ sound.currentTime = 0; S.begin(p, sound, at); }};
const T = "One two three. Four five six. ";
"""


def node(body: str):
    r = subprocess.run(["node", "--input-type=module", "-e", PRELUDE + body], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return [json.loads(x) for x in r.stdout.splitlines()]


def test_each_word_with_its_sound_and_the_rest_at_the_end():
    a, b, c, d, lines = node("""
const t = S.open("m", T + "\\n\\n[page](/x)"), p = S.add(t, 15), q = S.add(t, 30);
S.write(t, t.text, true);
play(p, [100, 500, 900]); go(200); out(drawn.m); go(400); out(drawn.m); go(600); S.end(p); out(drawn.m);
play(q, [0, 300, 600]); go(800); S.end(q); out(drawn.m); out(lines);
""")
    assert (a, b, c) == ("One", "One two", "One two three.")
    assert d == "ALL"                                           # the link isn't said: it comes when all is said
    assert lines == ["One two three.", "Four five six."]


def test_he_speaks_over_her_and_she_goes_on_after_all():
    a, b, c, d = node("""
const t = S.open("m", T), p = S.add(t, 15), q = S.add(t, 30); S.write(t, T, true);
play(p, [100, 500, 900]); go(600); S.hush(); out(drawn.m); go(9000); out(drawn.m);
play(p, [100, 500, 900]); go(200); out(drawn.m); go(1000); S.end(p); play(q, [0, 0, 0]); S.end(q); out(drawn.m);
""")
    assert a == b == c == "One two" and d == "ALL"              # said again from the beginning: nothing vanishes


def test_a_sound_that_never_comes_or_gets_stuck():
    a, b, c, d = node("""
const t = S.open("m", T), p = S.add(t, 15), q = S.add(t, 30); S.write(t, T, true);
S.wait(p); go(3500, false); out(drawn.m ?? ""); go(1200, false); out(drawn.m);
play(p, [0, 500, 900]); go(100); go(1000, false); const before = drawn.m; go(1500, false); out([before, drawn.m]);
go(2000, false); out(drawn.m);
""")
    assert a == "" and b.startswith("One")
    assert c[1].startswith("One two three.") and d == "ALL"


def test_held_on_purpose_isnt_stuck():
    a, = node("""
const t = S.open("m", T), p = S.add(t, 15); play(p, [0, 500, 900]); go(100); held = true; go(9000, false); out(drawn.m);
""")
    assert a == "One"


def test_reduced_motion_sentence_by_sentence():
    a, = node("""calm = true; const t = S.open("m", T), p = S.add(t, 15); play(p, [100, 500, 900]); out(drawn.m);""")
    assert a == "One two three."


def test_a_console_that_says_nothing_about_words():
    a, = node("""const t = S.open("m", T), p = S.add(t, 15); play(p, A.parseWords(null)); out(drawn.m);""")
    assert a == "One two three."


def test_the_stored_text_has_other_spaces():
    a, b = node("""
const d = "One two.\\n\\nThree four.", t = S.open("m", d), p = S.add(t, 10), q = S.add(t, d.length);
play(p, [0, 100]); S.end(p); play(q, [0, 500]); go(100);
S.write(t, "One two. Three four.", true); S._show(t, t.upto); out(A.visible(t.text, t.upto)); go(500); S.end(q); out(drawn.m);
""")
    assert a == "One two. Three" and b == "ALL"


@pytest.mark.parametrize("text, n, seen", [
    ("a **bold word** b", 8, "a **bold**"),
    ("see [the page](https://x.org/a_b) now", 8, "see [the page](https://x.org/a_b)"),
    ("run `make it` now", 9, "run `make`"),
    ("- one\\n- two", 5, "- one"),
    ("say *so* and _then_ go", 19, "say *so* and _then_"),
    ("2 * 3 is 6", 5, "2 * 3"),
    ("snake_case_name here", 15, "snake_case_name"),
    ("x\\n| a | b |\\n|---|---|\\n| 1 | 2 |\\nafter", 5, "x\\n| a | b |\\n|---|---|\\n| 1 | 2 |"),
])
def test_what_has_only_begun_can_be_drawn(text, n, seen):
    text, seen = text.replace("\\n", "\n"), seen.replace("\\n", "\n")
    assert node(f"out(A.visible({json.dumps(text)}, {n}));") == [seen]
