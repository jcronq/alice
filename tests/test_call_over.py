"""Her turn on what was said last on a call that is over (alice_speaking/call_over.py):
nobody is on the line, so she writes to them on Signal. Everything here is invented."""
from __future__ import annotations

import asyncio
import importlib
import time
import types

import pytest

from alice_speaking import call_over, calls as calls_module
from prompts import load as load_prompt
from status_site import server
from tests.test_signal_calls import AT, Console, alice, folder, phone, site, write  # noqa: F401


OVER = "voice_mode: call\ncall: over\n"


@pytest.fixture
def signal(phone, alice, monkeypatch):  # noqa: F811
    """What left on Signal, at night, with the console open in front of them."""
    sent = []

    async def outbound(channel, text, attachments=None, **kw):
        sent.append((channel.address, text, kw["bypass_quiet"]))

    monkeypatch.setattr(alice, "_dispatch_outbound", outbound)
    presence = importlib.import_module("alice_speaking.infra.presence")
    monkeypatch.setattr(presence, "check_focused", lambda: types.SimpleNamespace(focused=True, focused_within_s=1.0, error=None))
    return sent


def theirs(alice, thread=None):  # noqa: F811
    from alice_speaking.transports.base import ChannelRef

    who = alice._calls._whose(thread)
    return ChannelRef("signal", calls_module.signal_ids(who)[0], durable=True)


@pytest.mark.parametrize("known_by", ["the message", "the console", "nobody listens"])
@pytest.mark.parametrize("ago,awake", [(60, True), (7200, False)])
def test_she_answers_on_signal(phone, alice, folder, signal, known_by, ago, awake):  # noqa: F811
    at = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - ago))

    async def act(on, _k):
        assert isinstance(on, call_over.Afterwards)
        await alice._send_message(theirs(alice), "The garage is locked.")
        await write(on, "a1", "Sent.")

    async def go():
        k = await phone(act, at=at, more=OVER if known_by == "the message" else "voice_mode: call\nquick: owed\n")
        assert "send_message" in k.prompt and "<say>" not in k.prompt and "The call is over" in k.prompt
        assert signal == [(theirs(alice).address, "The garage is locked.", awake)]
        assert phone.chat() == [] and "a.md" in phone.handled() and "missed_reply" not in phone.events

    async def with_console():
        if known_by != "the console":
            return await go()
        async with OverConsole(folder):
            await go()

    asyncio.run(with_console())


class OverConsole(Console):
    async def __aenter__(self):
        self.path.parent.mkdir(exist_ok=True)

        async def serve(r, w):
            await r.readline()
            w.write(b'{"ok": false, "over": true}\n')
            w.close()

        self.server = await asyncio.start_unix_server(serve, str(self.path))
        return self


def test_nothing_to_say_and_what_goes_wrong(phone, alice, folder, signal):  # noqa: F811
    async def says(on, text):
        await write(on, "a1", text)

    async def fails(on, _k):
        raise RuntimeError("API error")

    async def sends_and_fails(on, _k):
        await alice._send_message(theirs(alice), "Done.")
        raise RuntimeError("API error")

    async def go():
        await phone(lambda on, _k: says(on, "-"), more=OVER)
        assert phone.chat() == [] and "a.md" in phone.handled() and "missed_reply" not in phone.events
        await phone(lambda on, _k: says(on, "It is locked."), name="b.md", more=OVER)      # she forgot to send it
        assert [r["text"] for r in phone.chat()] == ["It is locked."]
        await phone(fails, name="c.md", more=OVER)
        assert "c.md" not in phone.handled()                                                # once more
        await phone(sends_and_fails, name="d.md", more=OVER)
        assert "d.md" in phone.handled()                                                    # never twice
        assert len(signal) == 1

    asyncio.run(go())


@pytest.mark.parametrize("heard,follows", [("It is locked.", False), ("It is …", True), ("", True)])
def test_they_hang_up_while_she_answers(phone, alice, folder, tmp_path, heard, follows):  # noqa: F811
    alice._calls._surface_dir = tmp_path / "left"

    async def go():
        async with Console(folder, result={"why": "over", "heard": heard}) as _c:
            await phone(lambda on, _k: write(on, "a1", "It is locked."))
            assert [r["text"] for r in phone.chat()] == ["It is locked."]
            left = [p.read_text() for p in alice._calls._surface_dir.glob("*.md")]
            assert len(left) == follows
            if follows:
                assert "You were saying: \"It is locked.\"" in left[0] and f"message_at: {AT}" in left[0]
                assert ("heard nothing" in left[0]) is (heard == "")

    asyncio.run(go())


def test_what_the_status_page_writes(site):  # noqa: F811
    for thread in (None, "partner"):
        server.handle_chat(site, {"key": "k", "text": "lock the", "input": "voice", "voice_mode": "call",
                                  "spoken_over": {"before": [], "ended": True, "cut_off": True}, "thread": thread})
        [p] = site.surface_dir.glob("*.md")
        doc = p.read_text()
        p.unlink()
        assert "\ncall: over\n" in doc.split("\n---")[0] + "\n"
        assert "over by now" in doc and "cut off in the middle" in doc and "hears silence" not in doc
    prompt = load_prompt("speaking.turn.call_over", body="B", surface_id="s", left_behind="", owed=True,
                         name="Sam", recipient="sam")
    assert "`send_message` to `sam`" in prompt and "minutes" in prompt
