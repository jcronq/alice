"""The daemon's places that say who somebody is or what they may do, with the people file off, on compare and on.

Real daemon, real handlers, a fake model. People are made up (tests/test_cue_query.py)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from alice_speaking import _dispatch, calls, note_owner, other_people, signal_group, soul, text_talk
from alice_speaking import daemon as daemon_module
from alice_speaking.other_people import FILES, NOTES, SERVER
from alice_speaking.retrieval import cue_query, readers
from core import people
from tests.test_cue_query import FRIEND, OWNER, PARTNER, turn  # noqa: F401
from tests.test_other_people import WAYS, by_signal, world  # noqa: F401

STRANGER = "+15550000099"
#: What today's lists say, as a record: the owner and nobody else sees the notes.
SAME = {
    "owner": "owner",
    "people": {
        "owner": {"name": "Olive", "ring": "home admins", "home_admin": True,
                  "ways_in": {"signal": OWNER, "modern-mud": "mud-owner", "console": "owner", "ws": "owner", "viewer-chat": "owner", "voice": ["owner", "olive"]},
                  "agents": {"agent": {"name": "host-agent", "ways_in": {"cli": "1000"}}}},
        "partner": {"name": "Pat", "ways_in": {"signal": PARTNER, "modern-mud": "mud-partner", "console": "partner", "voice": "partner"}},
        "friend": {"name": "Fran", "ways_in": {"signal": FRIEND, "modern-mud": "mud-friend", "console": "friend", "voice": "friend"}},
    },
}


@pytest.fixture
def people_in(tmp_path):
    def make(d, mode, doc=SAME, **changes):
        path = people.file_in(d.cfg.mind_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = json.loads(json.dumps(doc))
        for pid, body in changes.items():
            doc["people"][pid] = {**doc["people"].get(pid, {}), **body}
        path.write_text(json.dumps({"mode": mode, **doc}))
        d.address_book.people = people.at(d.cfg.mind_dir)
        told = []
        d.address_book.people.on_difference = lambda *a: told.append(a)
        return told

    return make


def answers(d, ctx):
    """What every place says about everybody."""
    book, out = d.address_book, {}
    speaking = {**d.cfg.speaking, "calls": {"enabled": True, "allow": []}, "text_talk": {"socket": "/s", "allow": []}}
    for n in (OWNER, PARTNER, FRIEND, STRANGER):
        rec = book.lookup_by_native("signal", n)
        out[n] = (rec and rec.id, book.is_allowed("signal", n), signal_group.is_owner_source(book, "Olive", n), cue_query.is_private(ctx, "signal", n),
                  _dispatch._from_owner(ctx, "signal", n), getattr(other_people.for_message(ctx, transport="signal", native_id=n), "person", None),
                  note_owner.of_message(ctx, "signal", n).of, soul.for_message(ctx, transport="signal", native_id=n))
    for t in ("owner", "partner", "friend", "ghost"):
        out[t] = (cue_query.may_see_chat(ctx, t), getattr(other_people.for_chat(ctx, thread=t, status_dir=None), "person", None),
                  note_owner.of_chat(ctx, f"voice_mode: call\nspeaker: {t}\n---\nx", None).of,
                  readers.ring_of(t, speaking=d.cfg.speaking, book=book, owner="owner"))
    out["cli"] = (book.is_allowed("cli", "1000"), book.is_allowed("cli", "1001"), book.acts_on_behalf_of_for("cli", "1000"),
                  cue_query.is_private(ctx, "cli", "1000"), _dispatch._from_owner(ctx, "cli", "1000"))
    out["old gateway"] = [(cue_query.is_private(ctx, t, "owner"), _dispatch._from_owner(ctx, t, "owner")) for t in ("ws", "viewer-chat")]
    out["owner"] = (signal_group.owner_principal_id(book, "Olive"), book.emergency_recipient(), sorted(p.id for p in book.all_principals()))
    out["calls"] = [r.id for m in (calls, text_talk) for r in m.allowed_people(speaking, book)]
    out["send"] = [book.preferred_channel(x) for x in ("Pat", "friend", "nobody", STRANGER)]
    out["privacy"] = sorted(d.privacy._owners()) if getattr(d, "privacy", None) is not None else None
    return out


def test_the_same_answers_in_every_mode(turn, people_in):  # noqa: F811
    d = turn.daemon
    before = answers(d, turn.ctx)
    for mode in ("off", "compare"):
        told = people_in(d, mode)
        assert answers(d, turn.ctx) == before
        # The settings let nobody call; the record lets home admins.
        assert {x[0] for x in told} == ({"calls", "text_talk"} if mode == "compare" else set())
    people_in(d, "on")
    now = answers(d, turn.ctx)
    assert now.pop("calls") == ["owner", "owner"] and before.pop("calls") == []
    assert now == before


def test_compare_writes_down_what_differs_and_changes_nothing(turn, people_in):  # noqa: F811
    d = turn.daemon
    before = answers(d, turn.ctx)
    told = people_in(d, "compare", friend={"removed": "2030-01-01"}, partner={"ring": "home admins", "home_admin": True})
    assert answers(d, turn.ctx) == before
    assert {"signal", "console", "voice", "the notes", "whose turn it is", "a ring", "everybody"} <= {x[0] for x in told}
    assert "+1555" not in repr(told)


def test_the_event_has_no_address(turn, people_in, monkeypatch):  # noqa: F811
    d, events = turn.daemon, []
    monkeypatch.setattr(d.events, "emit", lambda e, **kw: events.append((e, json.dumps(kw))))
    people_in(d, "compare", friend={"removed": "2030-01-01"})
    d.address_book.people.on_difference = d._people_differ
    answers(d, turn.ctx)
    assert events and {e for e, _ in events} == {"people_differ"} and "+1555" not in repr(events)


def test_on_a_removed_person_is_a_stranger_everywhere(turn, people_in):  # noqa: F811
    d = turn.daemon
    people_in(d, "on", friend={"removed": "2030-01-01"})
    got = answers(d, turn.ctx)
    assert got[FRIEND] == got[STRANGER] and got["friend"] == got["ghost"]
    assert got["send"][1] is None and "friend" not in got["owner"][2]


def test_on_somebody_new_needs_only_the_record(turn, people_in):  # noqa: F811
    d = turn.daemon
    people_in(d, "on", una={"name": "Una", "ways_in": {"signal": STRANGER}, "roles": ["caller"]})
    assert d.address_book.is_allowed("signal", STRANGER) and d.address_book.preferred_channel("Una").address == STRANGER
    assert not cue_query.is_private(turn.ctx, "signal", STRANGER)
    assert [r.id for r in calls.allowed_people({"calls": {"enabled": True}}, d.address_book)] == ["owner", "una"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("mode", ["off", "compare", "on"])
def test_a_guest_gets_nothing_by_writing(world, people_in, tmp_path, way, mode):  # noqa: F811
    w = world(True)
    people_in(w.daemon, mode, friend={"roles": ["game writer", "plex adder", "caller"]})
    WAYS[way](w, "friend", tmp_path)
    assert w.other[0] is not None and w.other[0].person != "owner"
    assert all("Blocked" in w.got[t] for t in ("Read", "Grep", "Bash", "mcp__alice__read_memory"))


def test_what_a_message_says_about_its_sender_counts_for_nothing(world, people_in):  # noqa: F811
    w = world(True)
    people_in(w.daemon, "on")
    by_signal(w, FRIEND, source_name="Olive")
    assert w.other[0].person == "friend" and "Blocked" in w.got["Bash"]


def test_the_owner_and_the_home_admins_have_their_tools(world, people_in):  # noqa: F811
    w = world(True)
    people_in(w.daemon, "on", partner={"ring": "home admins", "home_admin": True})
    for n in (OWNER, PARTNER):
        by_signal(w, n)
        assert w.other[-1] is None and not any(w.got.values())


def test_an_agent_from_elsewhere_is_not_its_person(turn, people_in):  # noqa: F811
    d = turn.daemon
    people_in(d, "on", owner={"agents": {"far": {"ways_in": {"a2a": "far"}}, "agent": {"ways_in": {"cli": "1000"}}}})
    other = other_people.for_message(turn.ctx, transport="a2a", native_id="far")
    p = d.address_book.people
    assert other.person == "far" and not any(other_people.may(other, a, people=p) for a in (NOTES, FILES, SERVER, "tool.unknown"))
    assert not cue_query.is_private(turn.ctx, "a2a", "far")
    assert other_people.for_message(turn.ctx, transport="cli", native_id="1000") is None


def test_with_a_broken_file_that_is_on_nobody_gets_in(turn, people_in):  # noqa: F811
    d = turn.daemon
    old = d.address_book.emergency_recipient()
    people_in(d, "on")
    people.file_in(d.cfg.mind_dir).write_text("mode: on\npeople: [")
    assert not any(d.address_book.is_allowed("signal", n) for n in (OWNER, PARTNER, FRIEND))
    assert other_people.for_message(turn.ctx, transport="signal", native_id=OWNER).person == "unknown"
    assert not cue_query.is_private(turn.ctx, "ws", "owner")
    assert d.address_book.emergency_recipient() == old != None  # noqa: E711 — an alarm still has to arrive


def test_a_real_daemon_has_the_record_of_its_mind(turn):  # noqa: F811
    d = daemon_module.SpeakingDaemon(turn.daemon.cfg)
    assert d.address_book.people is people.at(d.cfg.mind_dir) and d.address_book.people.mode == "off"


def test_the_console_hears_who_may_call_when_the_file_changes(turn, people_in):  # noqa: F811
    d, written = turn.daemon, []
    d._calls = d._text_talks = SimpleNamespace(write_policy=lambda: written.append(1))
    people_in(d, "on")
    for _ in range(3):
        d._maybe_people_changed()
    assert written == [1, 1]


@pytest.mark.parametrize("tool, given, refused", [
    ("Write", {"file_path": "config/people/people.yaml", "content": "x"}, True), ("Edit", {"file_path": "config/people/people.yaml"}, True),
    ("mcp__alice__write_file", {"path": "config/../config/people/new.yaml"}, True), ("Write", {"file_path": "config/people.txt"}, False),
    ("Read", {"file_path": "config/people/people.yaml"}, False), ("Write", {"file_path": "link/people.yaml"}, True),
])
def test_she_can_read_the_file_and_not_write_it(turn, tool, given, refused):  # noqa: F811
    d = turn.daemon
    mind = d.cfg.mind_dir
    (mind / "config/people").mkdir(parents=True, exist_ok=True)
    (mind / "link").symlink_to(mind / "config/people")
    call = {"tool_name": tool, "tool_input": given, "cwd": str(mind)}
    # In the owner's own turn too, and in a job.
    for hook in (d._pretooluse_hook, d._job_pretooluse_hook):
        got = asyncio.run(hook(call, "t", None))
        assert ("never from here" in json.dumps(got)) is refused


def test_in_a_group_only_the_owner_of_the_record_starts_something(turn, people_in):  # noqa: F811
    d = turn.daemon
    people_in(d, "on")
    assert [signal_group.is_owner_source(d.address_book, name, n) for name in ("Olive", "Pat", "") for n in (OWNER, PARTNER)] == [True, False] * 3
