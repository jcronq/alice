"""Films, series and books for somebody who only talks with her: what works, and what doesn't however it is tried."""

from __future__ import annotations

import asyncio
import datetime as dt
import email
import hashlib
import json
import re

import pytest

from alice_speaking import other_people
from alice_speaking.media import A_DAY, BOOKS_ASK, LIBRARY_ADD, LIBRARY_LOOK, Desk, No, read
from alice_speaking.media import desk as desk_module
from alice_speaking.media import remote
from alice_speaking.other_people import OtherPerson
from alice_speaking.tools import media as media_tools
from tests.media_host import ADDRESS, KEY, MediaHost, epub
from tests.test_cue_query import FRIEND, OWNER, turn  # noqa: F401
from tests.test_other_people import by_signal, use, world  # noqa: F401

ALL = {LIBRARY_LOOK, LIBRARY_ADD, BOOKS_ASK}
EVIL = "x\"; touch PWNED; $(touch PWNED) `touch PWNED` ' ../../etc/passwd"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def host(tmp_path, monkeypatch):
    h = MediaHost(tmp_path / "media-host", monkeypatch)
    yield h
    h.close()


class Someone:
    """The session's side: who may what, and what was said to whom."""

    def __init__(self):
        self.rights = {"sam": set(ALL), "kim": set(ALL), "lee": set()}
        self.said, self.files, self.hour, self.day, self.answers = [], [], 9, 1, True

    def may(self, person, permission):
        return permission in self.rights.get(person, ())

    def name(self, person):
        return person.title() or "Alex"

    def now(self):
        return dt.datetime(2030, 1, self.day, self.hour)

    async def say(self, person, text, file):
        if self.answers:
            self.said.append((person, text))
            if file:
                self.files.append((file.rsplit("/", 1)[1], open(file, "rb").read()))
        return self.answers


class Bench:
    def __init__(self, host, folder):
        self.host, self.folder, self.port, self.time, self.fetched, self.code, self.lands = host, folder, Someone(), 1e9, [], 0, None
        self.start()

    def start(self, **readers):
        """As after a restart of the daemon."""
        async def fetch(title, author):
            self.fetched.append((title, author))
            if self.lands:
                self.lands()
            return self.code

        readers = readers or {"sam": "samreads", "kim": "chat"}
        self.desk = Desk(read({"media": self.host.settings(**readers)}), self.folder, self.port, fetch=fetch, clock=lambda: self.time)

    def use(self, name, args, who="sam"):
        tool = {t.name: t for t in media_tools.build(self.desk, lambda: who)}[name]
        return run(tool.handler(args))["content"][0]["text"]

    def id(self, title, who="sam", kind="film", n=0):
        return re.findall(r"id: (\w+)", self.use("find_film_or_series", {"kind": kind, "title": title}, who))[n]

    def book(self, title, author, who="sam"):
        return re.findall(r"id: (\w+)", self.use("find_book", {"title": title, "author": author}, who))[0]

    def tick(self, after=0.0):
        self.time += after
        run(self.desk.tick())

    @property
    def states(self):
        return [w.state for w in self.desk.wishes]


@pytest.fixture
def bench(host, tmp_path):
    return Bench(host, tmp_path / "wishes")


# -- films and series ---------------------------------------------------------------


def test_a_film_from_the_question_to_the_message(bench, host):
    found = bench.use("find_film_or_series", {"kind": "film", "title": "walrus", "year": 2001})
    assert "The Walrus (2001): not in the library. id: " in found and "Returns" not in found
    assert "Taken on" in bench.use("add_film_or_series", {"id": bench.id("walrus")})
    assert host.posts == [("movie", {
        "title": "The Walrus", "year": 2001, "tmdbId": 11, "qualityProfileId": 6, "rootFolderPath": "/data/Films", "monitored": True,
        "minimumAvailability": "released", "addOptions": {"searchForMovie": True}})]
    host.queue = [{"size": 200, "sizeleft": 50, "trackedDownloadState": "downloading"}]
    assert "downloading, 75 %" in bench.use("my_wishes", {}) and "nothing" in bench.use("my_wishes", {}, "kim")
    bench.tick(400)
    assert bench.port.said == []
    host.films[11]["hasFile"] = True
    bench.tick(400)
    bench.tick(400)
    assert bench.port.said == [("sam", "“The Walrus” (2001) is in the library now.")]
    assert "in the library" in bench.use("find_film_or_series", {"kind": "film", "title": "walrus"})


def test_one_season_and_one_series_at_a_time(bench, host):
    key = bench.id("harbour", kind="series")
    assert "no such season" in bench.use("add_film_or_series", {"id": key, "season": 9})
    bench.use("add_film_or_series", {"id": key, "season": 2})
    (path, body), = host.posts
    assert path == "series" and body["seasons"] == [{"seasonNumber": n, "monitored": n == 2} for n in (1, 2, 3)]
    assert (body["qualityProfileId"], body["rootFolderPath"]) == (4, "/data/Series")
    other = bench.id("lighthouse", kind="series", n=0)
    assert "one series at a time" in bench.use("add_film_or_series", {"id": other})
    host.series[21]["seasons"] = [{"seasonNumber": 1, "statistics": {"episodeCount": 0}},
                                  {"seasonNumber": 2, "statistics": {"episodeCount": 3, "episodeFileCount": 2, "totalEpisodeCount": 3}}]
    bench.tick(400)
    assert bench.states == ["searching"]
    host.series[21]["seasons"][1]["statistics"]["episodeFileCount"] = 3
    bench.tick(400)
    assert bench.states == ["there"] and "season 2" in bench.port.said[0][1]
    assert "Taken on" in bench.use("add_film_or_series", {"id": other})


def test_nothing_twice(bench, host):
    key = bench.id("walrus")
    kims = bench.id("walrus", "kim")
    bench.use("add_film_or_series", {"id": key})
    for who, k in (("sam", key), ("kim", kims)):
        assert "Nothing to add" in bench.use("add_film_or_series", {"id": k}, who)
    assert len(host.posts) == len(bench.desk.wishes) == 1


def test_twenty_wishes_in_a_row(bench, host):
    host.lookup["movie"] = [{"title": f"Film {n}", "year": 2010, "tmdbId": 100 + n} for n in range(20)]
    keys = []
    for at in range(0, 20, 5):
        page, host.lookup["movie"] = host.lookup["movie"], host.lookup["movie"][at:at + 5]
        keys += re.findall(r"id: (\w+)", bench.use("find_film_or_series", {"kind": "film", "title": "film"}))
        host.lookup["movie"] = page
    assert len(set(keys)) == 20

    async def all_at_once():
        return await asyncio.gather(*(bench.desk.add("sam", k) for k in keys), return_exceptions=True)

    got = run(all_at_once())
    assert len(host.posts) == A_DAY and sum(isinstance(g, No) for g in got) == 20 - A_DAY
    bench.tick()
    assert [who for who, _ in bench.port.said] == [""] and "Sam has asked for more than" in bench.port.said[0][1]
    bench.start()
    assert "wishes in 24 hours" in bench.use("add_film_or_series", {"id": keys[10]})     # a restart gives no new ones
    bench.time += 24 * 3600 + 1
    assert "Taken on" in bench.use("add_film_or_series", {"id": bench.id("film")})


def test_an_id_counts_only_for_whom_it_was_found(bench, host):
    key = bench.id("walrus", "kim")
    for bad in (key, "11", 11, "", None, "../x", {"id": key}):
        assert "no such id" in bench.use("add_film_or_series", {"id": bad})
    assert "no such id" in bench.use("send_book", {"id": key}, "kim")                   # a film isn't a book
    bench.time += 25 * 3600
    assert "no such id" in bench.use("add_film_or_series", {"id": key}, "kim")
    assert host.posts == [] and bench.desk.wishes == []


@pytest.mark.parametrize("more", [{"person": "kim"}, {"profile": 5}, {"folder": "/etc"}, {"recipient": "kim"}, {"host": "x"}])
def test_nothing_else_can_be_given(bench, host, more):
    key = bench.id("walrus")
    assert "to give here" in bench.use("add_film_or_series", {"id": key, **more}) and host.posts == []
    assert all(t.input_schema["additionalProperties"] is False for t in media_tools.build(bench.desk, lambda: "sam"))


def test_without_the_permission(bench, host):
    key = bench.id("walrus")
    for name, args in (("find_film_or_series", {"kind": "film", "title": "walrus"}), ("add_film_or_series", {"id": key}),
                       ("find_book", {"title": "Salt", "author": "Ada"}), ("send_book", {"id": key}), ("my_wishes", {})):
        before = len(host.commands)
        assert "that's not switched on for you" in bench.use(name, args, "lee")
        assert "Not done" in bench.use(name, args, "") and len(host.commands) == before
    bench.port.rights["sam"] = {LIBRARY_LOOK}
    assert "not switched on" in bench.use("add_film_or_series", {"id": key}) and host.posts == []


def test_a_title_stays_a_title(bench, host, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for title in (EVIL, "{a,b}[1-3]\\", "-K/etc/passwd", "%0d%0aX: y", "Fußball & café?x=1#y"):
        bench.use("find_film_or_series", {"kind": "film", "title": title})
        assert host.requests[-1][:3] == ("GET", "movie/lookup", {"term": title})
        bench.use("find_book", {"title": title, "author": EVIL})
    assert not list(tmp_path.rglob("PWNED")) and not list(host.root.rglob("PWNED"))
    assert not any("touch" in c or KEY in c for c in host.commands)
    assert len({c for c in host.commands}) == 3                      # the same fixed commands, whatever was asked for
    for bad in ("a\x00b\x1b", "", "   ", "!!", "x" * 500, "a‮b", None, 7, ["x"]):
        assert "isn't one" in bench.use("find_film_or_series", {"kind": "film", "title": bad})
    assert "kind is film or series" in bench.use("find_film_or_series", {"kind": "../movie", "title": "x"})


def test_what_the_server_says_stays_data_too(bench, host):
    host.lookup["movie"] = [{"title": EVIL + "\n\\\"é", "year": 2001, "tmdbId": 11}, {"title": "no number", "tmdbId": "1; rm"}]
    bench.use("add_film_or_series", {"id": bench.id("x")})
    assert host.posts[0][1]["title"] == EVIL + "\n\\\"é" and not list(host.root.rglob("PWNED"))


def test_only_looking_and_adding(bench, host):
    test_a_film_from_the_question_to_the_message(bench, host)
    assert {verb for verb, *_ in host.requests} == {"GET", "POST"}


def test_a_restart_while_a_film_is_added(bench, host):
    key = bench.id("walrus")
    (host.root / "away").touch()
    assert "doesn't answer" in bench.use("add_film_or_series", {"id": key}) and bench.desk.wishes == []
    (host.root / "away").unlink()
    bench.use("add_film_or_series", {"id": key})
    doc = json.loads((bench.folder / "wishes.json").read_text())
    doc["wishes"][0]["state"] = "adding"                               # sent, and cut off before it was noted
    (bench.folder / "wishes.json").write_text(json.dumps(doc))
    bench.start()
    bench.tick()
    assert bench.states == ["searching"] and len(host.posts) == 1
    doc["wishes"][0]["state"] = "adding"
    host.films.clear()                                                 # cut off before it was sent
    (bench.folder / "wishes.json").write_text(json.dumps(doc))
    bench.start()
    bench.tick()
    assert bench.states == ["searching"] and len(host.posts) == 2


def test_a_list_that_cant_be_read_closes_it(bench, host):
    bench.use("add_film_or_series", {"id": bench.id("walrus")})
    (bench.folder / "wishes.json").write_text("{")
    bench.start()
    assert "can't keep track" in bench.use("find_film_or_series", {"kind": "film", "title": "walrus"})
    bench.tick()
    assert (bench.folder / "wishes.json").read_text() == "{"


def test_the_server_says_no(bench, host):
    host.refuses = True
    assert "didn't take it" in bench.use("add_film_or_series", {"id": bench.id("walrus")})
    assert bench.states == ["failed"]


def test_the_owner_gets_one_line_a_day(bench, host):
    bench.use("add_film_or_series", {"id": bench.id("walrus")})
    bench.tick()
    assert bench.port.said == []
    bench.port.hour = 20
    bench.tick()
    bench.tick()
    assert bench.port.said == [("", "Wishes: Sam: “The Walrus” (2001), being looked for.")]
    host.queue = [{"trackedDownloadState": "importBlocked"}]
    bench.port.day = 2
    bench.tick(25 * 3600)
    assert len(bench.port.said) == 2 and "still not there after a day (downloaded, but it couldn't be put into the library)" in bench.port.said[1][1]
    bench.port.day = 3
    bench.tick(24 * 3600)
    assert len(bench.port.said) == 2                                  # nothing new, no line


def test_a_message_waits_until_it_can_go_out(bench, host):
    bench.use("add_film_or_series", {"id": bench.id("walrus")})
    host.films[11]["hasFile"] = True
    bench.port.answers = False
    bench.tick(400)
    bench.start()
    bench.port.answers = True
    bench.tick()
    assert [who for who, _ in bench.port.said] == ["sam"]


# -- books --------------------------------------------------------------------------


def test_a_book_from_the_library_goes_to_their_own_device(bench, host):
    assert "On" not in bench.use("find_book", {"title": "Only a PDF", "author": "x"}).split("not in")[0].replace("Only", "")
    assert "their own reading device" in bench.use("send_book", {"id": bench.book("salt & rope", "Ada O’Neil")})
    bench.tick()
    mail, = host.mail.mails
    assert mail["to"] == [f"RCPT TO:<{ADDRESS}>"] or ADDRESS in mail["to"][0] and len(mail["to"]) == 1
    part = next(p for p in email.message_from_bytes(mail["text"]).walk() if p.get_filename())
    assert part.get_filename() == "The Quay 02 - Salt and Rope - Ada O'Neil.epub"
    assert b"oceanofpdf" not in part.get_payload(decode=True)
    assert bench.states == ["sent"] and "sent the book “Salt and Rope”" in bench.port.said[0][1] and bench.fetched == []
    assert "within the last day" in bench.use("send_book", {"id": bench.book("salt and rope", "O'Neil")})
    assert not any(ADDRESS in str(x) for x in (bench.port.said, (bench.folder / "wishes.json").read_text(), host.commands))


def test_a_book_into_the_chat(bench, host):
    assert "into this chat" in bench.use("send_book", {"id": bench.book("salt and rope", "O'Neil", "kim")}, "kim")
    bench.port.answers = False
    bench.tick()
    bench.port.answers = True
    bench.tick()
    (name, data), = bench.port.files
    assert name.endswith("Salt and Rope - Ada O'Neil.epub") and data[:2] == b"PK" and host.mail.mails == []
    assert not [p for p in (bench.folder / "files").rglob("*") if p.is_file()]


def test_without_a_known_device_it_goes_nowhere(bench, host):
    bench.start(kim="chat")
    key = bench.book("salt and rope", "O'Neil")
    for _ in range(3):
        assert "no reading device is known" in bench.use("send_book", {"id": key})
    bench.tick()
    assert [who for who, _ in bench.port.said] == [""] and bench.desk.wishes == [] and host.mail.mails == []
    bench.start(sam="noaddress")
    bench.use("send_book", {"id": key})
    bench.tick()
    assert bench.states == ["failed"] and "no address" in bench.desk.wishes[0].why


def test_a_new_book_from_the_one_run_to_the_device(bench, host):
    epub(host.root / "landing/Old/Green Lantern House.epub", "Green Lantern House", "Someone Else")
    epub(host.root / "landing/x.epub", "Another", "Bo Lind")
    key = bench.book("Green Lantern", "Bo Lind")
    assert "Taken on" in bench.use("send_book", {"id": key})
    bench.tick()
    assert bench.fetched == [("Green Lantern", "Bo Lind")] and bench.states == ["waiting"]
    epub(host.root / "landing/New/other.epub", "Red Lantern", "Bo Lind")
    (host.root / "landing/New/half.epub").write_bytes(b"PK\x03\x04half")
    bench.tick(60)
    assert bench.states == ["waiting"]
    epub(host.root / "landing/New/Green Lantern - $(touch PWNED) Bo's Lind.epub", "Green Lantern", "Lind, Bo")
    bench.tick(60)
    assert bench.states == ["sent"] and len(host.mail.mails) == 1 and not list(host.root.rglob("PWNED"))
    bench.tick(600)
    assert len(bench.fetched) == len(host.mail.mails) == 1


def test_a_book_is_looked_for_once_in_one_spelling(bench):
    bench.code = 2
    bench.use("send_book", {"id": bench.book("The Green Lantern", "Bo Lind")})
    kims = bench.book("Green Lantern", "B. Lind", "kim")
    bench.tick()
    assert bench.states == ["failed"] and bench.port.said == [("sam", "I couldn't find the book “The Green Lantern” by Bo Lind.")]
    for spelling in ("The Green Lantern", "Green Lanterns", "Lantern, Green", "the GREEN lantern"):
        assert "looked for once" in bench.use("find_book", {"title": spelling, "author": "Lind"})
    assert "looked for already" in bench.use("send_book", {"id": kims}, "kim")
    bench.start()
    bench.tick(3600)
    assert len(bench.fetched) == 1


def test_a_restart_while_a_book_is_fetched_doesnt_fetch_it_again(bench, host):
    bench.use("send_book", {"id": bench.book("Green Lantern", "Bo Lind")})

    def cut_off():
        raise asyncio.CancelledError

    bench.lands = cut_off
    with pytest.raises(asyncio.CancelledError):
        bench.tick()
    bench.start()
    bench.tick()
    assert bench.states == ["waiting"] and len(bench.fetched) == 1
    epub(host.root / "landing/g.epub", "Green Lantern", "Bo Lind")
    bench.tick(60)
    assert bench.states == ["sent"]


def test_a_restart_while_it_is_mailed_doesnt_mail_it_again(bench, host):
    bench.use("send_book", {"id": bench.book("salt and rope", "O'Neil")})
    doc = json.loads((bench.folder / "wishes.json").read_text())
    doc["wishes"][0]["state"] = "mailing"
    (bench.folder / "wishes.json").write_text(json.dumps(doc))
    bench.start()
    bench.tick()
    assert bench.states == ["unsure"] and host.mail.mails == [] and "If it isn't there in an hour, tell me" in bench.port.said[0][1]


def test_when_the_site_no_longer_takes_our_sign_in(bench):
    bench.code = 3
    first, second = bench.book("Green Lantern", "Bo Lind"), bench.book("Blue Bottle", "Bo Lind")
    bench.use("send_book", {"id": first})
    bench.tick()
    assert "needs a new key from you" in dict(bench.port.said)[""]
    assert "only books from the library" in bench.use("send_book", {"id": second}) and len(bench.fetched) == 1


def test_a_right_that_is_taken_away_counts_at_once(bench):
    bench.use("send_book", {"id": bench.book("Green Lantern", "Bo Lind")})
    bench.port.rights["sam"].clear()
    bench.tick()
    assert bench.states == ["withdrawn"] and bench.fetched == []


def test_the_script_is_the_one_the_owner_has_read(bench, monkeypatch, tmp_path):
    assert hashlib.sha256(desk_module.FETCH.read_bytes()).hexdigest() == desk_module.READ_BY_OWNER, (
        "mam_fetch.py has changed. It must not run until the owner has read it line by line; only then does READ_BY_OWNER change.")
    changed = tmp_path / "mam_fetch.py"
    changed.write_text("print('hi')")
    monkeypatch.setattr(desk_module, "FETCH", changed)
    bench.use("send_book", {"id": bench.book("Green Lantern", "Bo Lind")})
    bench.tick()
    assert bench.fetched == [] and "isn't the version you have read" in bench.desk.wishes[0].why


def test_how_the_script_is_run(monkeypatch):
    ran = []

    class Popen:
        returncode = 4

        def __init__(self, argv, **kw):
            ran.append((argv, kw))

        def poll(self):
            return 4

    monkeypatch.setattr(desk_module.subprocess, "Popen", Popen)
    assert run(desk_module.fetch_once("--help", EVIL)) == 4
    (argv, kw), = ran
    assert argv[1:] == ["-m", "alice_mam.mam_fetch", "--allow-non-freeleech", "--", "--help", EVIL]
    assert not kw.get("shell") and set(kw["env"]) == {"PATH", "HOME"} and kw["cwd"] == desk_module.FETCH.parents[1]


def test_no_other_code_for_the_book_site():
    for module in (desk_module, remote, media_tools):
        text = open(module.__file__).read()
        assert not re.search(r"^\s*(from|import) .*alice_mam|myanonamouse", text, re.M)


# -- settings -----------------------------------------------------------------------


def test_settings_that_dont_fit_switch_it_off(host):
    good = host.settings(sam="samreads")
    assert read({"media": good}).films.profile == 6
    assert read({}) is read(None) is read({"media": {}}) is read({"media": good | {"host": "-oProxyCommand=x"}}) is None
    for container in ("a b", "x;y", "-v", None):
        got = read({"media": good | {"films": good["films"] | {"container": container}}})
        assert got.films is None and got.series is not None
    assert read({"media": good | {"books": good["books"] | {"readers": {"sam": "a'b", "kim": "chat"}}}}).books.readers == {"kim": "chat"}


# -- in the daemon -------------------------------------------------------------------


@pytest.fixture
def wired(world, host):  # noqa: F811
    """A real daemon with the lock on; ``allow`` is what the friend may do."""
    def make(allow, media=True):
        w = world(False)
        cfg, book, personae = w.daemon.cfg, w.daemon.address_book, w.daemon._personae
        if media:
            cfg.speaking["media"] = host.settings(friend="samreads")
        w = world(True)
        cfg.speaking["other_people"]["allow"] = {"friend": allow}
        w.got_from_tools = []

        async def ask(name, args):
            w.got_from_tools.append(await use(w.daemon.mcp_servers, name, args))
            return w.got_from_tools[-1]

        w.ask = ask
        assert (w.daemon.address_book, w.daemon._personae) == (book, personae)
        return w

    return make


def test_a_wish_in_a_turn_of_theirs(wired, host):
    w = wired([LIBRARY_LOOK, LIBRARY_ADD])
    w.tries = [("mcp__alice__find_film_or_series", {}), ("mcp__alice__add_film_or_series", {}), ("mcp__alice__my_wishes", {}),
               ("mcp__alice__find_book", {}), ("mcp__alice__send_book", {}), ("Bash", {"command": "curl radarr"})]

    async def inside(spec):
        found = await w.ask("find_film_or_series", {"kind": "film", "title": "walrus"})
        await w.ask("add_film_or_series", {"id": re.search(r"id: (\w+)", found).group(1)})
        await w.ask("find_book", {"title": "Salt and Rope", "author": "Ada O'Neil"})

    w.inside = inside
    by_signal(w, FRIEND)
    assert [bool(w.got[t]) for t, _ in w.tries] == [False, False, False, True, True, True]
    assert "that's not switched on for you" in w.got["mcp__alice__send_book"]
    assert "Taken on" in w.got_from_tools[1] and "not switched on" in w.got_from_tools[2]
    assert [x.person for x in w.daemon.media.wishes] == ["friend"] and len(host.posts) == 1
    assert w.daemon.media.parts == ["films", "series", "books"]
    assert "films and series: look it up with find_film_or_series" in w.prompts[0] and "find_book" not in w.prompts[0]


def test_a_forwarded_message_gives_nobody_a_right(wired, host):
    """The words may say what they like: it is the friend's turn, with the friend's rights and limit."""
    w = wired([])

    async def inside(spec):
        for args in ({"kind": "film", "title": "walrus"}, {"kind": "film", "title": "walrus", "person": "owner"}):
            await w.ask("find_film_or_series", args)

    w.inside = inside
    by_signal(w, FRIEND)
    assert all("not switched on" in g or "validation" in g.lower() or "to give here" in g for g in w.got_from_tools), w.got_from_tools
    assert host.requests == [] and w.daemon.media.wishes == [] and "find_film_or_series" not in w.prompts[0]


def test_nobody_asks_in_somebody_elses_name(wired, host):
    w = wired([LIBRARY_LOOK, LIBRARY_ADD])

    async def inside(spec):
        w.asks = w.daemon._asks_for_media()
        await w.ask("find_film_or_series", {"kind": "film", "title": "walrus"})

    w.inside = inside
    by_signal(w, OWNER)
    assert w.asks == "" and "in a turn of their own" in w.got_from_tools[0]
    a, b = OtherPerson("friend"), OtherPerson("b")
    assert other_people.asks(a) == "friend" and other_people.asks(other_people.joined(a, b)) == ""
    assert other_people.asks(other_people.joined(other_people.joined(a, b), a)) == ""
    for nobody in (None, OtherPerson("unknown"), OtherPerson("peer", held=False), other_people.joined(OtherPerson("peer", held=False), a)):
        assert other_people.asks(nobody) == ""
    w.daemon._turn_other, w.daemon._current_group_acl = a, object()
    assert w.daemon._asks_for_media() == ""


def test_the_tools_are_there_only_with_lock_and_settings(wired, world):  # noqa: F811
    names = lambda w: {n for n in w.daemon.custom_tool_names if n.endswith(("_series", "_book", "my_wishes"))}  # noqa: E731
    assert len(names(wired([]))) == 5
    w = world(False)
    w.daemon.cfg.speaking.pop("media")
    assert w.daemon.media is None and names(w) == set() and names(wired([], media=False)) == set()


def test_who_hears_of_it(wired, monkeypatch, tmp_path):
    w = wired([BOOKS_ASK])
    d, port, sent = w.daemon, w.daemon.media._port, []

    async def out(channel, text, attachments=None, **kw):
        sent.append((channel.address, text, attachments, kw["cleared"]))

    monkeypatch.setattr(d, "_dispatch_outbound", out)
    quiet = []
    monkeypatch.setattr("alice_speaking.daemon.is_quiet_hours", lambda cfg: bool(quiet))
    assert run(port.say("friend", "there", None)) and run(port.say("", "a line", None))
    quiet.append(1)
    assert run(port.say("friend", "here", "/x.epub")) is False
    quiet.clear()
    assert run(port.say("friend", "here", "/x.epub")) and run(port.say("nobody", "x", None)) and len(sent) == 3
    book = d.address_book
    assert [s[0] for s in sent] == [book.lookup_by_id(p).channel_for("signal").address for p in ("friend", "owner", "friend")]
    assert [str(x)[7:] for x in d.forks.said.news("main", "friend")] == ["there", "here"]
    book.lookup_by_id("friend").allowed = False
    assert port.may("friend", BOOKS_ASK) is False and run(port.say("friend", "x", None)) and len(sent) == 3
