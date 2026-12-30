"""What there is at the hatch. Each step is one thing with one permission, takes plain values, and says in a line what came of it.

Settings, beside the switch (``speaking.home_admin_hatch``): programs of this household for the calendar and the lists. They run outside of
the box, as the daemon. What somebody wrote reaches them as one argument of its own, never as an option and never through a shell.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Optional

import httpx

from ..internal.cozyhem import cozyhem_auth_headers
from .hatch import Grant

if TYPE_CHECKING:
    from .gate import HomeBox

SETTINGS = "home_admin_hatch"
MOST_TEXT, MOST_ANSWER, HOUSE_S, PROGRAM_S = 4000, 20_000, 20.0, 100.0
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class No(Exception):
    """Why it wasn't done, for whoever asked."""


@dataclass(frozen=True)
class Step:
    name: str
    permission: str
    about: str
    do: Callable[["Call"], Awaitable[str]]
    needed: tuple[str, ...] = ()
    more: tuple[str, ...] = ()
    #: Is it there at all? By settings, or by whose turn it is.
    there: Callable[["HomeBox", Grant], bool] = lambda box, grant: True


@dataclass
class Call:
    box: "HomeBox"
    grant: Grant
    args: Mapping[str, str]

    def text(self, name: str, most: int = MOST_TEXT) -> str:
        got = self.args.get(name, "").strip()
        if len(got) > most:
            raise No(f"{name} is too long")
        return got

    def plain(self, name: str) -> str:
        """For a program: one line that can't be taken for an option."""
        got = " ".join(self.text(name, 300).split())
        if not got or got.startswith("-") or not got.isprintable():
            raise No(f"{name} can't be used like that")
        return got

    def id(self, name: str) -> str:
        got = self.text(name).lower().replace(" ", "_")
        if not _NAME.fullmatch(got):
            raise No(f"{name} is a short name, as the list gives it")
        return got

    def number(self, name: str, low: float, high: float) -> Optional[float]:
        if not (raw := self.text(name, 20)):
            return None
        try:
            got = float(raw.rstrip("%°CF "))
        except ValueError:
            got = float("nan")
        if not low <= got <= high:
            raise No(f"{name} has to be a number from {low:g} to {high:g}")
        return got


# -- the house --------------------------------------------------------------------


def _house(box: "HomeBox") -> str:
    return re.sub(r"/events/?$", "", getattr(box.daemon.cfg, "cozyhem_events_url", "") or "")


async def _ask_house(c: Call, method: str, path: str, body: Any = None) -> Any:
    try:
        async with box_client() as client:
            got = await client.request(method, _house(c.box) + path, json=body, headers=cozyhem_auth_headers())
    except httpx.HTTPError as exc:
        raise No(f"the house doesn't answer ({type(exc).__name__}); it isn't known whether anything has changed" if method != "GET" else "the house doesn't answer") from None
    if got.status_code == 404:
        raise No("there is nothing by that name")
    if got.status_code >= 400:
        why = ""
        with contextlib.suppress(Exception):
            why = str(got.json().get("detail") or "")[:200]
        raise No(f"the house said no ({got.status_code}) {why}".strip())
    return got.json() if got.content else {}


def box_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HOUSE_S, follow_redirects=False, trust_env=False)


async def _lights(c: Call) -> str:
    rows = await _ask_house(c, "GET", "/lights")
    rows = rows.values() if isinstance(rows, dict) else rows
    return "\n".join(f"{r['name']}: {'on' if r.get('on') else 'off'}, {r.get('brightness')} %" for r in rows if isinstance(r, dict) and r.get("name")) or "No lights."


async def _light(c: Call) -> str:
    name, state = c.id("name"), c.text("state").lower()
    level, warmth = c.number("brightness", 1, 100), c.number("warmth", 1000, 10000)
    if state not in ("on", "off", "toggle"):
        raise No("state is on, off or toggle")
    await _ask_house(c, "POST", f"/lights/{name}/{state}")
    if state != "off":
        if level is not None:
            await _ask_house(c, "POST", f"/lights/{name}/brightness", {"value": int(level)})
        if warmth is not None:
            await _ask_house(c, "POST", f"/lights/{name}/ct", {"value": int(warmth)})
    return f"{name}: {state}" + (f", {level:g} %" if level is not None and state != "off" else "")


async def _heating(c: Call) -> str:
    got = await _ask_house(c, "GET", "/climate/")
    keep = ("id", "name", "power", "mode", "setpoint_c", "current_temp_c", "temperature_c", "room_temp_c", "fan")
    return "\n".join(json.dumps({k: d[k] for k in keep if d.get(k) is not None}, ensure_ascii=False) for d in got.get("devices", ())) or "No heating."


async def _heat(c: Call) -> str:
    name, done = c.id("device"), []
    low, high = (50, 90) if (unit := c.text("unit").lower() or "f")[0] == "f" else (10, 32)
    power, mode, degrees = c.text("power").lower(), c.text("mode").lower(), c.number("degrees", low, high)
    if power not in ("", "on", "off") or mode and not re.fullmatch(r"[a-z_]{2,20}", mode) or unit[0] not in "fc":
        raise No("power is on or off, mode one word like heat, unit F or C")
    if power:
        await _ask_house(c, "POST", f"/climate/{name}/power", {"on": power == "on"})
        done.append(power)
    if mode:
        await _ask_house(c, "POST", f"/climate/{name}/mode", {"mode": mode})
        done.append(mode)
    if degrees is not None:
        await _ask_house(c, "POST", f"/climate/{name}/setpoint", {"setpoint_c": round((degrees - 32) / 1.8 if unit[0] == "f" else degrees, 1)})
        done.append(f"{degrees:g} °{unit[0].upper()}")
    if not done:
        raise No("say what to change: --degrees, --mode or --power")
    return f"{name}: {', '.join(done)}. It can take 40 seconds until the device says so itself."


# -- the household's own programs ---------------------------------------------------


def _program(box: "HomeBox", *where: str) -> Optional[list[str]]:
    got: Any = (box.daemon.cfg.speaking or {}).get(SETTINGS)
    for key in where:
        got = got.get(key) if isinstance(got, dict) else None
    return got if isinstance(got, list) and got and all(isinstance(x, str) and x for x in got) and os.path.isabs(got[0]) else None


async def _run(c: Call, program: Optional[list[str]], *words: str) -> str:
    if program is None:
        raise No("that isn't set up here")
    proc = await asyncio.create_subprocess_exec(
        *program, *words, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, cwd="/", start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROGRAM_S)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, 9)
        raise No("it took too long; it isn't known whether it was done") from None
    if proc.returncode:
        raise No(f"the program for it failed ({proc.returncode})")
    return out.decode("utf-8", "replace").strip()[:MOST_ANSWER] or "Done."


async def _calendar(c: Call) -> str:
    return await _run(c, _program(c.box, "calendar"), "upcoming", str(int(c.number("how-many", 1, 50) or 10)))


async def _calendar_add(c: Call) -> str:
    start, long = c.text("start", 40), c.text("duration", 20)
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", start) or not re.fullmatch(r"(?:\d+h)?(?:\d+m)?", long) or not long:
        raise No("start is like 2030-05-17T18:30, duration like 1h30m")
    return await _run(c, _program(c.box, "calendar"), "add", start, long, c.plain("title"))


def _lists(box: "HomeBox") -> dict[str, Any]:
    got = ((box.daemon.cfg.speaking or {}).get(SETTINGS) or {}).get("lists")
    return {k: v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _list(what: str) -> Callable[[Call], Awaitable[str]]:
    async def do(c: Call) -> str:
        name = c.id("list")
        if name not in _lists(c.box):
            raise No(f"the lists are: {', '.join(_lists(c.box)) or 'none'}")
        program = _program(c.box, "lists", name, what)
        return await _run(c, program, *([] if what == "look" else [c.plain("item")]))
    return do


# -- reminders, notes, jobs, the owner ------------------------------------------------


def when(raw: str, now: Optional[dt.datetime] = None) -> float:
    """``2030-05-17T18:30`` in local time, or from now on: ``20m``, ``2h``, ``1h30m``, ``3d``."""
    now = now or dt.datetime.now().astimezone()
    if m := re.fullmatch(r"(?:in\s*)?(?:(\d{1,3})d)?\s*(?:(\d{1,3})h)?\s*(?:(\d{1,4})m(?:in)?)?", raw.strip().lower()):
        if any(m.groups()):
            return (now + dt.timedelta(days=int(m[1] or 0), hours=int(m[2] or 0), minutes=int(m[3] or 0))).timestamp()
    try:
        at = dt.datetime.fromisoformat(raw.strip()).astimezone()
    except ValueError:
        raise No("at is like 2030-05-17T18:30, or from now on: 20m, 2h, 3d") from None
    if at < now - dt.timedelta(minutes=1) or at > now + dt.timedelta(days=800):
        raise No("that time is over, or too far away")
    return at.timestamp()


async def _remind(c: Call) -> str:
    every = c.text("every").lower()
    if every not in ("", "day", "week"):
        raise No("every is day or week")
    if not (text := c.text("text")):
        raise No("what should they be reminded of?")
    if len(c.box.reminders.of(c.grant.whose.person)) >= 100:
        raise No("they have a hundred reminders already")
    r = c.box.reminders.add(c.grant.whose, text, when(c.text("at")), every=every)
    return f"{r.id}: {dt.datetime.fromtimestamp(r.at).strftime('%A, %B %-d, %-I:%M %p')}" + (f", every {every}" if every else "")


async def _reminders(c: Call) -> str:
    return "\n".join(f"{r.id}: {dt.datetime.fromtimestamp(r.at).isoformat(timespec='minutes')} {f'(every {r.every}) ' if r.every else ''}{r.text}"
                     for r in c.box.reminders.of(c.grant.whose.person)) or "None."


async def _reminder_drop(c: Call) -> str:
    if not c.box.reminders.drop(c.grant.whose.person, c.text("id", 40)):
        raise No("they have no reminder by that id")
    return "Dropped."


def _note(tag: str) -> Callable[[Call], Awaitable[str]]:
    async def do(c: Call) -> str:
        if not (text := c.text("text")):
            raise No("what was it?")
        return await c.box.note(c.grant, tag, text)
    return do


async def _stop_job(c: Call) -> str:
    return c.box.stop_job(c.grant.whose, c.text("handle", 40))


async def _answer(c: Call) -> str:
    if not (text := c.text("text")):
        raise No("there is no text")
    return await c.box.answer(c.grant, text, [f for f in c.text("file").split("\n") if f])


async def _ask_owner(c: Call) -> str:
    title, text = " ".join(c.text("title", 120).split()), c.text("text")
    if not title or not text:
        raise No("a short title, and what exactly should be done")
    return await c.box.ask_owner(c.grant, title, text)


# -- films, series and books: the desk of another piece of work (:mod:`..media`), if it is there ------


def _desk(box: "HomeBox", _grant: Grant) -> bool:
    return getattr(box.daemon, "media", None) is not None


def _media(what: Callable[[Any, str, Call], Awaitable[str]]) -> Callable[[Call], Awaitable[str]]:
    async def do(c: Call) -> str:
        try:
            return await what(c.box.daemon.media, c.grant.whose.person, c)
        except Exception as exc:
            if type(exc).__name__ == "No":                    # the desk's own
                raise No(str(exc)) from None
            raise
    return do


def _whole(c: Call, name: str) -> Optional[int]:
    got = c.number(name, 0, 9999)
    return None if got is None else int(got)


STEPS: dict[str, Step] = {s.name: s for s in (
    Step("lights", "home.look", "the lights and how they are", _lights, there=lambda b, g: bool(_house(b))),
    Step("light", "home.change", "a light or a room: on, off or toggle; brightness in percent, warmth in kelvin", _light, ("name", "state"), ("brightness", "warmth"),
         there=lambda b, g: bool(_house(b))),
    Step("heating", "home.look", "the heating and cooling devices and how they are", _heating, there=lambda b, g: bool(_house(b))),
    Step("heat", "home.change", "change a device from `heating`", _heat, ("device",), ("degrees", "unit", "mode", "power"), there=lambda b, g: bool(_house(b))),
    Step("calendar", "calendar.look", "what is coming up", _calendar, (), ("how-many",), there=lambda b, g: _program(b, "calendar") is not None),
    Step("calendar-add", "calendar.change", "start like 2030-05-17T18:30, duration like 1h30m", _calendar_add, ("start", "duration", "title"),
         there=lambda b, g: _program(b, "calendar") is not None),
    Step("list", "lists.look", "what is on a list", _list("look"), ("list",), there=lambda b, g: any("look" in v for v in _lists(b).values())),
    Step("list-add", "lists.change", "put one thing on a list", _list("add"), ("list", "item"), there=lambda b, g: bool(_lists(b))),
    Step("list-remove", "lists.change", "take one thing off a list", _list("remove"), ("list", "item"),
         there=lambda b, g: any("remove" in v for v in _lists(b).values())),
    Step("reminder", "reminders.change", "at like 2030-05-17T18:30 or 20m, 2h; you get a turn of theirs then", _remind, ("at", "text"), ("every",)),
    Step("reminders", "reminders.change", "theirs, with ids", _reminders),
    Step("reminder-drop", "reminders.change", "take one back", _reminder_drop, ("id",)),
    Step("meal", "health.add", "note what they ate, in their words, with amounts", _note("meal"), ("text",)),
    Step("workout", "health.add", "note what they did, set by set", _note("workout"), ("text",)),
    Step("film", "library.look", "look a film or series up; kind is film or series", _media(lambda d, who, c: d.find(who, c.text("kind"), c.text("title"), _whole(c, "year"))),
         ("kind", "title"), ("year",), there=_desk),
    Step("film-add", "library.add", "add one by the id from `film`", _media(lambda d, who, c: d.add(who, c.text("id"), _whole(c, "season"))), ("id",), ("season",), there=_desk),
    Step("book", "books.ask", "look a book up", _media(lambda d, who, c: d.find_book(who, c.text("title"), c.text("author"))), ("title", "author"), there=_desk),
    Step("book-send", "books.ask", "send them one by the id from `book`", _media(lambda d, who, c: d.send_book(who, c.text("id"))), ("id",), there=_desk),
    Step("stop-job", "jobs.start", "end a job of theirs", _stop_job, ("handle",)),
    Step("answer", "chat.talk", "answer in their console chat, where this turn came from; --file as often as there are files", _answer, ("text",), ("file",),
         there=lambda b, g: bool(g.whose.thread) and not g.job),
    Step("ask-owner", "server.ask", "for the server or the code: the owner sees these exact words, and his yes starts it", _ask_owner, ("title", "text")),
)}


__all__ = ["Call", "No", "SETTINGS", "STEPS", "Step", "when"]
