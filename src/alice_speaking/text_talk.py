"""A text conversation for local apps, the daemon's part: she stands behind the quick one.

A program on this machine holds a live conversation in writing between one person and Alice
(``apps/alice-console/backend/text_talk``). There a quick model answers within about a
second. Here every exchange becomes a turn in her normal session, as on a call with the quick
one (:mod:`.call_director`): she knows what was said, looks things up, does things, corrects,
and writes the page the quick one goes by. The first page is asked for when the conversation
opens, before anything was written.

The two share one directory, ``text/`` next to the daemon's state directory:

* ``policy.json``, written here from the settings: where the app's socket is, who may, which
  numbers there are. Without it there are no such conversations.
* ``talk.sock``, where the console tells her what is said, and hears what she wants shown.

Settings (``speaking.text_talk`` in ``alice.config.json``)::

    "text_talk": {"socket": "/run/user/1000/alice-text/text.sock", "allow": ["<principal id>"],
                  "quick": true, "numbers": {"<name>": <a change that matters>}}

Off unless ``socket`` and ``allow`` are set. Whoever opens the socket vouches that it is that
person and nobody else, so every turn is private like one in their direct chat, with the same
rights, and like a private one on a call (:mod:`.call_private`) it leaves no words in a log,
a status or a trace. Of the conversation there remains, besides her session and what she notes from
it as from any message: a line in the turn log that there was one, how long, and how many messages. The code also
refuses to copy it into the console or a soul page, in that turn or a later one (:meth:`TextTalks.refuse`).
Nothing is sent when it is over.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import os
import pathlib
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Optional

from core.config.model_aliases import resolve_model

from . import home_box, note_owner, other_people, signal_outbound, soul
from .call_director import Direction, _rows, _runs
from .call_private import shown_text
from .domain.principals import AddressBook, PrincipalRecord
from .domain.turn_log import new_turn
from .retrieval import cue_query

if TYPE_CHECKING:
    from .calls import Calls

log = logging.getLogger(__name__)

POLICY = "policy.json"
SOCKET = "talk.sock"
KIND = "text"
#: What a job started in such a turn is called.
JOB = "something from a conversation"
#: The console was restarted, or has crashed: so long the conversation can go on.
GRACE_S = 60.0
TRIES = 2
LINE = 1 << 23               # all she wasn't done with is in one
MAX_LINES = 60              # kept for a console that comes back
#: Her own latest lines from the direct chat, for the quick one.
EXAMPLES, EXAMPLE_CHARS, EXAMPLES_CHARS = 14, 400, 5000
MAX_RUNS = 100_000
_REFUSED = (
    "Blocked: this copies words from a private text conversation, and others could see them there. Leave it out."
)


def settings(speaking: dict[str, Any]) -> dict[str, Any]:
    s = (speaking or {}).get("text_talk")
    return s if isinstance(s, dict) else {}


def allowed_people(speaking: dict[str, Any], book: AddressBook) -> list[PrincipalRecord]:
    """Who may. Empty when it is off. By id only: people choose their names themselves."""
    from .calls import may_talk, signal_ids, wall_lets_talk

    s = settings(speaking)
    listed = s.get("allow")
    if not (isinstance(s.get("socket"), str) and s["socket"].strip()):
        return []
    listed = listed if isinstance(listed, (list, tuple)) else ()
    return [r for r in book.all_principals() if wall_lets_talk(speaking, book, r) and may_talk(book, r, "text_talk", r.id in listed) and r.allowed and not r.acts_on_behalf_of and signal_ids(r)]


def quick_model(speaking: dict[str, Any]) -> str:
    from .calls import QUICK_MODEL

    q = settings(speaking).get("quick", True)
    q = QUICK_MODEL if q is True else q
    return resolve_model(q.strip(), where="text_talk.quick") if isinstance(q, str) and q.strip() else ""


def number_steps(speaking: dict[str, Any]) -> dict[str, int]:
    """Name → the change that wakes her."""
    listed = settings(speaking).get("numbers")
    return {n: s for n, s in (listed.items() if isinstance(listed, dict) else ())
            if isinstance(n, str) and n.isprintable() and 0 < len(n) <= 40 and type(s) is int and s > 0}


def her_lines(outbound: Optional[pathlib.Path], turn_log: Optional[pathlib.Path], addresses: Iterable[str],
              name: str) -> list[dict[str, str]]:
    """What she has really written to this person lately, in their direct chat only, and what
    it answered. The newest last."""
    theirs = set(addresses)
    # The turn log names the writer in groups too, so it only adds to what surely went to them alone.
    asked = {str(r["outbound"]).strip(): str(r.get("inbound") or "") for r in _rows(turn_log)
             if r.get("sender_number") in theirs and r.get("outbound")}
    out: list[dict[str, str]] = []
    room = EXAMPLES_CHARS
    seen: set[str] = set()
    for r in reversed(_rows(outbound)):
        text, to = str(r.get("message") or "").strip(), r.get("recipients") or []
        if (r.get("source") != signal_outbound.SPEAKING_SOURCE or r.get("ok") is not True or r.get("group_id")
                or len(to) != 1 or to[0] not in theirs or not 0 < len(text) <= EXAMPLE_CHARS or text.count("\n") > 3
                or text in seen or text == signal_outbound.NOTICE):
            continue
        seen.add(text)
        them = " ".join(asked.get(text, "").split())
        line = {"when": _when(r.get("ts")), "them": them if len(them) <= EXAMPLE_CHARS else "", "you": text}
        room -= sum(map(len, line.values()))
        if room < 0 or len(out) >= EXAMPLES:
            break
        out.append(line)
    return out[::-1]


def _when(ts: Any) -> str:
    try:
        at = dt.datetime.fromisoformat(str(ts)).astimezone()
    except ValueError:
        return ""
    days = (dt.datetime.now().astimezone().date() - at.date()).days
    day = "today" if days == 0 else "yesterday" if days == 1 else f"{at:%A}" if 0 < days < 7 else f"{at:%B %d}"
    return f"{day}, {at:%H:%M}"


@dataclass(eq=False)
class Talk:
    who: PrincipalRecord
    conversation: str
    place: str
    began: float
    run: str = ""
    messages: int = 0
    #: …of those, before the console was restarted.
    earlier: int = 0
    pending: Optional[dict[str, Any]] = None
    queued: bool = False
    tries: int = 0
    #: Lines of the console's that are in a prompt already, and those whose turn is done.
    given: set[int] = field(default_factory=set)
    done: set[int] = field(default_factory=set)
    said: list[tuple[str, str]] = field(default_factory=list)
    running: Optional["TextAnswer"] = None
    #: Nothing is shown any more…
    over: bool = False
    #: …and nothing more comes.
    closed: bool = False
    w: Optional[asyncio.StreamWriter] = None
    waiting: Optional[asyncio.Task] = None

    def send(self, **msg: Any) -> None:
        if self.w is not None:
            with contextlib.suppress(OSError, RuntimeError):
                self.w.write(json.dumps(msg).encode() + b"\n")

    def heard(self, by: str, text: str) -> None:
        self.said = [*self.said, (by, text)][-MAX_LINES:]


@dataclass(frozen=True, eq=False)
class TextTurn:
    """She is to look at what is new in this conversation."""

    talk: Talk = field(repr=False)


class TextAnswer(Direction):
    """What she writes in such a turn. For the rest of the daemon it is like a private one on
    a call: no words in logs, the same refusals."""

    max_page = 3000

    def __init__(self, talk: Talk, turn: dict[str, Any], owed: bool, lines: set[int], keep: Any) -> None:
        super().__init__(owed=owed, private=set, bridge=pathlib.Path(), chat_log=None, at="", mode=KIND)
        self.talk, self.n, self.kind, self.lines = talk, int(turn["n"]), str(turn["kind"]), lines
        self._run = talk.run
        self.private = self.may_be_private = True
        self.keep = keep
        #: The model or the connection to it broke.
        self.broke = False

    @property
    def current(self) -> bool:
        """Is it still the console that asked for this turn?"""
        return self.talk.run == self._run

    @property
    def wrote(self) -> list[str]:
        """What she has passed on."""
        return [what for _kind, what in self._passed]

    async def open(self) -> None:
        pass

    def _send(self, **msg: Any) -> None:
        if "end" in msg or self.talk.over:
            return
        if self.current:
            self.talk.send(n=self.n, **msg)
        elif "say" in msg:                     # a new one: what she found out is still worth showing
            self.talk.send(n=0, **msg)

    def _speak(self, text: str, *, now: bool = False) -> None:
        # Nobody has asked for anything when it opens, and an aside is only for her to know.
        if self.kind not in ("open", "aside") and not self.talk.over:
            self.talk.heard("big", text)
            self._send(say=text)

    async def on_result(self, summary: Any) -> None:
        self.broke = getattr(summary, "is_error", False) is True


class TextTalks:
    """An event source of the daemon's: hands out the turns and runs them."""

    name = "text-talk"
    event_type = TextTurn

    def __init__(self, *, folder: pathlib.Path, speaking: dict[str, Any], book: AddressBook, calls: "Calls",
                 turn_log: Optional[pathlib.Path] = None, outbound: Optional[pathlib.Path] = None) -> None:
        self._folder, self._speaking, self._book, self._calls = folder, speaking, book, calls
        self._turn_log, self._outbound = turn_log, outbound
        self._ctx: Any = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._changed = asyncio.Event()
        #: Person and conversation; with the console's run too if a newer one has that name.
        self._talks: dict[tuple[str, ...], Talk] = {}
        #: Runs of words from such conversations. In memory only.
        self._words: dict[str, None] = {}

    # -- who may ----------------------------------------------------------------

    def write_policy(self) -> None:
        """Tell the console. An installation that never had this gets no file and no directory."""
        from .calls import spoken_name

        path = self._folder / POLICY
        people = allowed_people(self._speaking, self._book)
        self._changed.set()
        if not people and not path.exists():
            return
        doc = {} if not people else {
            "socket": settings(self._speaking)["socket"].strip(), "quick": quick_model(self._speaking),
            "numbers": number_steps(self._speaking), "people": [{"id": r.id, "name": spoken_name(r)} for r in people]}
        tmp = path.with_suffix(".tmp")
        try:
            self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump(doc, fh)
            os.replace(tmp, path)
        except OSError as e:
            log.error("text: couldn't write %s (%s)", POLICY, type(e).__name__)

    def _may(self, person: Any) -> Optional[PrincipalRecord]:
        return next((r for r in allowed_people(self._speaking, self._book) if r.id == person), None)

    # -- the console's line -----------------------------------------------------

    def producer(self, ctx: Any) -> asyncio.Task:
        self._ctx = ctx
        return asyncio.create_task(self._run(), name="text-talk-produce")

    async def _run(self) -> None:
        try:
            while True:
                self._changed.clear()
                on = bool(allowed_people(self._speaking, self._book))
                try:
                    if on and self._server is None:
                        await self._listen()
                    elif not on:
                        self._close()
                except OSError as e:
                    log.error("text: no %s (%s)", SOCKET, type(e).__name__)
                for talk in list(self._talks.values()):
                    if self._may(talk.who.id) is None:
                        talk.send(over=True)
                        self._over(talk)
                await self._changed.wait()
        finally:
            self._close()

    async def _listen(self) -> None:
        path = self._folder / SOCKET
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._serve, str(path), limit=LINE)
        path.chmod(0o600)

    def _close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
            for talk in self._talks.values():     # the console calls again when somebody is there
                if talk.w is not None:
                    talk.w.close()

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        talk = None
        try:
            hello = json.loads(await asyncio.wait_for(r.readline(), 5))
            who = self._may(hello["person"])
            if who is None:
                w.write(b'{"ok": false}\n')
                return
            talk = self._open(who, hello, w)
            while line := await r.readline():
                await self._take(talk, json.loads(line))
        except Exception as e:  # noqa: BLE001 — its text may have words in it
            log.info("text: the console's line broke (%s)", type(e).__name__)
        finally:
            w.close()
            if talk is not None and talk.w is w:
                talk.w = None
                if not talk.closed:
                    talk.waiting = asyncio.create_task(self._wait_for_it(talk))

    def _open(self, who: PrincipalRecord, hello: dict[str, Any], w: asyncio.StreamWriter) -> Talk:
        from .calls import signal_ids, spoken_name

        key: tuple[str, ...] = (who.id, str(hello["conversation"]))
        run, over = str(hello.get("run")), hello.get("over") is True
        talk = self._talks.get((*key, run)) or self._talks.get(key)
        so_far: list[tuple[str, str]] = []
        if talk is not None and (talk.run == run or not (talk.over or over)):
            if talk.waiting is not None:
                talk.waiting.cancel()
            if talk.run != run:                # a new console, which counts its lines from the beginning
                so_far, talk.run, talk.pending, talk.earlier = talk.said, run, None, talk.messages
                talk.given, talk.done = set(), set()
            if talk.w is not None and talk.w is not w:
                talk.w.close()
        else:
            if talk is not None and over:      # the last words of an earlier one: the one that is on stays
                key = (*key, run)
            elif talk is not None:
                self._talks[(*key, talk.run)] = talk
            talk = self._talks[key] = Talk(who, key[1], str(hello.get("place") or ""), float(hello["began"]), run,
                                          messages=int(hello.get("messages") or 0))
            self._ctx.events.emit("text_talk", state="open", person=who.id)
        talk.w = w
        talk.over |= over
        talk.send(ok=True, so_far=so_far, lines=[] if over else her_lines(
            self._outbound, self._turn_log, signal_ids(who), spoken_name(who)))
        return talk

    async def _wait_for_it(self, talk: Talk) -> None:
        await asyncio.sleep(GRACE_S)
        if talk.w is None:
            self._over(talk)

    async def _take(self, talk: Talk, m: dict[str, Any]) -> None:
        op, running = m.get("op"), talk.running
        if op == "turn":
            before = talk.pending
            known = talk.given | {row["i"] for row in (before or {}).get("lines", ())}
            for row in m["lines"]:
                if row["i"] not in known:
                    self._remember(row["text"])
                    if row["by"] in ("them", "quick"):
                        talk.heard(row["by"], str(row["text"]))
            talk.messages = max(talk.messages, talk.earlier + int(m.get("messages") or 0))
            talk.pending, talk.tries = m, 0
            if running is not None and running.kind in ("numbers", "aside") and m["kind"] == "said":
                running.stopped.set()          # what he writes comes first
            await self._queue(talk)
        elif op == "stop" and running is not None and running.lines & set(m["lines"]):
            running.stopped.set()
        elif op == "over":
            talk.over = True
        elif op == "end":
            self._over(talk)

    async def _queue(self, talk: Talk) -> None:
        if not talk.queued:
            talk.queued = True
            await self._ctx._queue.put(TextTurn(talk))

    def _over(self, talk: Talk) -> None:
        """All that stays is that there was one."""
        from .calls import signal_ids

        talk.over = True
        if talk.closed:
            return
        talk.closed = True
        self._talks = {k: t for k, t in self._talks.items() if t is not talk}
        minutes = max(1, round((time.time() - talk.began) / 60))
        if talk.messages:
            try:
                self._ctx.turns.append(new_turn(
                    sender_number=signal_ids(talk.who)[0], sender_name=talk.who.display_name,
                    inbound=f"(a text conversation, {minutes} min, {talk.messages} message{'s' * (talk.messages != 1)})"))
            except OSError as e:               # the daemon would end with its source
                log.error("text: nothing in the turn log (%s)", type(e).__name__)
        self._ctx.events.emit("text_talk", state="over", person=talk.who.id, minutes=minutes, messages=talk.messages)
        if talk.waiting is not None and talk.waiting is not asyncio.current_task():
            talk.waiting.cancel()

    # -- her turn ---------------------------------------------------------------

    async def handle(self, ctx: Any, event: TextTurn) -> None:
        talk = event.talk
        talk.queued = False
        turn, talk.pending = talk.pending, None
        if turn is None:
            return
        lines = [row for row in turn["lines"] if row["i"] not in talk.given]
        owed = [str(words) for i, words in turn["owed"] if i not in talk.done]
        if self._may(talk.who.id) is None or (turn["kind"] in ("said", "over") and not lines and not owed):
            talk.send(done=turn["n"], ok=True)
            return
        a = TextAnswer(talk, turn, bool(owed) and not talk.over, {row["i"] for row in lines}, self._calls.private.keep)
        talk.given |= a.lines
        talk.running = a
        error = ""
        try:
            await self._write(ctx, talk, turn, lines, owed, a)
        except Exception as e:  # noqa: BLE001 — its text may have words in it
            error = type(e).__name__
            log.warning("text: a turn failed (%s)", error)
        finally:
            talk.running = None
        if not a.current:                      # another console counts its lines from the beginning
            return
        failed = bool(error) or (a.broke and not a.stopped.is_set())
        if a.stopped.is_set() or failed:
            talk.given -= a.lines
        else:
            talk.done |= a.lines
        if failed and talk.pending is None and talk.tries + 1 < TRIES:
            talk.pending, talk.tries = turn, talk.tries + 1
            await self._queue(talk)
        else:
            talk.send(done=turn["n"], ok=not failed and not a.stopped.is_set(), **({"stopped": True} if a.stopped.is_set() else {}))

    async def _write(self, ctx: Any, talk: Talk, turn: dict[str, Any], lines: list[dict[str, Any]], owed: list[str],
                     a: TextAnswer) -> None:
        from prompts import load as load_prompt

        from .calls import signal_ids, spoken_name

        calls, name, address = self._calls, spoken_name(talk.who), signal_ids(talk.who)[0]
        his = "\n".join(str(row["text"]) for row in lines if row["by"] == "them")
        for row in lines:
            calls.private.keep(row["text"], theirs=row["by"] in ("them", "aside"))
        thread = f"text:{talk.conversation}"
        prompt = load_prompt(
            "speaking.turn.text", name=name, recipient=talk.who.id, place=talk.place, kind=turn["kind"], over=talk.over,
            transcript="\n".join(_line(row, name) for row in lines), owed=owed, unanswered=any(row.get("unanswered") for row in lines),
            numbers=", ".join(f"{n} {v} ({t})" for n, v, t in turn["numbers"]), page=turn["page"],
            wants_page=bool(quick_model(self._speaking)) and not talk.over, left_behind=calls.left_behind(thread))
        # Looked up as in their direct chat. Nothing was written yet: she may search all the same.
        query = cue_query.for_message(ctx, transport="signal", native_id=address, text=his or "-")
        if query is not None and not his:
            query = dataclasses.replace(query, text="")
        turn_id = uuid.uuid4().hex[:12]
        calls.expect(turn_id, f"text:{talk.run}:{talk.conversation}:{turn['n']}", speaking_to=("signal", address))
        note_owner.expect(ctx, turn_id, note_owner.of_person(talk.who.id, "alone"))
        now = {"_current_turn_kind": KIND, "_current_reply_channel": None, "_current_turn_replied": False,
               "_activity_origin": None, "_current_principal_display_name": talk.who.display_name}
        before = {k: getattr(ctx, k, None) for k in now}
        for k, v in now.items():
            setattr(ctx, k, v)
        calls.answering(a)
        failed = True
        try:
            await ctx._run_turn(
                prompt, turn_id=turn_id, outbound_recipient=None, voice_mode=KIND, on_call=a,
                **({"cue_query": query} if query is not None else {}),
                **soul.kwargs(ctx, soul.for_message, ctx, transport="signal", native_id=address),
                **other_people.kwargs(other_people.for_message(ctx, transport="signal", native_id=address)),
                # The program on this machine says who it is, so it is only likely.
                **home_box.kwargs(ctx, home_box.for_person, talk.who.id, "calls"))
            failed = a.broke
        finally:
            for k, v in before.items():
                setattr(ctx, k, v)
            calls.answered(a, thread, failed=failed)
            for what in a.wrote:
                self._remember(what)

    # -- nothing of it where others see it ----------------------------------------------

    def _remember(self, text: Any) -> None:
        self._words.update(dict.fromkeys(_runs(str(text or ""))))
        for old in list(self._words)[:max(0, len(self._words) - MAX_RUNS)]:
            del self._words[old]

    def refuse(self, tool: str, given: Any, **where: Any) -> str:
        """Why this tool call may not go ahead, in whatever turn, or ""."""
        if not self._words or not (text := shown_text(tool, given, **where)):
            return ""
        return _REFUSED if not self._words.keys().isdisjoint(_runs(text)) else ""


def _line(row: dict[str, Any], name: str) -> str:
    text = str(row["text"])
    if row["by"] == "them":
        return f"  {name}: {text}" + ("  [the quick part had no answer]" if row.get("unanswered") else "")
    if row["by"] == "aside":
        return f"  (from the app, for you to know: {text})"
    if row["by"] == "big" and row.get("shown", True):
        return f"  you (by itself, because nothing had come of it): {text}"
    if row["by"] == "big":
        return f'  (you wanted to say this, and it wasn\'t shown any more: "{text}")'
    return (f"  you (quick part): {text}" + (f"  [{name} wrote on before the rest of it]" if row.get("cut") else "")
            + ("  [promised]" if row.get("owed") else ""))
