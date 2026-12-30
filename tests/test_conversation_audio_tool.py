"""``conversation_audio``, the daemon's part: for whom, in which turn, and what she is told."""

from __future__ import annotations

import asyncio
import json

import pytest

from alice_speaking import calls as calls_module
from alice_speaking.tools import conversation_audio
from status_site import server
from tests.test_signal_calls import Bridge, folder, make, settings  # noqa: F401

AUDIO = {"for": ["owner"], "books": ["/media/books", "relative", 3], "sounds": []}


@pytest.mark.parametrize("audio,people", [
    (AUDIO, {"owner"}), ({}, set()), (None, set()), ({"for": ["owner"]}, set()), ({"for": "owner", "books": ["/b"]}, set()),
    ({"for": ["owner"], "books": ["not/absolute"]}, set())])
def test_it_is_off_unless_somebody_and_a_folder_are_named(audio, people):
    assert calls_module.audio_for(settings(audio=audio))[0] == people
    assert calls_module.audio_for({"calls": {**settings(audio=audio)["calls"], "enabled": False}}) == (set(), {})


def test_the_console_gets_the_folders(folder):  # noqa: F811
    make(folder, settings(audio=AUDIO)).write_policy()
    p = json.loads((folder / "policy.json").read_text())
    assert p["folders"] == {"books": ["/media/books"]}
    assert [x.get("audio") for x in p["people"]] == [True, None]


@pytest.mark.parametrize("who,error,live", [
    ({"speaking_to": ("console", None)}, None, True), ({"started_by": "owner"}, None, False),
    ({"speaking_to": ("console", "partner")}, "not_theirs", None), ({}, "not_theirs", None)])
def test_only_for_whom_the_turn_is(folder, who, error, live):  # noqa: F811
    async def go():
        calls = make(folder, settings(audio=AUDIO))
        calls.expect("t", "r", **who)
        calls.new_turn("t")
        async with Bridge(folder, {"ok": True, "now": "It plays."}) as b:
            return await calls.audio(do="play", what="x"), b.asked

    got, asked = asyncio.run(go())
    if error:
        assert got["error"] == error and not asked
    else:
        assert asked == [{"do": "play", "what": "x", "op": "audio", "person": "owner", "live": live, "at": ""}]


def test_what_the_tool_asks_and_says():
    asked, answer = [], {"ok": True, "now": "It plays."}

    async def ask(**req):
        asked.append(req)
        return answer

    [tool] = conversation_audio.build(ask)

    def use(**args):
        return asyncio.run(tool.handler(args))["content"][0]["text"]

    assert use(action="seek", chapter="next") == "It plays."
    use(action="seek", chapter=12)
    use(action="play", sounds=["a", "b"], gap_seconds=0.5)
    assert asked == [{"do": "seek", "chapter": 1}, {"do": "seek", "chapter": "12"}, {"do": "play", "sounds": ["a", "b"], "gap_s": 0.5}]
    assert "Say where" in use(action="seek") and "has to be" in use(action="delete") and len(asked) == 3
    assert "next_up" in use(action="prepare") and len(asked) == 3
    use(action="prepare", next_up=[{"announce": "One.", "sounds": ["a"], "gap_seconds": 1}])
    assert asked.pop() == {"do": "prepare", "next_up": [{"announce": "One.", "sounds": ["a"], "gap_s": 1}]}
    answer = {"ok": False, "error": "no_announcement", "n": 2}
    assert "needs an `announce`" in use(action="prepare", next_up=[{}]) and "row 2" in use(action="prepare", next_up=[{}])
    answer = {"ok": False, "error": "which", "items": ["books/A", "books/B"]}
    assert "books/A\nbooks/B" in use(action="play", what="a")
    answer = {"ok": False, "error": "spoke_again", "now": "Paused."}
    assert "stays paused" in use(action="resume")
    answer = {}
    assert "didn't answer" in use(action="status")


def test_she_is_told_what_is_on():
    note = server.spoken_over_note("Olive", {"audio": 'An audiobook, "X", is paused.'}, True)
    assert 'An audiobook, "X", is paused.' in note and "never tell or hint" in note
    note = server.spoken_over_note("Olive", {"audio": "Short sounds, played just now: a."}, True)
    assert "played just now: a." in note and "book" not in note
    assert server.spoken_over_note("Olive", {"audio": {"x": 1}}, True) == ""
