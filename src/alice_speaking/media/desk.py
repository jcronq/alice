"""Wishes: who may, how many, what is under way, and who hears of it.

Whoever asks is given by code (:mod:`..tools.media`), never by a text. A tool passes a title, a year, a season, an author, or an
id from an earlier answer; an id counts only for the person it was given to. Everything else is the settings'.

What is under way is in one file, written before each step, so that a restart neither forgets a wish nor does it twice. If
that file can't be read, nothing is taken on: without it there would be no limit.

**The book site** is only ever asked by ``alice_mam/mam_fetch.py``, the script the owner has read himself, and only as long as it is
exactly that version (:data:`READ_BY_OWNER`). It runs once for a book, whatever comes of it.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import difflib
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import subprocess
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from .remote import Arr, Host, Refused, Run, Shelf, Unreachable, run
from .settings import CHAT, Settings

log = logging.getLogger(__name__)

#: As in the record of people. Looking a book up belongs to asking for one.
LIBRARY_LOOK, LIBRARY_ADD, BOOKS_ASK = "library.look", "library.add", "books.ask"
FILM, SERIES, BOOK = "film", "series", "book"

#: So many wishes in 24 hours, films, series and books together.
A_DAY = 3
OFFER_S = 24 * 3600.0
#: How often the library is asked whether a film has come.
LOOK_S = 300.0
LATE_S = 24 * 3600.0
WATCH_S = 60 * 24 * 3600.0
#: A book that hasn't landed by then won't.
LAND_S = 3 * 3600.0
#: So long a step is tried again while the media host doesn't answer.
TRY_S = 6 * 3600.0
#: From this hour on the owner gets the day's line.
REPORT_HOUR = 19

#: sha256 of ``alice_mam/mam_fetch.py`` as the owner read it line by line (2026-12-22). Changed only after he has read a new one.
READ_BY_OWNER = "1e2b6574a2534876a3ac9e65fe75cfbbb16dc01f353e609bcd7f2b6b27d6cb4f"
FETCH = pathlib.Path(__file__).resolve().parents[2] / "alice_mam" / "mam_fetch.py"

NOT_ON = "that's not switched on for them. Tell them plainly: that's not switched on for you"
_OPEN = {"adding", "searching", "queued", "fetching", "waiting", "shelving", "sending", "mailing"}
_NUMBER = re.compile(r"\d+|[ivx]+")
_SMALL_WORDS = {"a", "an", "the", "of", "and"}


class No(RuntimeError):
    """Why something wasn't done, in words for the model."""


class Port(Protocol):
    """What the desk needs of its session."""

    def may(self, person: str, permission: str) -> bool: ...
    #: ``person`` "" is the owner, here and in :meth:`say`.
    def name(self, person: str) -> str: ...
    #: False: not now, try again later.
    async def say(self, person: str, text: str, file: Optional[str]) -> bool: ...
    def now(self) -> dt.datetime: ...


@dataclass
class Wish:
    person: str
    kind: str
    title: str
    state: str
    year: int = 0
    author: str = ""
    seasons: list[int] = field(default_factory=list)
    #: Every season there is, so that the others can be left out.
    known: list[int] = field(default_factory=list)
    #: The film's or series' number at its server, or the book's in the library.
    ref: int = 0
    path: str = ""
    #: Files that were there before the download.
    before: list[str] = field(default_factory=list)
    why: str = ""
    at: float = 0.0
    since: float = 0.0
    looked: float = 0.0
    #: What the owner's daily line said of it.
    reported: str = ""
    id: str = field(default_factory=lambda: secrets.token_hex(4))

    def __str__(self) -> str:
        if self.kind == BOOK:
            return f"the book “{self.title}”" + (f" by {self.author}" if self.author else "")
        season = f", season {self.seasons[0]}" if len(self.seasons) == 1 else ""
        return f"{'the series ' if self.kind == SERIES else ''}“{self.title}”" + (f" ({self.year})" if self.year else "") + season

    @property
    def open(self) -> bool:
        return self.state in _OPEN


def clean(value: Any, what: str, most: int = 120) -> str:
    text = " ".join(unicodedata.normalize("NFKC", value).split()) if isinstance(value, str) else ""
    if not text or len(text) > most or any(unicodedata.category(c)[0] == "C" for c in text) or not any(c.isalnum() for c in text):
        raise No(f"{what} is missing, or isn't one")
    return text


def words(text: str) -> list[str]:
    flat = "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)).replace("'", "").replace("’", "")
    got = re.findall(r"\w+", flat.replace("_", " "))
    return [w for w in got if w not in _SMALL_WORDS] or got


def same_book(a: str, b: str) -> bool:
    """Also in another spelling. Numbers tell the volumes of a series apart."""
    x, y = words(a), words(b)
    if [w for w in x if _NUMBER.fullmatch(w)] != [w for w in y if _NUMBER.fullmatch(w)]:
        return False
    return set(x) == set(y) or difflib.SequenceMatcher(None, " ".join(x), " ".join(y)).ratio() >= 0.85


def by_them(author: str, text: str) -> bool:
    """Is their last name in it?"""
    return not author or words(author)[-1] in words(text)


class Desk:
    def __init__(self, settings: Settings, folder: pathlib.Path, port: Port, *, run: Run = run,
                 fetch: Optional[Callable[[str, str], Awaitable[int]]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        host = Host(settings.host, run)
        self._port, self._folder, self._clock = port, folder, clock
        self._path = folder / "wishes.json"
        self._fetch = fetch or fetch_once
        self.parts = [name for name in ("films", "series", "books") if getattr(settings, name)]
        self._arr = {k: Arr(host, s, series=k == SERIES) for k, s in ((FILM, settings.films), (SERIES, settings.series)) if s}
        self._shelf = Shelf(host, settings.books) if settings.books else None
        #: One wish is taken on at a time, so that twenty at once are counted too.
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self.wishes: list[Wish] = []
        self._offers: dict[str, dict[str, Any]] = {}
        #: Books the site was asked for, for good.
        self._asked: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = []
        self._over: dict[str, float] = {}
        self._reported = ""
        self._broken = False
        self._load()

    # -- the file --------------------------------------------------------------------

    def _load(self) -> None:
        try:
            got = json.loads(self._path.read_text())
            self.wishes = [Wish(**w) for w in got["wishes"]]
            self._offers, self._asked, self._messages = got["offers"], got["asked"], got["messages"]
            self._over, self._reported = got["over"], got["reported"]
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.error("the wishes for films and books can't be read (%s): none is taken on until %s is mended", type(exc).__name__, self._path)
            self._broken = True
            return
        for w in self.wishes:
            # Cut off in a step that must not run twice.
            if w.state == "fetching":
                self._to(w, "waiting")
            elif w.state == "mailing":
                self._unsure(w)

    def _save(self) -> None:
        if self._broken:
            raise No("I can't keep track of wishes right now, so none is taken on")
        now = self._clock()
        self._offers = {k: o for k, o in self._offers.items() if now - o["at"] < OFFER_S}
        self.wishes = [w for w in self.wishes if w.open or now - w.since < WATCH_S]
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump({"wishes": [asdict(w) for w in self.wishes], "offers": self._offers, "asked": self._asked,
                       "messages": self._messages, "over": self._over, "reported": self._reported}, f)
        os.replace(tmp, self._path)

    def _to(self, wish: Wish, state: str, why: str = "") -> None:
        wish.state, wish.why, wish.since, wish.looked = state, why, self._clock(), 0.0

    @property
    def _owner(self) -> str:
        return self._port.name("")

    # -- rules -----------------------------------------------------------------------

    def _allowed(self, person: str, permission: str) -> None:
        if not person or not self._port.may(person, permission):
            raise No(NOT_ON)
        if self._broken:
            raise No("I can't keep track of wishes right now, so none is taken on")

    def _offer(self, person: str, **what: Any) -> str:
        for key, o in self._offers.items():
            if o["person"] == person and o["what"] == what:
                o["at"] = self._clock()
                return key
        mine = sorted((k for k, o in self._offers.items() if o["person"] == person), key=lambda k: self._offers[k]["at"])
        for old in mine[:-50]:
            del self._offers[old]
        key = secrets.token_hex(4)
        self._offers[key] = {"person": person, "what": what, "at": self._clock()}
        return key

    def _taken(self, person: str, key: Any, kinds: tuple[str, ...]) -> dict[str, Any]:
        o = self._offers.get(key) if isinstance(key, str) else None
        if o is None or o["person"] != person or o["what"]["kind"] not in kinds or self._clock() - o["at"] > OFFER_S:
            raise No("there is no such id in what was found for them. Look it up first and take the id from there")
        return o["what"]

    def _room(self, person: str) -> None:
        now = self._clock()
        if sum(w.person == person and now - w.at < 24 * 3600 for w in self.wishes) < A_DAY:
            return
        if now - self._over.get(person, 0) > 24 * 3600:
            self._over[person] = now
            self._tell("", f"{self._port.name(person)} has asked for more than {A_DAY} films, series or books in a day. I said no to the rest.")
            self._save()
        raise No(f"that's more than {A_DAY} wishes in 24 hours. Tell them so; {self._owner} has been told")

    def _tell(self, person: str, text: str, file: str = "") -> None:
        self._messages.append({"to": person, "text": text, "file": file, "at": self._clock()})
        self._wake.set()

    # -- films and series --------------------------------------------------------------

    def _server(self, kind: Any) -> Arr:
        if kind not in (FILM, SERIES):
            raise No("kind is film or series")
        if kind not in self._arr:
            raise No("that isn't set up here")
        return self._arr[kind]

    async def find(self, person: str, kind: Any, title: Any, year: Any = None) -> str:
        self._allowed(person, LIBRARY_LOOK)
        arr, title = self._server(kind), clean(title, "the title")
        if year is not None and (type(year) is not int or not 1870 < year < 2200):
            raise No("that isn't a year")
        try:
            found = await arr.look(title)
            if year:
                found = [x for x in found if abs((x.get("year") or 0) - year) <= 1] or found
            out = []
            for x in found[:5]:
                ref, seasons = x["tmdbId" if kind == FILM else "tvdbId"], []
                if kind == SERIES:
                    seasons = [s["seasonNumber"] for s in x.get("seasons") or () if s.get("seasonNumber")]
                name = f"{x['title']} ({x.get('year') or 'no year'})" + (f", {len(seasons)} seasons" if seasons else "")
                if have := await arr.have(ref) if x.get("id") else None:
                    out.append(f"- {name}: {_how(have, kind)}")
                else:
                    key = self._offer(person, kind=kind, title=str(x["title"])[:200], year=x.get("year") or 0, ref=ref, seasons=seasons)
                    out.append(f"- {name}: not in the library. id: {key}")
        except (Unreachable, Refused) as exc:
            raise _away(exc) from None
        self._save()
        return "\n".join(out) or "Nothing found by that title."

    async def add(self, person: str, key: Any, season: Any = None) -> str:
        self._allowed(person, LIBRARY_ADD)
        async with self._lock:
            what = self._taken(person, key, (FILM, SERIES))
            arr, series = self._server(what["kind"]), what["kind"] == SERIES
            if season is not None and (not series or type(season) is not int or season not in what["seasons"]):
                raise No("there is no such season")
            try:
                if have := await arr.have(what["ref"]):
                    return f"Nothing to add: {_how(have, what['kind'])}."
            except (Unreachable, Refused) as exc:
                raise _away(exc) from None
            if any(w.open and w.kind == what["kind"] and w.ref == what["ref"] for w in self.wishes):
                return "Nothing to add: it is being added already."
            if series and any(w.open and w.kind == SERIES and w.person == person for w in self.wishes):
                raise No("one series at a time: the one they asked for before isn't all there yet")
            self._room(person)
            # They may have lost the right while the server was asked.
            self._allowed(person, LIBRARY_ADD)
            now = self._clock()
            wish = Wish(person, what["kind"], what["title"], "adding", year=what["year"], ref=what["ref"], at=now, since=now,
                        seasons=[season] if season is not None else what["seasons"], known=what["seasons"])
            self.wishes.append(wish)
            self._save()
            await self._film(wish)
            self._save()
        if wish.state == "failed":
            raise No(f"the server didn't take it. {self._owner} will see it")
        return f"Taken on: {wish}. They get a message when it is there; that can take from an hour to days, and sometimes there is no copy."

    async def _film(self, w: Wish) -> None:
        """The next step of a film or a series."""
        arr = self._arr.get(w.kind)
        if arr is None:
            return
        now = self._clock()
        if w.state == "adding":
            try:
                if await arr.have(w.ref) is None:
                    if not self._port.may(w.person, LIBRARY_ADD):
                        return self._to(w, "withdrawn")
                    await arr.add(w.title, w.year, w.ref, {n: n in w.seasons for n in w.known} if w.kind == SERIES else None)
                self._to(w, "searching")
                w.looked = now
            except Refused as exc:
                self._to(w, "failed", f"the server refused it ({exc})")
            except Unreachable:
                if now - w.since > TRY_S:
                    self._to(w, "failed", "the server didn't answer")
                    self._tell(w.person, f"I couldn't add {w}: the server didn't answer.")
            return
        if now - w.looked < LOOK_S:
            return
        w.looked = now
        try:
            have = await arr.have(w.ref)
            if have and not w.why and now - w.since > LATE_S:
                # Most often there is no copy, or it hangs: the owner should see it.
                w.why = "still not there after a day" + (f" ({how})" if (how := await arr.loading(have)) else "")
        except (Unreachable, Refused):
            return
        if have is None:
            self._to(w, "taken out")
        elif _there(have, w):
            self._to(w, "there")
            self._tell(w.person, f"{str(w)[0].upper()}{str(w)[1:]} is in the library now.")
        elif now - w.since > WATCH_S:
            self._to(w, "failed", "it never came")
            self._tell(w.person, f"I'm no longer looking out for {w}: no copy came in two months.")

    # -- books -------------------------------------------------------------------------

    def _books(self) -> Shelf:
        if self._shelf is None:
            raise No("that isn't set up here")
        return self._shelf

    async def find_book(self, person: str, title: Any, author: Any) -> str:
        self._allowed(person, BOOKS_ASK)
        shelf, title, author = self._books(), clean(title, "the title"), clean(author, "the author")
        want, out, exact = set(words(title)), [], False
        try:
            for b in await shelf.library():
                if want <= set(words(b["title"])) and by_them(author, b["author"]):
                    exact = exact or want == set(words(b["title"]))
                    out.append(f"- {b['title']} by {b['author']}: in the library. id: " + self._offer(person, kind=BOOK, title=b["title"], author=b["author"], ref=b["id"], path=""))
            if not exact:
                for path in await shelf.files():
                    name = pathlib.PurePosixPath(path)
                    if want <= set(words(name.stem)) and by_them(author, f"{name.parent.name} {name.stem}"):
                        exact = True
                        out.append(f"- the file “{name.stem}”: there already. id: " + self._offer(person, kind=BOOK, title=title, author=author, ref=0, path=path))
        except (Unreachable, Refused) as exc:
            raise _away(exc) from None
        out = out[:5]
        if not exact:
            if self._was_asked(title):
                out.append(f"“{title}” isn't there. It was looked for once and that is all: no other spelling is tried. Only {self._owner} can get it.")
            else:
                key = self._offer(person, kind=BOOK, title=title, author=author, ref=0, path="")
                out.append(f"- “{title}” by {author}: not in the library, but it can be fetched, once and with exactly this title and author. "
                           f"Make sure of the spelling first. id: {key}")
        self._save()
        return "\n".join(out)

    def _was_asked(self, title: str) -> bool:
        return any(same_book(title, x["title"]) for x in self._asked)

    async def send_book(self, person: str, key: Any) -> str:
        self._allowed(person, BOOKS_ASK)
        async with self._lock:
            what, now = self._taken(person, key, (BOOK,)), self._clock()
            books = self._books().books
            if person not in books.readers:
                self._once(person, f"{self._port.name(person)} wants a book, but I don't know where it should go: no reading device of theirs is known.")
                raise No(f"no reading device is known for them, so a book has nowhere to go. {self._owner} has been told")
            new = not what["ref"] and not what["path"]
            for w in self.wishes:
                if w.kind == BOOK and w.person == person and same_book(w.title, what["title"]) and (w.open or w.state == "sent" and now - w.since < 24 * 3600):
                    return "Nothing to do: that book is on its way to them already." if w.open else "Nothing to do: it was sent to them within the last day."
            if new and (self._was_asked(what["title"]) or any(w.open and w.kind == BOOK and same_book(w.title, what["title"]) for w in self.wishes)):
                raise No(f"that book was looked for already. It is done once for each book, and in no other spelling. Only {self._owner} can get it")
            if new and self._stopped.exists():
                raise No(f"only books from the library can be sent at the moment. {self._owner} knows")
            self._room(person)
            self.wishes.append(wish := Wish(person, BOOK, what["title"], "queued", author=what["author"], ref=what["ref"], path=what["path"], at=now, since=now))
            self._save()
        self._wake.set()
        where = "into this chat, as a file" if books.readers[person] == CHAT else "to their own reading device"
        return f"Taken on: {wish}. It goes {where}. They get a message when it is sent" + ("; that can take an hour or two, or it isn't found." if new else ", in a few minutes.")

    def _once(self, person: str, text: str) -> None:
        """To the owner, at most once a day."""
        if self._clock() - self._over.get(f"{person} reader", 0) > 24 * 3600:
            self._over[f"{person} reader"] = self._clock()
            self._tell("", text)
            self._save()

    @property
    def _stopped(self) -> pathlib.Path:
        """While this file is there no new book is fetched. Written when the site no longer takes our sign-in; the owner's to remove."""
        return self._folder / "books-stopped"

    def _failed(self, w: Wish, why: str, them: str = "") -> None:
        self._to(w, "failed", why)
        self._tell(w.person, them or f"I couldn't get {w}. Nothing you can do about it; {self._owner} will see it.")

    def _unsure(self, w: Wish) -> None:
        self._to(w, "unsure", "cut off while it was being sent")
        self._tell(w.person, f"I was interrupted while sending {w}. If it isn't there in an hour, tell me.")

    async def _book(self, w: Wish) -> None:
        """The next step of a book. True to its state on the disk: what must not run twice is noted before."""
        shelf, now = self._shelf, self._clock()
        if shelf is None:
            return
        if not self._port.may(w.person, BOOKS_ASK):
            return self._to(w, "withdrawn")
        try:
            if w.state == "queued":
                if w.ref or w.path:
                    return self._to(w, "sending" if w.ref else "shelving")
                await self._get(w, shelf)
            elif w.state == "waiting":
                if path := await self._landed(w, shelf):
                    w.path, w.before = path, []
                    self._to(w, "shelving")
                elif now - w.since > LAND_S:
                    self._failed(w, "it was ordered, but no such book came")
            elif w.state == "shelving":
                got = await shelf.shelve(w.path)
                # Not new to the library: then it stands there.
                w.ref = got["id"] or next((b["id"] for b in await shelf.library() if same_book(b["title"], w.title) and by_them(w.author, b["author"])), 0)
                self._to(w, "sending") if w.ref else self._failed(w, f"it couldn't be put into the library ({got['why']})")
            elif w.state == "sending":
                await self._send(w, shelf)
        except Unreachable:
            if now - w.since > TRY_S:
                self._failed(w, "the media server didn't answer")

    async def _get(self, w: Wish, shelf: Shelf) -> None:
        if self._stopped.exists() or self._was_asked(w.title):
            return self._failed(w, "no new book is fetched at the moment, or this one was asked for before")
        if hashlib.sha256(FETCH.read_bytes()).hexdigest() != READ_BY_OWNER:
            return self._failed(w, "mam_fetch.py isn't the version you have read, so I don't run it")
        w.before = await shelf.files()
        self._asked.append({"title": w.title, "author": w.author, "at": self._clock()})
        self._to(w, "fetching")
        self._save()
        code = await self._fetch(w.title, w.author)
        if code == 0:
            self._to(w, "waiting")
        elif code == 2:
            self._failed(w, "not found", f"I couldn't find {w}.")
        elif code == 3:
            self._stopped.touch()
            self._failed(w, "our sign-in at the book site isn't taken any more")
            self._tell("", "The book site doesn't take our sign-in any more, so I fetch no new books for others. It needs a new key from you.")
        else:
            self._failed(w, "the script stopped (a limit, or an answer it didn't expect)" if code == 4 else "the script broke off")

    async def _landed(self, w: Wish, shelf: Shelf) -> str:
        new = sorted(set(await shelf.files()) - set(w.before))
        want = set(words(w.title))
        fits = [b for b in await shelf.inside(new) if want <= set(words(b["title"])) and by_them(w.author, f"{b['author']} {b['path']}")]
        return min(fits, key=lambda b: len(words(b["title"])))["path"] if fits else ""

    async def _send(self, w: Wish, shelf: Shelf) -> None:
        user = shelf.books.readers.get(w.person)
        if user is None:
            return self._failed(w, "no reading device of theirs is known")
        chat = user == CHAT
        if not chat:
            self._to(w, "mailing")
            self._save()
        try:
            got = await shelf.out(w.ref, "" if chat else user)
        except Unreachable:
            if chat:
                raise
            return self._unsure(w)
        if not got["ok"]:
            return self._failed(w, {"no address": "their reading device has no address in the library", "too big": "it is too big to send"}.get(
                got["stage"], f"sending it didn't work ({got['stage']} {got.get('why', '')})".replace(" )", ")")))
        self._to(w, "sent")
        if chat:
            folder = self._folder / "files" / w.id
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            file = folder / pathlib.PurePath(got["name"]).name
            file.write_bytes(base64.b64decode(got["book"]))
            self._tell(w.person, f"Here is {w}.", str(file))
        else:
            self._tell(w.person, f"I've sent {w} to your reading device. It should be there in a few minutes.")

    # -- how it stands -------------------------------------------------------------------

    async def status(self, person: str) -> str:
        if not any(self._port.may(person, p) for p in (LIBRARY_LOOK, LIBRARY_ADD, BOOKS_ASK) if person):
            raise No(NOT_ON)
        out = []
        for w in [w for w in self.wishes if w.person == person][-10:]:
            how = _SAID.get(w.state, w.state)
            if w.state == "searching" and w.kind in self._arr:
                try:
                    have = await self._arr[w.kind].have(w.ref)
                    how = have and await self._arr[w.kind].loading(have) or how
                except (Unreachable, Refused, KeyError):
                    how += " (the server doesn't answer right now)"
            out.append(f"- {w}, asked for on {time.strftime('%d %B', time.localtime(w.at))}: {how}")
        return "\n".join(out) or "They have asked for nothing so far."

    # -- the loop ------------------------------------------------------------------------

    async def tick(self) -> None:
        """Everything that is due. One wish that goes wrong stops no other."""
        if self._broken:
            return
        for w in [w for w in self.wishes if w.open]:
            try:
                if w.kind == BOOK:
                    before = ""
                    while w.open and w.state != before:
                        before = w.state
                        await self._book(w)
                        self._save()
                else:
                    async with self._lock:
                        if w.open:
                            await self._film(w)
            except Exception as exc:  # noqa: BLE001
                log.warning("a wish (%s, %s) went wrong: %s", w.kind, w.state, type(exc).__name__)
                if self._clock() - w.since > TRY_S:
                    self._failed(w, "something went wrong")
        self._report()
        self._save()
        for m in list(self._messages):
            try:
                said = await self._port.say(m["to"], m["text"], m["file"] or None)
            except Exception as exc:  # noqa: BLE001
                log.warning("a message about a wish didn't go out: %s", type(exc).__name__)
                said = False
            if said or self._clock() - m["at"] > 3 * 24 * 3600:
                self._messages.remove(m)
                self._save()
                if m["file"]:
                    pathlib.Path(m["file"]).unlink(missing_ok=True)

    def _report(self) -> None:
        """The owner's one line a day: who wished for what, and what became of it."""
        now = self._port.now()
        if now.hour < REPORT_HOUR or self._reported == str(now.date()):
            return
        self._reported = str(now.date())
        parts = []
        for w in self.wishes:
            how = w.why or _SAID.get(w.state, w.state)
            if how != w.reported:
                parts.append(f"{self._port.name(w.person)}: {w}, {how}")
                w.reported = how
        if parts:
            self._tell("", "Wishes: " + "; ".join(parts) + ".")

    async def watch(self, pause: float = 60.0) -> None:
        """For as long as the daemon runs. Never ends by itself."""
        while True:
            self._wake.clear()
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("looking after the wishes failed")
            try:
                await asyncio.wait_for(self._wake.wait(), pause)
                await asyncio.sleep(1)
            except asyncio.TimeoutError:
                pass


_SAID = {
    "adding": "being added", "searching": "being looked for", "there": "in the library", "taken out": "taken out of the library again",
    "queued": "about to start", "fetching": "being fetched", "waiting": "being downloaded", "shelving": "being put into the library",
    "sending": "being sent", "mailing": "being sent", "sent": "sent", "unsure": "probably sent", "failed": "didn't work", "withdrawn": "stopped, not allowed any more",
}


def _away(exc: Exception) -> No:
    log.warning("the media server: %s", exc)
    return No("the media server doesn't answer right now. They can try again later")


def _there(have: dict, w: Wish) -> bool:
    if w.kind == FILM:
        return have.get("hasFile") is True
    stats = [s.get("statistics") or {} for s in have.get("seasons") or () if s.get("seasonNumber") in w.seasons]
    # Of what has been shown so far.
    return any(s.get("episodeCount") for s in stats) and all((s.get("episodeFileCount") or 0) >= (s.get("episodeCount") or 0) for s in stats)


def _how(have: dict, kind: str) -> str:
    if kind == FILM:
        return "in the library" if have.get("hasFile") else "asked for already, but it hasn't come yet"
    parts = []
    for s in have.get("seasons") or ():
        stats = s.get("statistics") or {}
        if s.get("seasonNumber"):
            parts.append(f"season {s['seasonNumber']} {stats.get('episodeFileCount') or 0} of {stats.get('totalEpisodeCount') or 0} episodes")
    return "in the library already (" + ", ".join(parts) + "). More of it can't be added this way"


async def fetch_once(title: str, author: str) -> int:
    """The script the owner has read, as he runs it: one run, unchanged. No shell; ``--`` ends the options.

    It may wait two minutes between its two requests. A restart of the daemon doesn't cut it off in the middle: it has a
    session of its own, and nothing here ends it (asyncio's own processes are killed with the loop)."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "alice_mam.mam_fetch", "--allow-non-freeleech", "--", title, author], cwd=FETCH.parents[1],
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    while proc.poll() is None:
        await asyncio.sleep(1)
    return proc.returncode


__all__ = ["A_DAY", "BOOK", "BOOKS_ASK", "Desk", "FILM", "LIBRARY_ADD", "LIBRARY_LOOK", "NOT_ON", "No", "Port", "READ_BY_OWNER", "SERIES", "Wish",
           "clean", "fetch_once", "same_book", "words"]
