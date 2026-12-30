"""A message the privacy check holds back is asked about in the app when approvals are on, and as before when they aren't.
Then the same in the real daemon, with his thumb on Signal. Fakes only, invented people."""
from __future__ import annotations

import asyncio
import json
import pathlib

import pytest

from alice_speaking.approvals import Approvals
from alice_speaking.outbound_privacy import guard
from core import approvals as core
from tests.test_outbound_privacy import CREDENTIAL, GROUP, SECRET, STOP, THEIRS, TO_ROWAN, World, _file
from tests.test_outbound_privacy_daemon import SECRET as HIS, _stopped, d  # noqa: F401
from tests.test_signal_reactions import FRIEND, NOW, OWNER, _line, _react, _receive
from tests.test_signal_reactions import GROUP as CREW


class Yes(core.Box):
    """His answer in the app, without a console."""

    on = True
    said: dict = {}

    def _answer(self, r):
        return self.said.get(r.id) or super()._answer(r)


def world(tmp_path, *verdicts, **settings):
    w = World(tmp_path, *verdicts, **settings)
    (tmp_path / "approvals").mkdir()
    w.box = Yes(tmp_path / "approvals", clock=lambda: __import__("time").time())
    w.box.said = {}

    async def send(_person, text, _files):
        return await w._notice(text)

    w.approvals = Approvals(w.box, send)
    w.privacy.ask_with(w.approvals)
    w._current_reply_channel = TO_ROWAN
    return w


async def tap(w, action):
    [r] = w.box.open_ones()
    w.box.said[r.id] = (action, "rowan", "app", w.box.clock())
    await w.approvals.look()
    await asyncio.sleep(0.03)


def test_he_is_asked_once_and_a_yes_sends_exactly_that(tmp_path):
    async def go():
        w = world(tmp_path, STOP)
        path = _file(tmp_path)
        said = str((await w.stop(files=[path])).for_alice)
        assert w.told == [] and "one tap" in said and "Don't ask" in said
        [r] = w.box.open_ones()
        assert (r.kind, r.text, r.look_first) == (guard.HELD, SECRET, True) and "Friday Crew" in r.does and "health" in r.why
        assert "appendix" not in r.title + r.does + r.why
        pathlib.Path(path).unlink()
        await tap(w, "approve")
        assert w.sent == [(GROUP.address, SECRET)] and w.signal_transport.files == [b"picture"]
        assert w.told == [] and "let the message" in w.privacy.take_news()
        await w.approvals.look()
        assert len(w.sent) == 1
    asyncio.run(go())


def test_a_no_leaves_it_unsent_and_she_hears_of_it(tmp_path):
    async def go():
        w = world(tmp_path, STOP)
        await w.stop()
        await tap(w, "decline")
        assert w.sent == [] and "said no" in w.privacy.take_news()
    asyncio.run(go())


def test_what_he_may_not_see_or_let_go_stays_a_notice(tmp_path):
    async def go():
        w = world(tmp_path, THEIRS)
        w._current_reply_channel = None
        await w.stop("Tobias is moving out")
        w.privacy.new_turn()
        await w.stop(CREDENTIAL)
        assert w.box.all() == [] and len(w.told) == 2
    asyncio.run(go())


def test_signal_didnt_take_it(tmp_path):
    async def go():
        w = world(tmp_path, STOP)
        await w.stop()

        async def down(*_a, **_k):
            raise ConnectionError

        w._dispatch_outbound = down
        await tap(w, "approve")
        assert w.sent == [] and "didn't go out" in w.told[-1]
    asyncio.run(go())


def test_off_or_not_possible_it_is_as_before(tmp_path, monkeypatch):
    async def go():
        w = world(tmp_path, STOP)
        monkeypatch.setattr(Yes, "on", False)
        await w.stop()
        assert w.box.all() == [] and len(w.told) == 1 and "👍" in w.told[0]
        assert await w.react(1001, "👍", False) and w.sent == [(GROUP.address, SECRET)]
    asyncio.run(go())


# -- in the daemon --------------------------------------------------------------------------


def _with_box(d, tmp_path):  # noqa: F811
    async def groups():
        return [{"id": CREW.removeprefix("group:"), "name": "Example"}]

    (tmp_path / "approvals").mkdir()
    d.approvals.box = Yes(tmp_path / "approvals")
    d.signal.list_groups = groups
    return d.approvals


def test_off_by_default(d):  # noqa: F811
    assert not d.approvals.on
    _stopped(d)
    assert len(d.privately) == 1


def test_only_his_own_thumb_in_his_own_chat(d, tmp_path):  # noqa: F811
    a = _with_box(d, tmp_path)
    _stopped(d)
    assert d.privately == []
    asyncio.run(a.answered("", "approvals", None, 0))          # he asks what is waiting
    [(to, text)] = d.privately
    assert to == OWNER and HIS in text and "appendix" not in d.cfg.event_log_path.read_text()
    stamp = NOW + 6
    _receive(d, _react(FRIEND, NOW + 10, stamp), _react(OWNER, NOW + 12, stamp, group=True), _line(FRIEND, NOW + 13, message="yes"))
    assert not [s for s in d.signal.sent if s[0] == CREW]
    assert _receive(d, _react(OWNER, NOW + 15, stamp)) == []
    assert [s for s in d.signal.sent if s[0] == CREW] == [(CREW, HIS)]


def test_after_a_restart_the_group_still_has_its_name(d, tmp_path):  # noqa: F811
    a = _with_box(d, tmp_path)
    _stopped(d)
    [r] = a.box.open_ones()
    assert r.does == "It goes to the group “Example”, as it is."
    d.signal_transport._group_names.clear()
    a.box.said = {r.id: ("approve", "o", "app", a.box.clock())}
    asyncio.run(a.look())
    assert [s for s in d.signal.sent if s[0] == CREW] == [(CREW, HIS)]


def test_a_group_with_another_name_than_he_saw(d, tmp_path):  # noqa: F811
    a = _with_box(d, tmp_path)
    _stopped(d)
    [r] = a.box.open_ones()
    d.signal_transport._group_names[CREW.removeprefix("group:")] = "Everybody"
    a.box.said = {r.id: ("approve", "o", "app", a.box.clock())}
    asyncio.run(a.look())
    assert not [s for s in d.signal.sent if s[0] == CREW] and "couldn't be used" in d.privately[-1][1]


def test_a_turn_can_ask_but_no_tool_answers():
    """Neither the tools she has nor the command line name the way an answer comes in."""
    src = pathlib.Path(__file__).resolve().parents[1] / "src"
    for path in [*(src / "alice_speaking/tools").rglob("*.py"), src / "core/approvals_cli.py"]:
        text = path.read_text()
        assert ".heard(" not in text and "answer.json" not in text, path


def test_the_command_line(tmp_path, capsys, monkeypatch):
    from core import approvals_cli

    (tmp_path / "a").mkdir()
    box = Yes(tmp_path / "a")
    monkeypatch.setattr(core, "at", lambda: box)
    assert approvals_cli.main(["ask", "Order the filter?", "--does", "I order one filter."]) == 0
    rid = capsys.readouterr().out.split()[0]
    assert box.get(rid).kind == "ask" and approvals_cli.main(["state", rid]) == 0 and "open" in capsys.readouterr().out
    assert approvals_cli.main(["ask", "x", "--does", "two\nlines"]) == 2
    assert approvals_cli.main(["withdraw", rid]) == 0 and box.state(rid) == "withdrawn"
    assert json.loads((tmp_path / "a" / rid / "closed.json").read_text())
