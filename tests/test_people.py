"""One record for each person: the file, who somebody is, what they may do, and moving over from the old lists.

People, numbers and addresses are made up."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import note_fields, people
from core.people import COMPARE, NEEDS_A_YES, NOT_GIVEN, OFF, ON, STRANGER, edit, from_lists, record

FILE = """
mode: on
owner: olive
takes_over: pat
people:
  olive:
    name: Olive
    ring: home admins
    home_admin: true
    ways_in: {signal: ["+15550000001", "uuid-olive"], console: olive, voice: olive, cli: "1000", gmail: Olive@Example.com, viewer-chat: olive}
    agents:
      typist: {ways_in: {cli: "1001", a2a: typist}, ring: contributors, roles: [game player]}
  pat:
    name: Pat
    ring: parents
    home_admin: true
    ways_in: {signal: "+15550000002", console: pat, voice: [pat, patty]}
  fran:
    name: Fran
    ring: friends
    roles: [plex adder, game player]
    ways_in: {signal: "+15550000003", console: fran, voice: fran}
    agents:
      frans-bot: {ways_in: {a2a: frans-bot}, ring: public, roles: [game writer]}
  newt:
    ways_in: {signal: "+15550000004"}
  shut:
    blocked: true
    roles: [game player]
    ways_in: {signal: "+15550000005"}
  gone:
    removed: 2030-01-02
    ways_in: {signal: "+15550000006", console: gone, voice: gone, gmail: gone@example.com}
agents:
  other-alice: {ways_in: {a2a: other-alice}, ring: contributors, roles: [game player]}
"""


@pytest.fixture
def at(tmp_path):
    """``at(text)`` writes the file and gives back what reads it."""
    path = people.file_in(tmp_path)
    path.parent.mkdir(parents=True)

    def make(text=FILE):
        tmp = path.with_name("new")
        tmp.write_text(text)
        os.replace(tmp, path)
        return people.at(tmp_path)

    return make


# -- who ---------------------------------------------------------------------------------


@pytest.mark.parametrize("way, address, who, sure", [
    ("signal", "+15550000001", "olive", "sure"), ("signal", "uuid-olive", "olive", "sure"), ("console", "pat", "pat", "sure"),
    ("calls", "+15550000002", "pat", "likely"), ("voice", "Patty", "pat", "likely"), ("gmail", "olive@example.com", "olive", "likely"),
    ("viewer-chat", "olive", "olive", "likely"), ("a2a", "typist", "typist", "sure"), ("cli", "1001", "typist", "sure"),
    ("a2a", "other-alice", "other-alice", "sure"),
])
def test_one_person_many_ways_in(at, way, address, who, sure):
    got = at().person_of(way, address)
    assert (got.speaker, got.sure) == (who, sure)


@pytest.mark.parametrize("way, address", [
    ("signal", "+15550009999"), ("signal", ""), ("signal", None), ("signal", "olive"), ("console", "+15550000001"), ("pigeon", "olive"),
    ("", "olive"), ("voice", "unknown"), ("a2a", "olive"), ("console", "typist"),
])
def test_anything_else_is_a_stranger(at, way, address):
    p = at()
    who = p.person_of(way, address)
    assert not who.known and not who.is_owner and who.ring == "public"
    assert not any(p.may(who, x) for x in record.catalogue().permissions) and p.why_not(who, "chat.talk") == STRANGER


@pytest.mark.parametrize("way, address", [("signal", "+15550000006"), ("console", "gone"), ("voice", "gone"), ("calls", "+15550000006"), ("gmail", "gone@example.com")])
def test_somebody_removed_is_out_on_every_way(at, way, address):
    p = at()
    assert not p.person_of(way, address).known
    assert not p.again("gone", way).known and not p.named("gone").known


def test_removing_counts_at_once(at):
    p = at()
    who = p.person_of("signal", "+15550000003")
    bot = p.person_of("a2a", "frans-bot")
    assert p.may(who, "game.look") and p.may(bot, "game.look")
    seen = edit.digest(p.path.read_text())
    edit.write(p.path, {"do": "remove", "id": "fran"}, seen=seen, by="olive")
    # Also for somebody who was looked up before, and for their agent.
    assert not p.may(who, "chat.talk") and not p.may(bot, "chat.talk")
    assert not any(p.person_of(*a).known for a in (("signal", "+15550000003"), ("console", "fran"), ("voice", "fran"), ("a2a", "frans-bot")))
    assert "+15550000003" not in p.path.read_text()


# -- what they may ------------------------------------------------------------------------


def test_roles(at):
    p = at()
    fran, newt = p.person_of("signal", "+15550000003"), p.person_of("signal", "+15550000004")
    may = lambda who: {x for x in record.catalogue().permissions if p.may(who, x)}  # noqa: E731
    assert may(newt) == {"chat.talk", "web.search"} and newt.ring == "public"
    assert may(fran) == may(newt) | {"library.look", "library.add", "game.look", "game.report"}
    assert may(p.person_of("signal", "+15550000005")) == set()
    assert may(p.person_of("signal", "+15550000002")) == set(record.catalogue().permissions) - {"server.run", "people.change"}
    assert may(p.person_of("signal", "+15550000001")) == set(record.catalogue().permissions)


def test_a_new_permission_is_the_owners_alone(at):
    p = at()
    assert [n for n in ("+15550000001", "+15550000002", "+15550000003") if p.may(p.person_of("signal", n), "rocket.launch")] == ["+15550000001"]


@pytest.mark.parametrize("way, address", [("voice", "olive"), ("calls", "+15550000001"), ("gmail", "olive@example.com"), ("viewer-chat", "olive")])
def test_a_voice_alone_is_not_enough_for_something_big(at, way, address):
    p = at()
    who = p.person_of(way, address)
    assert who.is_owner and p.may(who, "home.change")
    for big in ("server.run", "people.change", "game.change", "messages.send", "rocket.launch"):
        assert not p.may(who, big) and p.why_not(who, big) == NEEDS_A_YES
    assert p.may(p.again(who.id, "signal"), "server.run")


def test_an_id_without_a_way_is_never_sure(at):
    p = at()
    assert not p.may(p.by_id("olive"), "server.run") and p.may(p.by_id("olive"), "game.look")


def test_an_agent_has_what_it_was_given_and_no_more_than_its_person(at):
    p = at()
    typist, bot, other = (p.person_of("a2a", x) for x in ("typist", "frans-bot", "other-alice"))
    assert not typist.is_owner and p.may(typist, "game.look") and p.why_not(typist, "notes.look") == NOT_GIVEN and typist.ring == "contributors"
    # The bot has the role of a writer, its person hasn't.
    assert p.may(bot, "game.report") and not p.may(bot, "game.dialogue") and bot.ring == "public"
    assert other.id == "" and p.may(other, "game.look") and not p.may(other, "game.change")
    # On this machine it types for its person.
    here = p.person_of("cli", "1001")
    assert here.is_owner and p.may(here, "server.run") and here.ring == "home admins"


def test_cut_down_to_what_the_agent_that_does_it_may(at):
    p = at()
    owner, fran = p.person_of("signal", "+15550000001"), p.person_of("signal", "+15550000003")
    its = {"game.look", "game.change"}
    assert p.may(owner, "game.change", its) and not p.may(owner, "server.run", its) and not p.may(owner, "game.look", ())
    assert p.may(fran, "game.look", its) and not p.may(fran, "game.change", its) and not p.may(fran, "game.report", its)
    assert not p.may(owner, "game.look", "game.look, game.change")


def test_carried_on_by_id_the_person_is_looked_up_again(at):
    p = at()
    assert p.again("fran", "a2a", "frans-bot").as_agent
    assert not p.again("olive", "a2a", "frans-bot").known and not p.again("", "signal").known and not p.again("fran", "signal", "nobody").known
    assert not p.may("olive", "game.look") and not p.may(None, "game.look")


# -- the setting ---------------------------------------------------------------------------


def test_without_a_file_nothing_is_different(tmp_path):
    p = people.at(tmp_path)
    assert p.mode == OFF and not p.person_of("signal", "+15550000001").known
    assert p.settle("x", "old", lambda: 1 / 0, "closed") == "old"


@pytest.mark.parametrize("word, mode", [("on", ON), ('"on"', ON), ("off", OFF), ("compare", COMPARE), ("'compare'", COMPARE)])
def test_mode(at, word, mode):
    assert at(FILE.replace("mode: on", f"mode: {word}")).mode == mode


def test_what_counts_in_each_mode(at):
    owner, fran = ("signal", "+15550000001"), ("signal", "+15550000003")
    for mode, may in (("off", []), ("compare", [owner]), ("on", [owner, fran])):
        p = at(FILE.replace("mode: on", f"mode: {mode}"))
        assert [w for w in (owner, fran) if p.may(p.person_of(*w), "game.look")] == may
        assert p.would(p.person_of(*fran), "game.look")


def test_settle(at, caplog):
    told = []
    for mode, got in (("off", "old"), ("compare", "old"), ("on", "new")):
        p = at(FILE.replace("mode: on", f"mode: {mode}"))
        p.on_difference = lambda *a: told.append(a)
        for _ in range(3):
            assert p.settle("the door", "old", lambda: "new", "closed") == got
    assert told == [("the door", "old", "new")]                 # once, not for every message
    assert p.settle("the door", "old", lambda: 1 / 0, "closed") == "closed"
    p.on_difference = lambda *a: 1 / 0
    p = at(FILE.replace("mode: on", "mode: compare"))
    assert p.settle("another door", "old", lambda: 1 / 0, "closed") == "old"


# -- a file that doesn't hold together --------------------------------------------------------


@pytest.mark.parametrize("old, new", [
    ("owner: olive", "owner: nobody"), ("owner: olive", "owner: fran"), ("owner: olive", ""), ("owner: olive", "owner: gone"),
    ("takes_over: pat", "takes_over: fran"), ("takes_over: pat", "takes_over: olive"),
    ("  newt:", "  fran:"),                                         # an id twice
    ('"+15550000004"', '"+15550000003"'),                            # an address twice
    ('"+15550000004"', "+15550000004"),                              # a number, not text
    ("removed:", "remved:"), ("roles: [plex adder, game player]", "roles: [boss]"), ("roles: [plex adder, game player]", "roles: [notes and files]"),
    ("ring: friends", "ring: home admins"), ("ring: friends", "ring: personal"), ("ring: friends", "ring: extended family"),
    ("ring: friends", "home_admin: true\n    ring: friends"), ("ring: friends", 'home_admin: "yes"'),
    ("removed: 2030-01-02", "removed:"), ("  newt:", "  system:"), ("  newt:", "  typist:"), ("agents:\n  other", "agents: [\n  other"),
    ("mode: on\n", "mode: on\nroles: {spy: {may: [notes.look]}}\n"), ("mode: on\n", "mode: on\nroles: {spy: {may: [server.run]}}\n"),
    ("mode: on\n", "mode: on\nroles: {spy: {may: [rocket.launch]}}\n"), ("mode: on\n", "mode: on\nroles: {caller: {may: [game.look]}}\n"),
])
def test_one_mistake_and_nobody_gets_in(at, caplog, old, new):
    assert old in FILE
    p = at(FILE.replace(old, new, 1))
    assert p.mode == ON and p.record.broken
    assert not p.person_of("signal", "+15550000001").known
    assert p.settle("x", "old", lambda: "new", "closed") == "closed"
    assert "+1555" not in caplog.text and "+1555" not in p.record.broken
    at()                                                               # mended: at once
    assert p.person_of("signal", "+15550000001").is_owner


def test_a_broken_file_on_compare_or_off_changes_nothing(at):
    for mode in ("compare", "off"):
        p = at(f"mode: {mode}\npeople: [")
        assert p.settle("x", "old", lambda: "new", "closed") == "old" and p.mode == mode


def test_a_file_that_cannot_be_read_is_closed(tmp_path):
    path = people.file_in(tmp_path)
    path.mkdir(parents=True)
    p = people.at(tmp_path)
    assert p.mode == ON and p.settle("x", "old", lambda: "new", "closed") == "closed"


# -- changing it ---------------------------------------------------------------------------------


def test_changes(at):
    p = at()
    do = lambda **what: edit.write(p.path, what, seen=edit.digest(p.path.read_text()), by="olive")  # noqa: E731
    do(do="add", id="una", fields={"name": "Una", "ways_in": {"signal": "+15550000007"}})
    una = lambda: p.person_of("signal", "+15550000007")  # noqa: E731
    assert una().ring == "public" and not p.may(una(), "game.look")
    do(do="change", id="una", fields={"roles": ["game writer"], "ring": "friends"})
    assert p.may(una(), "game.dialogue")
    do(do="mode", mode="compare")
    assert p.mode == COMPARE
    log = [json.loads(x) for x in p.path.with_name(edit.LOG).read_text().splitlines()]
    assert [(x["do"], x["id"], x["by"], x["about"]) for x in log[:2]] == [
        ("add", "una", "olive", ["name", "ways_in"]), ("change", "una", "olive", ["ring", "roles"])]
    assert "+1555" not in p.path.with_name(edit.LOG).read_text()
    assert p.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("what", [
    {"do": "add", "id": "gone", "fields": {}}, {"do": "add", "id": "fran"}, {"do": "add", "id": "typist"}, {"do": "add", "id": "system"},
    {"do": "add", "id": "una", "fields": {"ways_in": {"signal": "+15550000001"}}}, {"do": "add", "id": "una", "fields": {"removed": "2030-01-01"}},
    {"do": "change", "id": "gone", "fields": {"name": "Back"}}, {"do": "change", "id": "fran", "fields": {"owner": True}},
    {"do": "change", "id": "olive", "fields": {"blocked": True}}, {"do": "remove", "id": "olive"}, {"do": "remove", "id": "gone"},
    {"do": "takes_over", "id": "fran"}, {"do": "owner", "id": "pat"}, {"do": "mode", "mode": "maybe"}, {"do": "add", "id": ["x"]}, {},
])
def test_what_is_refused_leaves_the_file_as_it_was(at, what):
    p = at()
    before = p.path.read_bytes()
    with pytest.raises(people.Broken):
        edit.write(p.path, what, seen=edit.digest(before.decode()), by="olive")
    assert p.path.read_bytes() == before and not p.path.with_name(edit.LOG).exists()


def test_a_change_to_a_file_they_have_not_seen(at):
    p = at()
    with pytest.raises(edit.Changed):
        edit.write(p.path, {"do": "mode", "mode": "off"}, seen="another", by="olive")


def test_removing_the_one_who_takes_over(at):
    p = at()
    edit.write(p.path, {"do": "remove", "id": "pat"}, seen=edit.digest(p.path.read_text()), by="olive")
    assert p.record.takes_over == "" and p.record.people["pat"].removed and not p.record.broken


# -- from the old lists ------------------------------------------------------------------------------


def lists(tmp_path):
    mind, console = tmp_path / "mind", tmp_path / "console"
    (mind / "config").mkdir(parents=True)
    console.mkdir()
    (mind / "personae.yml").write_text("agent: {name: Alice}\nuser: {name: Olive}\n")
    (mind / "config/principals.yaml").write_text(json.dumps({"principals": {
        "olive": {"display_name": "Olive", "channels": [{"transport": "signal", "address": "+15550000001"}, {"transport": "cli", "address": "1000"}]},
        "pat": {"display_name": "Pat", "channels": [{"transport": "signal", "address": "+15550000002"}, {"transport": "signal", "address": "group:x"}]},
        "fran": {"display_name": "Fran", "channels": [{"transport": "signal", "address": "+15550000003"}, {"transport": "modern-mud", "address": "Fran"}]},
        "shut": {"allowed": False, "channels": [{"transport": "signal", "address": "+15550000005"}]},
        "typist": {"acts_on_behalf_of": "olive", "channels": [{"transport": "cli", "address": "1001"}]},
        "other-alice": {"channels": [{"transport": "a2a", "address": "http://192.0.2.1/a2a"}]},
    }}))
    (mind / "config/alice.config.json").write_text(json.dumps({"speaking": {
        "cue_runner": {"private_principals": ["olive", "pat", "nobody"]}, "people_rings": {"fran": "friends"},
        "calls": {"enabled": True, "allow": ["olive", "fran"]}}}))
    (mind / "config/a2a-peers.yaml").write_text("peers:\n  other-alice: {token_env: SOME_NAME}\n  third: {token_env: OTHER_NAME}\n")
    (console / "principals.yaml").write_text(json.dumps({"principals": {
        "boss": {"role": "owner", "primary": True}, "pat": {"role": "owner"}, "ghost": {"role": "household"}}}))
    (console / "speakers.json").write_text(json.dumps({"version": 1, "speakers": {"olive": {"display": "Olive"}, "kid": {"display": "Kid"}}}))
    return mind, console


def test_the_file_from_the_old_lists(tmp_path):
    mind, console = lists(tmp_path)
    doc, found = from_lists.from_disk(mind, console)
    rec = record.parse(edit.as_text(doc))
    assert rec.mode == OFF and rec.owner == "olive" and set(rec.people) == {"olive", "pat", "fran", "shut"}
    assert [p for p, x in rec.people.items() if x.home_admin] == ["olive", "pat"] and rec.people["shut"].blocked
    assert rec.people["fran"].roles == ("caller",) and rec.people["fran"].ring == "friends"
    assert rec.ways[("console", "boss")] == ("olive", "") and rec.ways[("a2a", "other-alice")] == ("", "other-alice")
    assert rec.ways[("cli", "1001")] == ("olive", "typist") and ("signal", "group:x") not in rec.ways
    assert {d.kind: d.who for d in found} == {
        "may see the notes, but isn't in the address book": "nobody", "known, but shut out": "shut",
        "a home admin who may not call today": "pat", "writes from the game, and has no role for it yet": "fran",
        "another Alice that isn't in the address book": "third", "the console's first account has another name than the owner": "boss",
        "another role in the console: there can be only one owner": "pat",
        "signs in to the console, but isn't a person in the address book": "ghost", "a voice of somebody who isn't in the address book": "kid"}


def test_the_tool_writes_nothing_and_check_names_nobody(tmp_path):
    mind, console = lists(tmp_path)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    tool = Path(__file__).resolve().parents[1] / "bin/alice-people"

    def run(*args):
        return subprocess.run([str(tool), *args, "--mind", str(mind), "--console", str(console)], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", "PYTHONDONTWRITEBYTECODE": "1"})

    checked, proposed = run("check"), run("propose")
    assert checked.returncode == proposed.returncode == 0, checked.stderr + proposed.stderr
    assert "4 people (2 home admins), 3 agents" in checked.stdout
    assert not [w for w in ("olive", "Olive", "Pat", "Fran", "ghost", "+1555", "SOME_NAME") if w in checked.stdout]
    assert record.parse(proposed.stdout).owner == "olive" and "SOME_NAME" not in proposed.stdout
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


# -- beside the rest ------------------------------------------------------------------------------------


def test_the_rings_are_those_of_the_notes():
    assert [note_fields.checked_ring(r) for r in record.RINGS] == [r.name for r in note_fields.rings()]
    assert note_fields.checked_ring("home admins") == note_fields.checked_ring("parents") == "parents"
    assert note_fields.read({"of": "pat", "ring": "home admins"}).as_dict()["ring"] == "parents"


def test_it_needs_nothing_else_of_the_repo():
    code = ("import importlib.util, sys; p = sys.argv[1]; s = importlib.util.spec_from_file_location('x', p + '/__init__.py', submodule_search_locations=[p]);"
            "m = importlib.util.module_from_spec(s); sys.modules['x'] = m; s.loader.exec_module(m); import x.edit, x.from_lists;"
            "print([n for n in sys.modules if n.split('.')[0] in ('core', 'alice_speaking')])")
    folder = Path(people.__file__).parent
    out = subprocess.run([sys.executable, "-c", code, str(folder)], capture_output=True, text=True, timeout=60, cwd="/")
    assert out.stdout.strip() == "[]", out.stderr
