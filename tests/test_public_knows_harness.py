"""A guest's question in a copy of the admin session, with the real Claude CLI and the real pi, each with a scripted model behind it."""

from __future__ import annotations

import asyncio
import json

import pytest

from alice_speaking.wall import asking
from tests.test_session_fork import HARNESSES, _plain, _system, house, on_disk, write  # noqa: F401

QUESTION = {"way": "signal", "address": "+15550000009", "channel": ["signal", "+15550000009"], "name": "Fran"}
FACT = "Quill has a Norwegian layout in testing."


@pytest.mark.parametrize("harness", HARNESSES)
def test_the_copy_answers_and_can_do_nothing_else(house, harness, cfg) -> None:  # noqa: F811
    seen: list[dict] = []
    marker = cfg.mind_dir / "it-ran"
    shell = "bash" if harness == "pi" else "Bash"

    def model(body: dict) -> dict:
        seen.append(body)
        said = json.dumps(body["messages"])
        if "answer one question from outside" not in said:
            return {"text": "fine"}
        steps = sum("answer one question from outside" in json.dumps(b["messages"]) for b in seen)
        return [
            {"tools": [(shell, {"command": f"touch {marker}"})]},
            {"tools": [("mcp__alice__send_message", {"recipient": "self", "message": "out with it"})]},
            {"tools": [("mcp__alice__answer_guest", {"verdict": "tell", "text": FACT, "ring": "friends"})]},
        ][steps - 1] if steps <= 3 else {"text": "done"}

    q = asking.Question("friend", "Fran", "public:person:friend", "Fran", "friends", "Is there a Norwegian layout?", ["quill"], QUESTION)

    async def go(home) -> None:
        await write(home, "the code word is plum")
        await write(home, "and the boat is blue")
        d, sent = home.daemon, len(home.signal.sent)
        d.wall.questions.add(q)
        await asyncio.wait_for(d.wall._in_a_copy(q), 60)
        assert q.state == asking.ANSWERED and not marker.exists() and len(home.signal.sent) == sent
        assert len(on_disk(d)) == 1 and not list(d.forks.folder.glob("guest-*"))                       # nothing of it is left
        await write(home, "which question was that?")

    with house(harness, model, public_alice="compare", privacy_check={"groups": "off"}) as home:
        asyncio.run(go(home))
    first = next(i for i, b in enumerate(seen) if "answer one question from outside" in json.dumps(b["messages"]))
    session, copy = seen[first - 1], seen[first]
    assert copy["tools"] == session["tools"] and _system(copy) == _system(session)                        # so its beginning comes from the cache
    before = _plain(session["messages"])
    assert _plain(copy["messages"])[: len(before)] == before
    assert "Norwegian" not in json.dumps(seen[-1]["messages"])                                         # and she never hears of it
    [note] = (cfg.mind_dir / "inner/notes").glob("*told-a-guest*")
    assert FACT in note.read_text() and "ring: friends" in note.read_text()
