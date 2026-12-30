"""What somebody has told goes further out, because they say so themselves ("that may go to friends").

The ring of a passage, a page or a note otherwise only moves inwards (``docs/components/passages.md``). The model can ask for
more, and code decides:

1. **Who asks.** The turn has to have begun with a message that a home admin typed, alone with her. Not a group, a guest, a
   call, a timer, a job, a copy of her session or another agent (:meth:`MovingOut._asker`).
2. **Whether it is theirs.** They told it; or nobody did, and they are the owner. If several told it, each of them has to ask.
   If it can't be told who did, nobody can.
3. **That it is the right one.** Code shows them the exact words and the new ring, on Signal. Nothing has moved by then. It moves with
   their 👍 on that message, or their *yes* to it, which code reads as well: no model stands between what they saw and what happens.
   If a word of it has changed meanwhile, nothing happens.

There only with ``memory_worker.mark_passages``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

from alice_thinking import filing, vault_lock
from core import note_fields, passages
from core.note_fields import NoteFields, SYSTEM, checked_ring, innermost, rings, who_decides
from core.people import ON as PEOPLE_ON
from core.people import SURE

from . import other_people
from .outbound_privacy import rules
from .signal_group import owner_principal_id
from .wall.handover import THUMB, YES, Sealed
from .wall.route import ADMIN, speaking_as

if TYPE_CHECKING:
    from .daemon import SpeakingDaemon

log = logging.getLogger(__name__)

#: So long a yes counts, also the first of two.
KEEP_S = 7 * 86400.0
#: More can't be read in a message. A longer page goes passage by passage.
MAX_TEXT = 12_000
#: Fewer words than this could stand anywhere.
MIN_WORDS = 3
_WHAT = {"passage": "this passage", "page": "this page", "note": "this note"}


class CantMove(RuntimeError):
    """Why nothing moves, for her."""


@dataclass
class Found:
    #: "passage", "page" (all of it that has no mark) or "note" (not filed yet).
    what: str
    path: pathlib.Path
    #: The page's title. A passage may stand on a page whose title isn't for whoever told it: then "".
    title: str
    text: str
    fields: NoteFields
    #: :func:`core.passages.key` or ``page_key``: these words with this mark, and nothing else.
    key: str


@dataclass
class Waiting:
    path: str
    what: str
    key: str
    ring: str
    #: Who has seen it, and the Signal timestamps of what they saw.
    shown: dict[str, list[int]] = field(default_factory=dict)
    yes: list[str] = field(default_factory=list)
    at: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class MovingOut:
    def __init__(self, daemon: "SpeakingDaemon") -> None:
        self._d = daemon
        self._mind = pathlib.Path(daemon.cfg.mind_dir)
        folder = pathlib.Path(daemon.cfg.state_dir) / "moving-out"
        self._file = Sealed(folder / "waiting.json", folder / "seal")
        self._all: Optional[list[Waiting]] = None
        self._lock = asyncio.Lock()
        self._news: list[str] = []

    # -- what waits for a yes -------------------------------------------------------

    @property
    def waiting(self) -> list[Waiting]:
        if self._all is None:
            self._all = []
            try:
                self._all = [Waiting(**row) for row in json.loads(self._file.read() or "[]")]
            except Exception as exc:  # noqa: BLE001 — then nothing of it moves
                log.error("what waited to be moved out is dropped: %s", type(exc).__name__)
        self._all = [w for w in self._all if time.time() - w.at < KEEP_S]
        return self._all

    def _save(self) -> None:
        self._file.write(json.dumps([asdict(w) for w in self.waiting], ensure_ascii=False))

    def newest_for(self, address: str) -> int:
        """When this person was last shown something that waits. A bare "yes" means whatever came last."""
        person = self._home_admin(address) if self.waiting else ""
        return max((t for w in self.waiting for t in w.shown.get(person, ())), default=0) if person else 0

    # -- who ----------------------------------------------------------------------------

    def _owner(self) -> str:
        user = getattr(getattr(self._d, "_personae", None), "user", None)
        return owner_principal_id(self._d.address_book, getattr(user, "name", "")) or ""

    def _home_admin(self, address: str) -> str:
        """Id of the home admin who writes from this Signal address, else ""."""
        book, people = self._d.address_book, getattr(self._d.address_book, "people", None)
        record = book.lookup_by_native("signal", address)
        if record is None or record.acts_on_behalf_of or not self._owner():
            return ""
        if people is not None and people.mode == PEOPLE_ON:
            who = people.person_of("signal", address)
            if who.id != record.id or who.as_agent or who.blocked or who.sure != SURE:
                return ""
        return record.id if other_people.for_message(self._d, transport="signal", native_id=address) is None else ""

    def _address(self, person: str) -> str:
        """Where this home admin reads Signal. "": they aren't one, or have none."""
        record = self._d.address_book.lookup_by_id(person)
        channel = record.channel_for("signal") if record is not None else None
        return channel.address if channel is not None and self._home_admin(channel.address) == person else ""

    def _asker(self, daemon: Any) -> tuple[str, str]:
        """Who says so in the running turn, and where they read Signal. By code alone."""
        calls = getattr(daemon, "_calls", None)
        if (getattr(daemon, "_fork", None) is not None or daemon._turn_group is not None or daemon._current_group_acl is not None
                or daemon._turn_other is not None or calls is not None and calls.wordless_turn
                or daemon._current_turn_kind not in ("signal", "surface")):
            person = ""
        else:
            person = daemon.noted.asks()
        address = self._address(person) if person and tuple(daemon._readers()) == (person,) else ""
        if not address:
            raise CantMove("only somebody of the house can have that done, by typing it to you themselves, alone with you (Signal or the app). "
                           "Not out of a group, a call, a timer or a job")
        return person, address

    # -- what ------------------------------------------------------------------------------

    def _file_called(self, name: str) -> tuple[pathlib.Path, bool]:
        """Exactly one page of the vault, or one note that waits to be filed."""
        name = name.strip().strip("[]").removesuffix(".md").removeprefix("cortex-memory/").removeprefix("inner/notes/")
        parts = pathlib.PurePosixPath(name).parts
        if not parts or any(p.startswith(".") or p == "/" for p in parts):
            raise CantMove("name the page, as its file is called")
        vault, inbox = (self._mind / "cortex-memory").resolve(), (self._mind / "inner" / "notes").resolve()
        hits = [(p, False) for p in vault.rglob("*.md") if p.stem == parts[-1] and not any(x.startswith(".") for x in p.relative_to(vault).parts)
                and p.relative_to(vault).with_suffix("").parts[-len(parts):] == parts]
        hits += [(p, True) for p in inbox.glob("*.md") if (p.stem,) == parts]
        if len(hits) != 1:
            raise CantMove(f"{len(hits) or 'no'} pages are called {name!r}" + (". Give the folder too" if hits else ""))
        path, loose = hits[0]
        if path.is_symlink() or not path.resolve().is_relative_to(inbox if loose else vault):
            raise CantMove("that isn't a page of the vault")
        if "dailies" in path.parts:
            raise CantMove("a line of a daily stays as it is. Move the page or the note it came from")
        return path, loose

    def _find(self, page: str, words: str) -> Found:
        path, loose = self._file_called(page)
        text = path.read_text(encoding="utf-8")
        title = passages.title_of(text) or path.stem
        fields = passages.page_fields(text) or NoteFields()
        if loose or not words.strip():
            if loose and words.strip():
                raise CantMove("that note isn't on a page yet, so it only goes as a whole. Leave `words` out")
            shown = text.split("\n---\n", 1)[-1].strip() if loose else passages.unmarked(text)
            return Found("note" if loose else "page", path, title, shown, fields, passages.whole_key(text) if loose else passages.page_key(text))
        looked = " ".join(words.split())
        hits = [p for p in passages.read(text) if looked in (whole := " ".join(p.text.split())) and (len(looked.split()) >= MIN_WORDS or looked == whole)]
        if len(hits) != 1:
            raise CantMove("those words don't stand in one passage of that page. Read it, and quote it word for word" if not hits else
                           f"those words stand in {len(hits)} passages. Quote more")
        if not hits[0].marked:
            raise CantMove("those words have no mark of their own: they go only with the whole page. Leave `words` out for that")
        if hits[0].broken or hits[0].fields is None:
            raise CantMove("the mark of that passage can't be read, so nobody can tell whose it is")
        if fields.personal and not set(hits[0].fields.of) <= set(fields.of):
            title = ""
        return Found("passage", path, title, hits[0].text, hits[0].fields, passages.key(hits[0]))

    def _needed(self, found: Found) -> frozenset[str]:
        needed = who_decides(found.fields, self._owner())
        if not needed:
            raise CantMove("it can't be told who told it, so nobody can let it out. They can tell you again, and you note it with the new ring")
        if gone := sorted(p for p in needed if not self._address(p)):
            raise CantMove(f"{' and '.join(gone)} told it, too, and isn't of the house or has no Signal, so can't say yes here")
        return needed

    # -- the tool --------------------------------------------------------------------------

    async def ask(self, daemon: Any, page: str, words: str, ring: str) -> str:
        """``daemon``: whose turn is running. What it returns is for her."""
        try:
            person, address = self._asker(daemon)
            new = checked_ring(ring)
            if not new:
                raise CantMove(f"there is no ring {ring!r}, only: {', '.join(r.name for r in rings())}")
            found = await asyncio.to_thread(self._find, page, words)
            now = found.fields.effective_ring
            if innermost(now, new) == new:
                raise CantMove(f"it is in {now}, and {new} isn't further out. Inwards needs nobody's yes: change the ring in the file")
            if person not in (needed := self._needed(found)):
                raise CantMove("they didn't tell that. Only " + " and ".join(sorted(needed)) + " can let it out")
            if len(found.text) > MAX_TEXT or not found.text:
                raise CantMove("it is too long to be shown in a message. Move single passages" if found.text else "there is nothing in it")
            if new != "home" and innermost("home", new) == "home" and (what := rules.find(f"{found.title}\n{found.text}")):
                raise CantMove(f"there is something in it that never goes out ({what})")
            if self._d.signal_transport is None:
                raise CantMove("it needs their yes on Signal, and Signal isn't there")
        except CantMove as exc:
            return f"Not moved: {exc}."
        except (OSError, UnicodeDecodeError):
            return "Not moved: the page can't be read."
        async with self._lock:
            with speaking_as(ADMIN):
                stamps = await self._d.signal_transport.send_notice(address, _shown(found, new, needed - {person}))
            if not stamps:
                return "Not moved: it couldn't be shown to them. Try once more."
            rel = str(found.path.relative_to(self._mind.resolve()))
            w = next((w for w in self.waiting if (w.path, w.key, w.ring) == (rel, found.key, new)), None)
            if w is None:
                w = Waiting(rel, found.what, found.key, new)
                self._all = [*self.waiting, w]
            w.shown[person] = [*w.shown.get(person, ()), *stamps]
            self._save()
        daemon._turn_did_send = True
        self._d.events.emit("moving_out_shown", person=person, what=found.what, ring=new)
        return ("Nothing has moved yet. They have it on Signal now, word for word, with the new ring, and it moves by itself when they say yes to that "
                "message. Don't say that it is done, and don't ask them again. If it is the wrong passage, they just don't answer.")

    # -- their yes ----------------------------------------------------------------------------

    async def answers(self, env: Any, last_sent: Callable[[], int]) -> bool:
        """A 👍 on what was shown, or a "yes" to it, in their own chat: there is no turn. ``last_sent``: when they last got anything
        else from her."""
        if getattr(env, "group_id", None) is not None or not self.waiting or not (person := self._home_admin(env.source)):
            return False
        theirs = [w for w in self.waiting if w.shown.get(person)]
        if (reaction := getattr(env, "reaction", None)) is not None:
            good = not reaction.removed and reaction.emoji.startswith(THUMB)
            w = next((w for w in theirs if good and reaction.target_timestamp in w.shown[person]), None)
        elif env.attachments or not YES.fullmatch((env.body or "").strip().rstrip(".!👍 ")):
            w = None
        elif env.quote_timestamp:
            w = next((w for w in theirs if env.quote_timestamp in w.shown[person]), None)
        else:
            w = max(theirs, key=lambda w: max(w.shown[person]), default=None)
            w = w if w is not None and max(w.shown[person]) >= max(last_sent(), self._other_questions(person)) else None
        if w is None:
            return False
        async with self._lock:
            said = await self._agreed(w, person)
        with contextlib.suppress(Exception), speaking_as(ADMIN):
            await self._d.signal_transport.send_notice(env.source, said)
        return True

    def _other_questions(self, person: str) -> int:
        """When they were last shown something else that wants a yes."""
        wall, privacy = getattr(self._d, "wall", None), getattr(self._d, "privacy", None)
        shown = [wall.drafts.newest_for(person)] if wall is not None else []
        if privacy is not None and person == self._owner():
            shown += [max(n.delivered) for n in privacy.notices.open_ones() if n.delivered]
        return max(shown, default=0)

    async def _agreed(self, w: Waiting, person: str) -> str:
        if w not in self.waiting:
            return "That is done already."
        w.yes = [*dict.fromkeys((*w.yes, person))]
        try:
            missing = await asyncio.to_thread(self._move, w)
        except vault_lock.VaultLockTimeout:
            return "The page is in use at the moment, so nothing has moved. Say yes again in a minute, with a 👍 on it."
        except (CantMove, LookupError, ValueError, PermissionError, OSError) as exc:
            log.warning("not moved out: %s", type(exc).__name__)
            self._over(w)
            return "It isn't there any more as you saw it, so nothing has moved. Ask me again and I'll show it to you anew."
        if missing:
            self._save()
            return f"Noted. {' and '.join(map(self._name, missing))} told it, too: it moves when they ask me for the same and say yes."
        self._over(w)
        self._d.events.emit("moved_out", people=w.yes, what=w.what, ring=w.ring)
        self._news.append(f"[{' and '.join(w.yes)} said yes to what you had shown them: it is in the ring {w.ring} now.]\n\n")
        return f"Done: {_reach(w.ring)} may know it now."

    def _over(self, w: Waiting) -> None:
        self._all = [x for x in self.waiting if x is not w]
        self._save()

    def _name(self, person: str) -> str:
        record = self._d.address_book.lookup_by_id(person)
        return record.display_name if record is not None else person

    def _move(self, w: Waiting) -> list[str]:
        """Who still has to say yes; if nobody, it has moved. Everything is looked at once more."""
        path, owner = self._mind / w.path, self._owner()
        with vault_lock.acquire(path, mode=vault_lock.LockMode.EXCLUSIVE, timeout=10):
            text = path.read_text(encoding="utf-8")
            if w.what == "passage":
                fields = next((p.fields for p in passages.read(text) if p.marked and not p.broken and passages.key(p) == w.key), None)
            else:
                fields = passages.page_fields(text) if (passages.whole_key if w.what == "note" else passages.page_key)(text) == w.key else None
            if fields is None:
                raise LookupError("it has changed")
            needed = who_decides(fields, owner)
            if not needed or any(not self._address(p) for p in needed):
                raise PermissionError("nobody can say yes to that")
            if missing := sorted(needed - set(w.yes)):
                return missing
            if w.what == "passage":
                after = passages.moved_out(text, w.key, w.ring, w.yes, owner)
                key = next(passages.key(p) for p, old in zip(passages.read(after), passages.read(text)) if passages.key(old) == w.key)
            else:
                after = note_fields.moved_out(text, w.ring, w.yes, owner)
                key = passages.page_key(after)
            path.write_text(after, encoding="utf-8")
            if w.what != "note":
                filing.remember(self._mind, path, key)
        knowledge = getattr(getattr(self._d, "wall", None), "knowledge", None)
        if knowledge is not None and knowledge.read_at:
            knowledge.add(path)
        return []

    def take_news(self) -> str:
        news, self._news = "".join(self._news), []
        return news


def _reach(ring: str) -> str:
    """Who may know it then, in words."""
    at = next(r for r in rings() if r.name == ring)
    return f"{ring} ({at.who}), and everybody closer to the house than they are,"


def _shown(found: Found, ring: str, others: Any) -> str:
    told = "You told it" if SYSTEM not in found.fields.of else "Nobody in particular told it"
    now = "for you and me only" if found.fields.between_us else found.fields.effective_ring
    also = " Whoever else told it has to say yes as well." if others else ""
    return (f"{f'From “{found.title}”, word' if found.title else 'Word'} for word:\n\n{found.text}\n\n—\n{told}. Now: {now}. New: {_reach(ring)} may know {_WHAT[found.what]}.{also}\n"
            f"{THUMB} on this, or answer yes, and it moves.")


class ForTurn:
    """What the tool calls. ``daemon``: whose turn is running, also a copy of her."""

    def __init__(self, moving: MovingOut, daemon: Any) -> None:
        self._moving, self._daemon = moving, daemon

    async def ask(self, page: str, words: str, ring: str) -> str:
        return await self._moving.ask(self._daemon, page, words, ring)


__all__ = ["ForTurn", "MovingOut"]
