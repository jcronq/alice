"""The excerpt shown for a note is its best passage, not its metadata."""

from __future__ import annotations

import pytest

from alice_speaking.retrieval.excerpt import best_passage, is_noise


def _texts(body, *terms, **kw):
    return [p["text"] for p in best_passage(body, terms, **kw)]


NOTE = """domain: smart-home
- [[bass-notes]]
- [[subwoofer]] — bass settings
# Theater sound
Overview of the bass and the room.

## Levels
Adjust the bass with the subwoofer level command.
It takes effect right away.
Unrelated closing line."""


def test_best_passage_skips_metadata_and_link_lists():
    assert _texts(NOTE, "adjust", "bass", "subwoofer")[0] == (
        "Adjust the bass with the subwoofer level command."
    )


def test_line_numbers_point_into_the_body():
    first = best_passage(NOTE, ["adjust"])[0]
    assert NOTE.split("\n")[first["n"] - 1] == first["text"]


def test_word_endings_still_match():
    assert _texts("intro\nadjusting speakers", "adjust", "speaker") == [
        "adjusting speakers"
    ]


def test_opening_prose_when_nothing_matches():
    assert _texts(NOTE, "zebra")[0] == "Overview of the bass and the room."


def test_long_lines_are_trimmed_around_the_match():
    (text,) = _texts("filler " * 200 + "the needle here " + "more " * 200, "needle")
    assert "needle" in text and len(text) < 300


def test_line_cap_and_empty_body():
    assert len(best_passage(NOTE, ["bass"], 1)) == 1
    assert best_passage("", ["bass"]) == []


@pytest.mark.parametrize(
    "line,noise",
    [
        ("", True),
        ("---", True),
        ("- [[some-note]]", True),
        ("- [[some-note]] — its title", True),
        ("  - \"[[some-note]] — its title\"", True),
        ("access_count: 4", True),
        ("Note: the pump is loud", False),
        ("[[pump]] runs whenever the barn drops below ten degrees, unless the timer "
         "in the hallway has been switched off by hand.", False),
    ],
)
def test_is_noise(line, noise):
    assert is_noise(line) is noise
