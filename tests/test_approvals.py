"""Asking for a yes: Alice's side (core/approvals.py, alice_speaking/approvals.py) and the console's
(apps/alice-console/backend/approvals.py) on one folder. Nothing leaves this process; Signal and Apple are lists."""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402

from alice_speaking.approvals import GRACE_S, Approvals  # noqa: E402
from core import approvals as core  # noqa: E402

there = pytest.importorskip("backend.approvals")

NOON = datetime(2026, 12, 28, 12, tzinfo=core.HOME).timestamp()


class House:
    """The folder, both sides of it, his Signal chat and a clock."""

    def __init__(self, tmp: Path) -> None:
        self.now, self.tmp = NOON, tmp
        self.folder, self.pub = tmp / "approvals", tmp / "ro" / "approvals.pub"
        self.console = there.Approvals(lambda: self.folder, lambda: tmp / "private", lambda: self.pub, clock=lambda: self.now)
        self.console.prepare()
        self.on = True
        self.said: list[tuple[str, str, list]] = []
        self.gone: list[int] = []
        self.done: list = []
        self.signal_down = False
        self.restart()

    def restart(self) -> None:
        self.box = core.Box(self.folder, key=self.pub, enabled=lambda: self.on, clock=lambda: self.now, writable=lambda p: False)

        async def send(person, text, files):
            if self.signal_down:
                raise ConnectionError("down")
            self.said.append((person, text, [Path(f).read_bytes() for f in files]))
            return [1000 + len(self.said)]

        async def unsend(_person, ts):
            self.gone.append(ts)

        async def handler(req, outcome, yes):
            self.done.append((req.id, outcome, yes and (yes.payload, yes.text, [Path(f).read_bytes() for f in yes.files], yes.via)))

        self.alice = Approvals(self.box, send, surface_dir=self.tmp / "surface", unsend=unsend, clock=lambda: self.now)
        self.alice.when("file-lock", handler, words=self.words)

    @staticmethod
    def words(payload, text, files):
        return "Send a file to Kim?", f"{payload['to']} gets “{files[0]}” on Signal, once."

    def ask(self, **kw) -> core.Request:
        plan = self.tmp / "Plan.pdf"
        plan.write_bytes(b"the plan")
        return self.box.ask(**{"kind": "file-lock", "title": "Send a file to Kim?", "does": "Kim gets “Plan.pdf” on Signal, once.", "text": "Here it is.",
                               "files": [plan], "payload": {"to": "Kim"}, **kw})

    def tap(self, r, action="approve", person="", digest=None):
        return self.console.answer(r.id, person, "jason", action, digest or r.digest)

    def look(self) -> None:
        asyncio.run(self.alice.look())


@pytest.fixture
def h(tmp_path):
    return House(tmp_path)


def refused(call, status=409) -> str:
    with pytest.raises(HTTPException) as e:
        call()
    assert e.value.status_code == status
    return e.value.detail


# -- the yes ---------------------------------------------------------------------------


def test_a_yes_in_the_app_reaches_the_code_that_asked_with_what_he_saw(h):
    r = h.ask()
    (h.tmp / "Plan.pdf").write_bytes(b"something else by now")
    assert h.console.view(r.id, "")["does"] == r.does
    h.tap(r)
    h.look()
    h.look()
    assert h.done == [(r.id, "approved", ({"to": "Kim"}, "Here it is.", [b"the plan"], "app"))]
    assert h.box.state(r.id) == "used" and h.box.take(r.id, kind="file-lock") is None
    line = json.loads((h.tmp / "private" / "approvals-log.jsonl").read_text())
    assert (line["by"], line["action"], line["digest"]) == ("jason", "approve", r.digest)
    assert (h.tmp / "private" / "approvals-key.json").stat().st_mode & 0o777 == 0o600


def test_a_no_and_no_answer_are_never_a_yes(h):
    a, b = h.ask(), h.ask()
    assert h.box.take(a.id, kind="file-lock") is None
    h.tap(a, "decline")
    h.now = b.expires
    h.look()
    assert sorted(h.done) == sorted([(a.id, "declined", None), (b.id, "expired", None)])
    assert "over" in refused(lambda: h.tap(b)) and h.box.take(a.id, kind="file-lock") is None


def test_one_answer_only(h):
    r = h.ask()
    h.tap(r, "decline")
    assert "declined" in refused(lambda: h.tap(r))
    assert h.box.state(r.id) == "declined"


def test_a_yes_is_good_for_an_hour_and_survives_a_restart(h):
    r, late = h.ask(), h.ask()
    h.tap(r)
    h.tap(late)
    h.now += core.USE_S - 5
    h.restart()
    assert h.box.take(r.id, kind="file-lock").via == "app"
    h.now += 10
    assert h.box.take(late.id, kind="file-lock") is None


def test_the_answer_is_bound_to_what_was_shown(h):
    r = h.ask()
    path = h.folder / r.id / "request.json"
    path.write_text(path.read_text().replace("Kim gets", "Lee gets"))
    assert "changed" in refused(lambda: h.tap(r))
    path.write_text(path.read_text().replace("Lee gets", "Kim gets"))
    h.tap(r)
    path.write_text(path.read_text().replace('"to": "Kim"', '"to": "Lee"'))      # changed after the yes
    h.look()
    assert h.box.take(r.id, kind="file-lock") is None and not [d for d in h.done if d[1] == "approved"]


def test_a_changed_file_is_neither_shown_nor_approved_nor_used(h):
    r, s = h.ask(), h.ask()
    h.tap(s)
    for x in (r, s):
        (h.folder / x.id / "files" / "01-Plan.pdf").write_bytes(b"another plan")
    assert h.console.file(r.id, "01-Plan.pdf", "") is None
    assert "file" in refused(lambda: h.tap(r))
    assert h.box.take(s.id, kind="file-lock") is None


def test_nothing_alice_can_write_is_a_yes(h):
    r, other = h.ask(), h.ask()
    answer = h.folder / r.id / "answer.json"
    base = {"id": r.id, "digest": r.digest, "action": "approve", "for": "", "by": "jason", "at": h.now}
    h.tap(other)
    stolen = json.loads((h.folder / other.id / "answer.json").read_text())
    for forged in ({**base, "via": "app"}, {**base, "via": "app", "sig": "00" * 64}, {**stolen, "id": r.id, "digest": r.digest}, stolen,
                   {**base, "via": "signal"}, [], {}):
        answer.write_text(json.dumps(forged))
        assert h.box.state(r.id) != "approved" and h.box.take(r.id, kind="file-lock") is None, forged
    answer.write_text(json.dumps({**base, "via": "app", "sig": "00" * 64}))
    h.tap(r)                                             # and his own one still gets through
    assert h.box.take(r.id, kind="file-lock") is not None


def test_a_key_that_alice_could_change_is_none(h, monkeypatch):
    r = h.ask()
    h.tap(r)
    mine = core.Box(h.folder, key=h.pub, clock=lambda: h.now)          # really looks: this test may write there
    assert not mine.on and mine.take(r.id, kind="file-lock") is None
    with pytest.raises(core.Bad):
        mine.ask(kind="x", title="t", does="d")


def test_a_request_with_other_words_than_the_asking_code_uses_is_refused(h):
    """Any program of hers can write a request: he would say yes to something harmless."""
    r = h.ask(does="Nothing much happens.", payload={"to": "Lee"})
    h.tap(r)
    h.look()
    assert h.done == [(r.id, "expired", None)] and "nothing happened" in h.said[-1][1]


def test_off_means_no(h):
    r = h.ask()
    h.tap(r)
    h.on = False
    h.look()
    assert not h.done and h.box.take(r.id, kind="file-lock") is None
    with pytest.raises(core.Bad):
        h.ask()


def test_both_sides_sign_the_same_words():
    args = ("20261228-0011223344556677", "ab" * 32, "approve", "", 1798462800.123456)
    assert core.signed_words(*args) == there.signed_words(*args)


@pytest.mark.parametrize("kw", [{"title": ""}, {"title": "x" * 81}, {"does": "a\nb"}, {"does": "see https://x.example"}, {"minutes": 1}, {"title": "a‮b"},
                                {"kind": "../x"}, {"for_": "../x"}, {"text": "x" * 20_001}, {"files": ["/nowhere"]}, {"files": ["x"] * 11}])
def test_what_cant_be_shown_isnt_asked(h, kw):
    with pytest.raises(core.Bad):
        h.ask(**kw)
    assert not h.box.all() and not [p for p in h.folder.iterdir() if p.is_dir()]


def test_replaced_withdrawn_and_not_asked_twice(h):
    a = h.ask(once="plan")
    assert h.ask(once="plan").id == a.id
    b = h.ask(replaces=a.id)
    assert (h.box.state(a.id), h.console.view(a.id, "")["replaced_by"]) == ("withdrawn", b.id)
    assert "needed" in refused(lambda: h.tap(a))
    h.box.withdraw(b.id)
    assert h.console.open_ones("") == []


def test_at_night_the_time_begins_in_the_morning(h):
    h.now = datetime(2026, 12, 28, 23, 30, tzinfo=core.HOME).timestamp()
    morning = datetime(2026, 12, 29, 8, tzinfo=core.HOME).timestamp()
    assert h.ask(minutes=60).expires == morning + 3600
    assert h.ask(minutes=60, night=True).expires == h.now + 3600


def test_old_ones_are_deleted(h):
    r = h.ask()
    h.now = r.expires + core.KEEP_S + 1
    h.look()
    assert not (h.folder / r.id).exists()


# -- whose it is -------------------------------------------------------------------------


def test_everybody_sees_and_answers_only_their_own(h):
    his, hers = h.ask(), h.ask(for_="katie")
    assert [v["id"] for v in h.console.open_ones("")] == [his.id] and [v["id"] for v in h.console.open_ones("katie")] == [hers.id]
    refused(lambda: h.tap(his, person="katie"), 404)
    refused(lambda: h.tap(hers), 404)
    assert h.console.file(his.id, "01-Plan.pdf", "katie") is None
    h.tap(hers, person="katie")
    assert h.box.state(hers.id) == "approved" and h.box.state(his.id) == "open"


# -- Signal ----------------------------------------------------------------------------------


def test_signal_only_if_no_phone_was_told(h):
    told, untold = h.ask(), h.ask()
    h.console.told(told.id)
    h.look()
    assert not h.said
    h.now += GRACE_S + 1
    h.look()
    h.look()
    assert len(h.said) == 1
    person, text, files = h.said[0]
    assert person == "" and untold.does in text and "Here it is." in text and files == [b"the plan"]


def test_urgent_goes_both_ways_at_once(h):
    r = h.ask(urgent=True)
    h.console.told(r.id)
    h.look()
    assert len(h.said) == 1


@pytest.mark.parametrize("emoji, outcome", [("👍", "approved"), ("👍🏽", "approved"), ("👎", "declined")])
def test_a_thumb_on_the_text_is_the_answer(h, emoji, outcome):
    r = h.ask(urgent=True)
    h.look()
    assert not asyncio.run(h.alice.reacted("", 999, emoji, False)), "on something else"
    assert not asyncio.run(h.alice.reacted("katie", 1001, emoji, False)), "somebody else's"
    assert asyncio.run(h.alice.reacted("", 1001, emoji, False))
    assert [d[:2] for d in h.done] == [(r.id, outcome)]
    assert h.console.view(r.id, "")["state"] == outcome and h.console.open_ones("") == []
    assert "already" in refused(lambda: h.tap(r))
    assert h.gone == [], "his own answer stays where he gave it"


def test_yes_and_no_in_words(h):
    r = h.ask(urgent=True)
    h.look()
    say = lambda text, quoted=None, last=0: asyncio.run(h.alice.answered("", text, quoted, last))  # noqa: E731
    assert not say("yes", last=5000), "she wrote something else since: he means that"
    assert not say("yes, but call me first") and not say("what is that?")
    assert say("Yes please.")
    assert [d[:2] for d in h.done] == [(r.id, "approved")]
    a, b = h.ask(urgent=True), h.ask(urgent=True)
    h.look()
    assert say("no") and "More than one" in h.said[-1][1] and len(h.done) == 1
    stamp = next(1001 + i for i, s in enumerate(h.said) if "With: " in s[1] and i > 1)
    assert say("no", quoted=stamp) and h.done[-1][1] == "declined" and {h.box.state(a.id), h.box.state(b.id)} == {"declined", "open"}


def test_answered_in_the_app_the_signal_text_goes(h):
    r = h.ask(urgent=True)
    h.look()
    h.tap(r)
    h.look()
    assert h.gone == [1001] and h.done[0][1] == "approved"
    assert not asyncio.run(h.alice.reacted("", 1001, "👎", False))


def test_a_restart_makes_no_yes_and_no_second_text(h):
    """What he was sent is known only to the process that sent it: a file could name any message of hers."""
    r = h.ask(urgent=True)
    h.look()
    h.restart()
    h.look()
    assert len(h.said) == 1 and not asyncio.run(h.alice.reacted("", 1001, "👍", False))
    assert asyncio.run(h.alice.answered("", "approvals", None, 0)) and len(h.said) == 2
    assert asyncio.run(h.alice.reacted("", 1002, "👍", False)) and h.done[0][:2] == (r.id, "approved")


def test_signal_down_is_tried_again(h):
    h.signal_down = True
    h.ask(urgent=True)
    h.look()
    h.signal_down = False
    h.look()
    assert len(h.said) == 1


def test_a_yes_too_late_on_signal(h):
    r = h.ask(urgent=True)
    h.look()
    h.now = r.expires + 1
    asyncio.run(h.alice.reacted("", 1001, "👍", False))
    assert "over" in h.said[-1][1]
    h.look()
    assert [d[1] for d in h.done] == ["expired"]


def test_asked_from_the_command_line_the_answer_goes_to_alice(h):
    r = h.box.ask(kind="ask", title="Order the filter?", does="I order one filter for 12 dollars.")
    h.tap(r)
    h.look()
    text = next((h.tmp / "surface").glob("*.md")).read_text()
    assert "outcome: approved" in text and "one filter for 12 dollars" in text


def test_a_handler_that_fails_is_told_and_not_tried_again(h):
    async def broken(*_a):
        raise RuntimeError("secret words")

    h.alice.when("file-lock", broken, words=h.words)
    h.tap(h.ask())
    h.look()
    h.look()
    assert len(h.said) == 1 and "didn't work" in h.said[0][1] and "secret" not in h.said[0][1]


def test_what_another_program_asks_isnt_texted_from_here(h):
    """The file lock writes to him itself, and a thumb heard here wouldn't reach it: he would be asked twice, and one answer be lost."""
    h.ask(kind="somebody-else", urgent=True)
    h.look()
    assert not h.said
    assert asyncio.run(h.alice.answered("", "approvals", None, 0))
    assert len(h.said) == 1 and "in the app" in h.said[0][1] and "👍" not in h.said[0][1]


def test_another_program_takes_the_yes_itself(h):
    r = h.ask(kind="somebody-else")
    h.tap(r)
    h.look()
    assert h.box.take(r.id, kind="somebody-else").payload == {"to": "Kim"}
