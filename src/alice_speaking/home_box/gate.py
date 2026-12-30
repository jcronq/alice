"""What the daemon asks of the box for turns that aren't the owner's: a room for a turn or a job, a word on every tool call, and what the
steps at the hatch do in the daemon.

For the owner's turns nothing here is ever called but :func:`.whose.mode_of`.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tarfile
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from core import people as people_file

from .. import signal_group
from ..signal_group import fingerprint_posted
from ..transports.base import ChannelRef
from ..wall import shell as wall_shell
from ..wall.handover import Drafts, HandOver, Waiting
from . import harness, notes, rights
from .box import BoxError, Place, Turn, project_folder
from .files import DOES, READS, Files
from .hatch import Grant, Grants, Hatch
from .later import CUT_OFF, Later, Laters
from .steps import STEPS, Call, No
from .web import Web
from .whose import COMPARE, FREE, OFF, ON, Whose, from_json, mode_of

if TYPE_CHECKING:
    from ..daemon import SpeakingDaemon

log = logging.getLogger(__name__)

LOOK_S = 15.0
#: Signal folds longer messages.
MOST_ASKED, MOST_LINES = 1500, 15
_PUBLIC_CODE = "origin/master"

NOTICE = (
    "[This turn is of {name}, who shares this conversation with the owner. Commands and files work in a closed room: {where}. In it are the files that "
    "were sent ($SENT), the notes this person may see ($NOTES){code}, and the public web; not this machine, no other machine at home, no keys, and not "
    "the vault itself. A script you write there is run with `bash x.sh` or `python3 x.py`. What reaches further goes through the command `hatch`: "
    "{steps}. `hatch` alone explains them. If something needs the server or your own code, propose it with `hatch ask-owner`; don't look for another way "
    "around. Don't explain the room to them unless it matters: say what you can't do for them yourself, and who can.]\n\n"
)
NO_ROOM = (
    "[This turn is of {name}, who shares this conversation with the owner. Commands and files don't work in it at the moment. What there is: "
    "{steps}, with the tool mcp__hatch__step.]\n\n"
)
NOBODY = "[It isn't known whose turn this is, so no tool that does or shows anything works in it. Answer in words only.]\n\n"


def said(text: str) -> dict[str, Any]:
    """The answer of a tool that has not run: the reason, or what came of it."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": text}}


@dataclass(eq=False)
class Room:
    """One turn, or one job, that isn't the owner's."""

    box: "HomeBox"
    whose: Whose
    name: str
    place: Place
    grant: Grant
    view: Any
    job: bool = False
    #: ``None``: it can't be built here, so there is no shell and no file.
    turn: Optional[Turn] = None
    files: Optional[Files] = None
    #: The notes are being brought up to date while the harness starts. The first command waits for it.
    notes: Optional["asyncio.Task[None]"] = None
    #: The way to the web, with this turn's token.
    through: str = ""
    notice: str = ""

    def kernel(self, backend: Any, events: Any, **kw: Any) -> Any:
        return harness.kernel(self, str(getattr(backend, "harness", "")), events, **kw)

    async def judge(self, tool: str, given: Any) -> Optional[dict[str, Any]]:
        """What a hook answers. ``None``: go ahead as in any turn (a job, a command in the background, one of her own tools)."""
        given = given if isinstance(given, dict) else {}
        if why := self.box.why_not(self.whose, tool, given, view=self.view, name=self.name):
            return said(why)
        if tool == "mcp__hatch__step" or self.box.needs(self.whose, tool, given, self.view) != rights.ROOM:
            return None
        if self.turn is None or self.files is None:
            self.box.told("no box", self.whose, self.name, tool=tool)
            return said("Not done: commands and files don't work in this turn, because the closed room can't be built on this machine at the moment. "
                         "Nothing has happened. Say so if it was needed.")
        if self.notes is not None:
            await asyncio.shield(self.notes)
        self.box.look_at_notes(self.view, tool, given)
        if tool in READS:
            changed, why = await self.files.read(given)
            return said(f"Not read. {why}") if changed is None else {
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": changed}}
        if tool in DOES:
            ok, text = await self.files.do(tool, given)
            return said(f"[Done, by the daemon in the closed room. This is the result, no refusal.]\n{text}" if ok else f"Not done. {text}")
        return None                                     # Bash: its shell is ours. Skill: only text

    async def job_hook(self, input_data: dict[str, Any], _tool_use_id: Optional[str], _context: Any) -> dict[str, Any]:
        """The gate of a job. It reaches nobody and begins nothing: whoever began it hears what came of it."""
        tool, given = input_data.get("tool_name") or "", input_data.get("tool_input")
        if tool in ("Agent", "Task") or tool == "Bash" and isinstance(given, dict) and given.get("run_in_background"):
            return said("Not done: a job can't start another. Do it in this one, in the foreground.")
        if tool.startswith("mcp__"):
            return said("Not done: a job has none of these. Put what somebody should hear into your report.")
        return await self.judge(tool, given) or {}

    def over(self) -> None:
        self.box.grants.over(self.grant)
        if self.files is not None:
            self.files.over()
        if self.turn is not None:
            self.turn.over()


class HomeBox:
    name = "home_box"

    def __init__(self, daemon: "SpeakingDaemon") -> None:
        self.daemon = daemon
        self.state = pathlib.Path(daemon.cfg.state_dir) / "home-admin"
        self.grants = Grants()
        self.hatch = Hatch(self.grants, self.use, self.offered)
        self.web = Web(self.grants, self.told)
        self.reminders = Laters(self.state / "later")
        self.asked = Drafts(self.state / "asked")
        self._held: Optional[bool] = None
        self._building: dict[str, asyncio.Lock] = {}
        #: Files that came with somebody's messages: person → where they lie → their copy in the box.
        self._sent: dict[str, dict[str, str]] = {}
        #: What a turn of theirs didn't get to, for their next one: never for the owner's.
        self._interrupted: dict[str, list[str]] = {}

    # -- the switch -------------------------------------------------------------

    @property
    def mode(self) -> str:
        return mode_of(getattr(getattr(self.daemon, "cfg", None), "speaking", None))

    @property
    def on(self) -> bool:
        return self.mode == ON

    def told(self, place: str, whose: Whose, name: str = "", *, refused: bool = True, **what: Any) -> None:
        """Who, where, and names. Never a text, a path or an address."""
        with contextlib.suppress(Exception):
            self.daemon.events.emit("home_box_refused" if refused else "home_box_compare", place=place, person=whose.person or "unknown", turn=name, **what)

    # -- what they may ------------------------------------------------------------

    @property
    def people(self) -> Optional[people_file.People]:
        return getattr(self.daemon.address_book, "people", None)

    def _permitted(self, whose: Whose, permission: str) -> str:
        """Why not, or "". By the record as it is now."""
        people = self.people
        if people is None or not whose.person and not whose.agent or whose.words_only:
            return people_file.STRANGER
        who = people.again(whose.person, whose.way, whose.agent)
        if self.mode == ON and people.mode != people_file.ON:
            return people_file.NOT_GIVEN
        return people.why_not(who, permission)

    def _whom(self, whose: Whose, raw: Any) -> str:
        """The permission it takes to write to somebody."""
        from ..tools.messaging import SELF_RECIPIENT, _resolve_recipient

        book = self.daemon.address_book
        to = _resolve_recipient(raw, book) if isinstance(raw, str) else None
        if to == SELF_RECIPIENT:
            return "chat.talk"
        people = self.people
        who = people.person_of(to.transport, to.address) if to is not None and people is not None else people_file.Who()
        if who.known and who.id == whose.person:
            return "chat.talk"
        return "send.request" if who.known and people_file.is_home_admin(who) else "messages.send"

    def needs(self, whose: Whose, tool: str, given: Any, view: Any = None) -> str:
        return rights.needed(tool, given, lambda raw: self._whom(whose, raw))

    def why_not(self, whose: Whose, tool: str, given: Any, *, view: Any = None, name: str = "") -> str:
        """Why this call may not go ahead in a turn of theirs, or ""."""
        if tool == "mcp__hatch__step" and not whose.words_only:
            return ""                                    # each step asks for itself
        try:
            needs = self.needs(whose, tool, given, view)
            why = people_file.NOT_GIVEN if needs in ("", rights.NEVER) else self._permitted(whose, needs)
        except Exception:  # noqa: BLE001 — a broken rule is a closed one
            log.exception("home box: the check failed")
            needs, why = "", people_file.NOT_GIVEN
        if not why:
            return ""
        self.told("tool", whose, name, tool=_name(tool), needs=needs or "unknown")
        return rights.refusal(tool, needs, why)

    # -- a room for a turn ----------------------------------------------------------

    def place(self, whose: Whose) -> Place:
        who = re.sub(r"[^a-z0-9_-]", "", whose.person or whose.agent) or "nobody"
        return Place(self.state / "people" / who)

    async def _ready(self) -> bool:
        """Once in the life of the daemon: does the box hold? Tried, not believed."""
        if self._held is None:
            try:
                await self._try()
                self._held = True
            except Exception as exc:  # noqa: BLE001
                log.error("the box for a home admin's turns doesn't hold here, they get no shell: %s", exc)
                self.daemon.events.emit("home_box_failed", error=type(exc).__name__)
                self._held = False
        return self._held

    async def _try(self) -> None:
        home, trial = pathlib.Path.home(), Turn(Place(self.state / "trial"), "trial", ports=(self.hatch.port, self.web.port))
        never = [p for p in (pathlib.Path(self.daemon.cfg.mind_dir), home / ".claude", home / ".ssh", home / ".alice-secrets", home, self.state,
                             trial.place.kept, pathlib.Path(self.daemon.cfg.state_dir), pathlib.Path(f"/proc/{os.getpid()}/environ")) if p.exists()]
        checks = "\n".join([
            "import os, signal, socket", "bad = []", "open('try', 'w').write('x')",
            f"for p in {[str(p) for p in never]!r}:", " try:", "  (os.listdir if os.path.isdir(p) else open)(p); bad.append('files')", " except OSError: pass",
            f"for p in {[str(p) for p in never if p.is_dir()]!r}:", " try:", "  open(p + '/x-try', 'w'); bad.append('writing')", " except OSError: pass",
            "for f, t in ((socket.AF_UNIX, socket.SOCK_STREAM), (socket.AF_INET, socket.SOCK_DGRAM), (socket.AF_INET6, socket.SOCK_DGRAM)):",
            " try: socket.socket(f, t); bad.append('sockets')", " except OSError: pass",
            "s = socket.socket(); s.settimeout(2)", "try: s.connect(('127.0.0.1', 9)); bad.append('ports')", "except PermissionError: pass", "except OSError: bad.append('ports')",
            f"try: os.kill({os.getpid()}, 0); bad.append('signals')", "except PermissionError: pass", "print('OUT:' + ','.join(sorted(set(bad))))"])
        try:
            trial.make()
            code, out, err = await trial.run("/usr/bin/python3", "-IB", "-c", checks)
            if code or b"OUT:" not in out:
                raise BoxError(f"it can't be built: {err.strip()[-300:]}")
            if left := out.split(b"OUT:")[1].strip():
                raise BoxError(f"it leaks: {left.decode()}")
        finally:
            shutil.rmtree(trial.place.base, ignore_errors=True)

    async def begin(self, view: Any, whose: Whose, name: str, *, job: bool = False, noted: Any = None) -> Room:
        """Before the harness starts. Never raises for want of a box: then there is a room without a shell."""
        started = time.monotonic()
        await self.hatch.open()
        await self.web.open()
        place = self.place(whose)
        grant = self.grants.add(Grant(whose, name, job, view, noted))
        room = grant.room = Room(self, whose, name, place, grant, view, job, through=self.web.env(grant.token)["https_proxy"])
        try:
            if self._permitted(whose, rights.ROOM) == "" and str(self.daemon._model_config.speaking.harness) in (harness.CLAUDE, harness.PI) and await self._ready():
                place.make()
                sent = await asyncio.to_thread(self._take_sent, whose, place, list(whose.files))
                code = await asyncio.to_thread(self._code)
                room.notes = asyncio.create_task(self._notes(whose, place), name="home-box-notes")
                skills = pathlib.Path(self.daemon._skills_cwd) / ".claude" / "skills"
                turn = Turn(place, name, ports=(self.hatch.port, self.web.port), job=name if job else "",
                            read=[str(p) for p in (skills, code) if p is not None and p.exists()],
                            env={**self.web.env(grant.token), "ALICE_HATCH": f"http://127.0.0.1:{self.hatch.port}/", "ALICE_HATCH_TOKEN": grant.token,
                                 **({"CODE": str(code)} if code else {})})
                turn.make()
                mind, vault = str(self.daemon.cfg.mind_dir), f"{self.daemon.cfg.mind_dir}/{notes.VAULT}"
                pi = str(self.daemon._model_config.speaking.harness) == harness.PI
                room.turn = turn
                room.files = Files(turn, moved={vault: str(place.notes), f"{mind}/{notes.EVENTS}": str(place.notes / "events.jsonl"),
                                                str(self.daemon._skills_cwd): str(turn.work)}, sent=sent, pi=pi,
                                   session="" if job else str(getattr(view, "session_id", None) or ""),
                                   harness_writes=(str(place.harness_tmp),) if pi else (str(project_folder(self.daemon._skills_cwd)), str(place.harness_tmp)))
        except Exception as exc:  # noqa: BLE001 — no box, no shell
            log.exception("home box: no room for this turn")
            self.told("no box", whose, name, error=type(exc).__name__)
            room.turn = room.files = None
        room.notice = self._notice(room) + ("" if job else self._take_interrupted(whose))
        self.daemon.events.emit("home_box_room", person=whose.person or "unknown", turn=name, job=job, shell=room.turn is not None,
                                ms=int((time.monotonic() - started) * 1000))
        return room

    def _notice(self, room: Room) -> str:
        who = self.people.again(room.whose.person, room.whose.way, room.whose.agent) if self.people is not None else people_file.Who()
        if not who.known or room.whose.words_only:
            return "" if room.whose.words_only else NOBODY
        name = who.person.name if who.person is not None and not who.agent else who.speaker
        steps = ", ".join(s["name"] for s in self.offered(room.grant)) or "nothing"
        if room.turn is None:
            return NO_ROOM.format(name=name, steps=steps)
        return NOTICE.format(name=name, where=room.turn.work, steps=steps, code=", your own public code to read ($CODE)" if "CODE" in room.turn.env else "")

    def _take_sent(self, whose: Whose, place: Place, attachments: list[Any]) -> dict[str, str]:
        """Copies of what came with their messages. Only regular files, by the path code was told, never one from a text."""
        remembered = place.kept / "sent.json"
        if whose.person not in self._sent:
            try:
                self._sent[whose.person] = {k: v for k, v in json.loads(remembered.read_text(encoding="utf-8")).items() if os.path.isfile(v)}
            except (OSError, ValueError, AttributeError):
                self._sent[whose.person] = {}
        known = self._sent[whose.person]
        before = len(known)
        for path in attachments:
            for real in fingerprint_posted([path]) if path not in known else ():
                copy = place.sent / f"{uuid.uuid4().hex[:6]}-{os.path.basename(path)[:100]}"
                with contextlib.suppress(OSError):
                    shutil.copyfile(real, copy, follow_symlinks=False)
                    known[path] = known[real] = str(copy)
        if len(known) != before:
            tmp = remembered.with_suffix(".tmp")
            tmp.write_text(json.dumps(known), encoding="utf-8")
            os.replace(tmp, remembered)
        return known

    def sent_too(self, room: Optional[Room], whose: Whose) -> None:
        """Files with a message that has joined the running turn."""
        if room is not None and room.files is not None and whose.files:
            self._take_sent(room.whose, room.place, list(whose.files))

    async def _notes(self, whose: Whose, place: Place) -> None:
        async with self._building.setdefault(place.base.name, asyncio.Lock()):
            try:
                await asyncio.to_thread(self._view_of_notes, whose, place)
            except Exception:  # noqa: BLE001 — better none than those of yesterday
                log.exception("home box: the notes couldn't be brought up to date, so there are none")
                await asyncio.to_thread(self._no_notes, place)

    @staticmethod
    def _no_notes(place: Place) -> None:
        shutil.rmtree(place.notes, ignore_errors=True)
        place.notes.mkdir(parents=True, exist_ok=True)
        (place.kept / "notes.json").unlink(missing_ok=True)

    def _view_of_notes(self, whose: Whose, place: Place) -> None:
        from ..retrieval import readers

        if self._permitted(whose, "notes.look"):
            return self._no_notes(place)
        d = self.daemon
        name = getattr(getattr(getattr(d, "_personae", None), "user", None), "name", "")
        owner = signal_group.owner_principal_id(d.address_book, name) or readers.OWNER_WITHOUT_ID
        sight = readers.Sight((whose.person,), owner=owner, people=frozenset(p.id for p in d.address_book.all_principals()),
                              ring=lambda person: readers.ring_of(person, speaking=d.cfg.speaking, book=d.address_book, owner=owner))
        notes.bring_up_to_date(pathlib.Path(d.cfg.mind_dir), place.notes, place.kept / "notes.json", sight)

    def _code(self) -> Optional[pathlib.Path]:
        """What is published of her code, from git: nothing that only lies in the working folder."""
        repo, base = pathlib.Path(__file__).resolve().parents[3], self.state / "code"

        def git(*args: str, **kw: Any) -> bytes:
            return subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, **kw).stdout

        try:
            there = base / git("rev-parse", "--verify", f"{_PUBLIC_CODE}^{{commit}}").decode().strip()[:16]
            if there.is_dir():
                return there
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            new = base / f".{uuid.uuid4().hex[:8]}"
            with subprocess.Popen(["git", "-C", str(repo), "archive", there.name], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as made:
                with tarfile.open(fileobj=made.stdout, mode="r|") as tar:
                    tar.extractall(new, filter="data")
            if made.returncode:
                raise OSError("git archive")
            for old in base.iterdir():
                if old != new:
                    shutil.rmtree(old, ignore_errors=True)
            new.rename(there)
            return there
        except (OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
            log.warning("home box: her code can't be shown: %s", type(exc).__name__)
            return None

    @staticmethod
    def look_at_notes(view: Any, tool: str, given: dict[str, Any]) -> None:
        """What a turn has seen of the notes isn't said to a group without a yes (:mod:`..wall.gate`). A command can hide it; this is for slips."""
        if view is not None and re.search(r"notes|cortex-memory", " ".join(str(v) for v in given.values()), re.I):
            view._turn_looked = True

    async def out_of(self, room: Room, paths: list[str]) -> list[str]:
        """Files she wants to send: opened in the box, or not at all."""
        out = []
        for path in paths:
            changed, why = (None, "there is no closed room") if room.files is None else await room.files.read({"file_path": path})
            if changed is None:
                raise PermissionError(f"this file can't be sent from this turn: {why}")
            out.append(changed["file_path"])
        return out

    # -- compare ------------------------------------------------------------------------

    def compare(self, whose: Whose, tool: str, given: Any, view: Any, name: str = "") -> None:
        """The turn runs as today. Written down: what the box would have refused, by name."""
        try:
            given = given if isinstance(given, dict) else {}
            needs = self.needs(whose, tool, given, view)
            why = people_file.NOT_GIVEN if needs in ("", rights.NEVER) else self._would(whose, needs)
            if why:
                self.told("tool", whose, name, refused=False, tool=_name(tool), needs=needs or "unknown", why=why)
            elif tool == "Bash":
                for program in sorted(outside_programs(str(given.get("command") or ""))):
                    self.told("command", whose, name, refused=False, program=program)
            elif needs == rights.ROOM and (kind := self._elsewhere(whose, given)):
                self.told("file", whose, name, refused=False, tool=_name(tool), where=kind)
        except Exception:  # noqa: BLE001 — looking must never change the turn
            log.exception("home box: comparing failed")

    def _would(self, whose: Whose, permission: str) -> str:
        people = self.people
        return people_file.STRANGER if people is None else people.why_not(people.again(whose.person, whose.way, whose.agent), permission)

    def _elsewhere(self, whose: Whose, given: dict[str, Any]) -> str:
        raw = next((given[k] for k in ("file_path", "path", "notebook_path") if isinstance(given.get(k), str)), "")
        if not raw:
            return ""
        path, mind = os.path.normpath(os.path.expanduser(raw)), str(self.daemon.cfg.mind_dir)
        attachments = str(getattr(self.daemon, "_attachments", "")) or "/attachments/"
        if path.startswith(f"{mind}/{notes.VAULT}/"):
            return "the vault"
        if attachments in path or "/status-uploads/" in path or path.startswith(("/usr/", "/etc/", str(self.place(whose).base))):
            return ""
        return "the rest of the mind" if path.startswith(mind) else "elsewhere on the machine"

    # -- the hatch --------------------------------------------------------------------------

    def offered(self, grant: Grant) -> list[dict[str, Any]]:
        return [{"name": s.name, "about": s.about, "params": [{"name": p, "needed": p in s.needed} for p in (*s.needed, *s.more)]}
                for s in STEPS.values() if s.there(self, grant) and self._permitted(grant.whose, s.permission) in ("", people_file.NEEDS_A_YES)]

    async def use(self, grant: Grant, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        step = STEPS.get(name)
        if step is None or not step.there(self, grant):
            return False, "There is no such step. `hatch` alone says what there is."
        if grant.too_often():
            return False, "Too often in one minute."
        why = self._permitted(grant.whose, step.permission) if self.on else people_file.NOT_GIVEN
        if why:
            self.told("hatch", grant.whose, grant.name, step=name, needs=step.permission)
            return False, rights.refusal("", step.permission, why)
        if odd := set(args) - {*step.needed, *step.more}:
            return False, f"There is no {', '.join(sorted(map(str, odd)))[:80]} here."
        if missing := [p for p in step.needed if not str(args.get(p) or "").strip()]:
            return False, f"Missing: {', '.join(missing)}."
        ok = False
        try:
            text = await step.do(Call(self, grant, {k: str(v) for k, v in args.items()}))
            ok = True
        except No as exc:
            text = f"Not done: {exc}."
        except Exception as exc:  # noqa: BLE001
            log.exception("a step at the hatch")
            text = f"It went wrong ({type(exc).__name__}); it isn't known whether anything was done."
        self.daemon.events.emit("home_box_step", step=name, permission=step.permission, person=grant.whose.person, turn=grant.name, job=grant.job, ok=ok)
        return ok, text

    async def note(self, grant: Grant, tag: str, text: str) -> str:
        """As her own ``append_note`` does it, with whose it is."""
        from ..tools import inner

        fields = grant.noted if grant.noted is not None else grant.daemon.noted.now()
        if (private := grant.daemon._private_note({"content": text, "tag": tag})) is not None:
            raise No(private)
        tools = {t.name: t for t in inner.build(self.daemon.cfg, personae=self.daemon._personae, note_fields=lambda: fields)}
        got = await tools["append_note"].handler({"content": f"{tag}: {text}", "tag": tag})
        if got.get("isError"):
            raise No(got["content"][0]["text"])
        return "Noted."

    def stop_job(self, whose: Whose, handle: str) -> str:
        d = self.daemon
        task, meta = d._subagent_tasks.get(handle), d._subagent_meta.get(handle) or {}
        theirs = meta.get("whose")
        if task is None or task.done() or not isinstance(theirs, Whose) or theirs.free or theirs.person != whose.person:
            raise No("they have no job by that name that is running")
        meta["stopped"] = True
        task.cancel()
        return "It is being ended."

    async def answer(self, grant: Grant, text: str, files: list[str]) -> str:
        """Into their own console thread, by the same checks as a message."""
        from ..daemon import _about_to_say, _from_a_fork
        from ..outbound_privacy import OutboundRefused
        from status_site.cli import post_in_thread, store_chat_attachments, upload_dir

        d, thread = grant.daemon, grant.whose.thread
        try:
            files = await self.out_of(grant.room, files) if files else []
            if refused := _from_a_fork(d, "a message in the chat", thread, text):
                raise refused
            _about_to_say(d, d.forks.in_console(thread), text)
        except OutboundRefused as exc:
            raise No(exc.for_alice) from None
        except PermissionError as exc:
            raise No(str(exc)) from None
        try:
            stored = await asyncio.to_thread(store_chat_attachments, files, upload_dir()) if files else []
        except (ValueError, OSError) as exc:
            raise No(f"the file can't go into the chat ({exc})") from None
        await asyncio.to_thread(post_in_thread, d.turn_runner.chat_status_dir, thread, text, reply=True,
                                **({"record": {"files": [f["name"] for f in stored], "attachments": stored}} if stored else {}))
        d._turn_did_send = True
        return "It is in their chat."

    # -- the owner's yes ----------------------------------------------------------------------

    async def ask_owner(self, grant: Grant, title: str, text: str) -> str:
        """He sees the exact words. Nothing begins before he says yes to that very message."""
        d, people = self.daemon, self.people
        owner = people.record.owner if people is not None else ""
        name = self._name_of(grant.whose)
        # He says yes to what he sees. So all of it has to be there to see, on one screen, and nothing in it that shows as something else.
        if len(text) > MOST_ASKED or re.search(r"\n\s*\n\s*\n", text) or text.count("\n") > MOST_LINES or any(map(_looks_like_nothing, title + text)):
            raise No(f"it has to be plain text of at most {MOST_ASKED} characters, without empty stretches, so that he sees all of it")
        waiting = [w for w in self.asked.all if w.over.asked_by == grant.whose.person]
        if len(waiting) >= 10:
            raise No("ten proposals of theirs are waiting already")
        try:
            stamps = await d._send_privacy_notice(f"{name} proposes something for the server or for me: {title}\n\n{text}\n\n👍 on this message starts it, "
                                                  "as your own order. Without it nothing happens.")
        except Exception as exc:  # noqa: BLE001
            raise No(f"it couldn't be shown to the owner ({type(exc).__name__})") from None
        if not stamps:
            raise No("it couldn't be shown to the owner")
        over = HandOver(grant.whose.person, grant.whose.way, ("owner", uuid.uuid4().hex[:12]), f"{title}\n\n{text}", grant.whose.agent, permission="server.ask")
        self.asked.add(Waiting(over, title, "draft", list(stamps), owner))
        return "The owner sees it now, word for word. If he says yes it starts by itself, and you hear of it. It counts for a day. Tell them that it is up to him."

    def _name_of(self, whose: Whose) -> str:
        who = self.people.again(whose.person, whose.way, whose.agent) if self.people is not None else None
        return who.person.name if who is not None and who.person is not None else whose.person

    async def answers(self, env: Any) -> bool:
        """The owner's 👍 on a proposal, or a "yes" that quotes it: code begins it, as his. A bare "yes" may be meant for something else."""
        if not self.on or getattr(env, "group_id", None) is not None or not self.asked.all or self.people is None or self.people.mode != people_file.ON:
            return False
        who = self.people.person_of("signal", env.source)
        if not who.is_owner or who.sure != people_file.SURE:
            return False
        if (reaction := getattr(env, "reaction", None)) is not None:
            found = self.asked.reacted(who.id, reaction.target_timestamp, reaction.emoji, reaction.removed)
        elif getattr(env, "quote_timestamp", None) and not getattr(env, "attachments", None):
            found = self.asked.answered(who.id, env.body, env.quote_timestamp, 0)
        else:
            return False
        if found is None or not self.asked.take(found):
            return False
        self.daemon.events.emit("home_box_yes", person=found.over.asked_by)
        to = self.daemon.address_book.preferred_channel(who.id) or ChannelRef("signal", env.source, durable=True)
        await self.daemon._queue.put(TheirTurnEvent(
            FREE, to, who.person.name, "yes",
            f"[{who.person.name} has just said yes to this proposal, word for word, which {self._name_of(Whose(found.over.asked_by, found.over.way))} made through "
            f"you. So it is an order of {who.person.name}'s now: exactly this and no more. When it is done, tell both.]\n{found.over.text}"))
        return True

    # -- later, and after a restart -------------------------------------------------------------

    def cut_off(self, person_way: tuple[str, str], text: str, *, voice: bool = False) -> bool:
        """A restart cut off a message of theirs. It comes back as a turn of theirs. ``False``: it is the owner's, or the box is off."""
        from .whose import for_message

        if not self.on:
            return False
        whose = for_message(self.daemon, transport=person_way[0], native_id=person_way[1], voice=voice)
        if whose.free:
            return False
        # Kept in any case. If it can't be told now whose it is (the record is broken, say), it waits until it can; never as a turn of nobody's.
        self.reminders.add(whose, text, time.time(), kind=CUT_OFF, came_by=person_way)
        return True

    def was_interrupted(self, whose: Whose, inbound: list[tuple[str, str]]) -> None:
        """A turn of theirs took too long or hung."""
        if whose.person:
            self._interrupted.setdefault(whose.person, []).extend(text for _name_, text in inbound if text)

    def _take_interrupted(self, whose: Whose) -> str:
        left = self._interrupted.pop(whose.person, None) if whose.person else None
        return "[Cut off before you finished it, so pick it up again if it is still open:]\n" + "\n".join(f"- {t[:600]}" for t in left) + "\n\n" if left else ""

    def take_from_journal(self, journal: Any) -> None:
        """At the start: requests the last daemon didn't get to. The owner's come back as ever, everybody else's as turns of their own."""
        if self.on:
            for r in journal.load_all():
                if r.get("id") and self.cut_off((str(r.get("transport") or ""), str(r.get("sender_number") or "")), str(r.get("text") or "")):
                    journal.remove([str(r["id"])])

    def take_from_mid_turn(self, store: Any) -> None:
        """The same for what had joined a running turn."""
        if not self.on or store is None:
            return
        for r in store.load_all():
            whose, way = from_json(r.get("whose")), str(r.get("transport") or "")
            if whose is None:                                # from before this was switched on
                if way in ("signal", "discord", "gmail") and self.cut_off((way, str(r.get("channel") or "").partition(":")[2]), str(r.get("text") or "")):
                    store.remove([str(r["id"])])
            elif not whose.free:
                if r.get("text"):
                    self.reminders.add(whose, str(r["text"]), time.time(), kind=CUT_OFF, came_by=(way, str(r.get("channel") or "").partition(":")[2]))
                store.remove([str(r["id"])])

    async def watch(self) -> None:
        """Until the daemon ends: what is due begins."""
        for folder in (self.state / "people").glob("*"):
            await asyncio.to_thread(Place(folder).tidy)
        while True:
            try:
                if self.on:
                    for r in self.reminders.due():
                        await self._begin_later(r)
            except Exception:  # noqa: BLE001 — the daemon would take it for its own end
                log.exception("home box: looking for what is due went wrong")
            await asyncio.sleep(LOOK_S)

    async def _begin_later(self, r: Later) -> None:
        from .whose import for_message

        people = self.people
        if people is None or people.mode != people_file.ON or people.record.broken:
            return self.reminders.wait(r)                    # nobody can be told apart at the moment
        if not r.whose.person:
            whose = for_message(self.daemon, transport=r.came_by[0], native_id=r.came_by[1])
            if not whose.person:                             # still a stranger, or the owner by now: never wider than it was
                return self.reminders.wait(r)
            r.whose = whose
        if self.daemon.wall.on and not self.daemon.wall.router.is_home(people.again(r.whose.person, r.whose.way, r.whose.agent)):
            return self.reminders.over(r, True)              # a guest by now: their words don't come into this session
        to = self.daemon.address_book.preferred_channel(r.whose.person)
        if to is None:
            log.warning("home box: nowhere to tell somebody of their reminder")
            return self.reminders.over(r, True)
        name, when = self._name_of(r.whose), dt.datetime.fromtimestamp(r.made).strftime("%A, %-I:%M %p")
        text = (f"[{name} wrote this and a restart cut it off before you were done, or before you had begun. Look first whether it is answered already.]\n{r.text}"
                if r.kind == CUT_OFF else f"[A reminder {name} asked for on {when} is due now. Tell them, or do what it says if it says so.]\n{r.text}")
        await self.daemon._queue.put(TheirTurnEvent(r.whose, to, name, r.kind, text, r))


@dataclass
class TheirTurnEvent:
    """A turn that code begins for somebody: a reminder of theirs, a message a restart cut off, or what the owner has said yes to."""

    whose: Whose
    channel: ChannelRef
    name: str
    kind: str
    text: str
    later: Optional[Later] = None


class TheirTurns:
    name = "home_box_turns"
    event_type = TheirTurnEvent

    def __init__(self, box: HomeBox) -> None:
        self._box = box

    def producer(self, _ctx: Any) -> None:
        return None

    async def handle(self, ctx: Any, event: TheirTurnEvent) -> None:
        from .. import _dispatch, note_owner, soul
        from ..domain.turn_log import new_turn

        d, r, error = self._box.daemon, event.later, None
        if r is not None and not self._box.reminders.there(r):
            return self._box.reminders.over(r, True)
        way, address, turn_id = event.channel.transport, event.channel.address, uuid.uuid4().hex[:12]
        before = (d._current_turn_kind, d._current_reply_channel, d._current_principal_display_name, d._current_group_acl)
        d._current_turn_kind, d._current_reply_channel, d._current_principal_display_name = way, event.channel, event.name
        d._current_group_acl, d._current_turn_replied, d._turn_inbound = None, False, [event.text]
        _dispatch._about(ctx, turn_id, f"{event.kind}:{r.id if r is not None else turn_id}", speaking_to=(way, address))
        note_owner.expect(ctx, turn_id, note_owner.of_message, way, address, channel=(way, address))
        try:
            await ctx._run_turn(f"[{event.name}]\n{event.text}", turn_id=turn_id, outbound_recipient=address, whose=event.whose,
                                **soul.kwargs(ctx, soul.for_message, ctx, transport=way, native_id=address))
        except Exception as exc:  # noqa: BLE001
            log.exception("home box: a turn that was due broke off")
            error = type(exc).__name__
        finally:
            _dispatch._retire_mid_turn(ctx)
            (d._current_turn_kind, d._current_reply_channel, d._current_principal_display_name, d._current_group_acl) = before
            d.turns.append(new_turn(sender_number=address, sender_name=event.name, inbound=event.text, outbound=d._turn_last_outbound, error=error,
                                    tool_calls=_dispatch._tool_calls_snapshot(ctx)))
            if r is not None:
                self._box.reminders.over(r, error is None)


# -- names, for the log -----------------------------------------------------------------

#: Programs that need a key, a socket or another machine at home.
_NEEDS_MORE = frozenset(("ssh scp sftp rsync docker podman sudo su systemctl s6-svc s6-rc gh gog gcal signal-cli notify status-chat status-reply status-review cozyhem cozyhem-curl "
                         "theater event-log task canvas-publish grand-alice mosquitto_pub mosquitto_sub crontab at nc ncat ping dig nslookup claude pi kill pkill killall ps").split())
_AT_HOME = re.compile(r"\b(?:localhost|127\.\d+\.\d+\.\d+|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|[\w-]+\.(?:local|lan|home|internal))\b", re.I)


def _looks_like_nothing(c: str) -> bool:
    """A character that doesn't show, or shows as a gap, beside the ordinary space and the end of a line."""
    return c not in " \n" and (not c.isprintable() or c.isspace() or c in "\u2800\u3164\u115f\u1160\uffa0\u034f" or 0xFE00 <= ord(c) <= 0xFE0E)


def _name(tool: str) -> str:
    return tool if re.fullmatch(r"[\w.-]{1,80}", tool) else "(odd name)"


def outside_programs(command: str) -> set[str]:
    """Names of programs in a command that wouldn't work in the box. Only names from the list above, or fixed words: nothing of the command."""
    out: set[str] = set()
    try:
        calls = wall_shell._calls(wall_shell._without_texts(command))
    except ValueError:
        calls = [[w] for w in re.findall(r"[\w./-]+", command)]
        out.add("(can't be read)")
    for words in calls:
        while words and re.fullmatch(r"\w+=.*", words[0], re.S):
            words = words[1:]
        if not words:
            continue
        name = os.path.basename(words[0])
        if name in _NEEDS_MORE:
            out.add(name)
        elif name in ("curl", "wget") and _AT_HOME.search(shlex.join(words)):
            out.add(f"{name} (an address at home)")
        elif "/" in words[0] and os.path.isabs(os.path.expanduser(words[0])) and not words[0].startswith(("/usr/", "/bin/", "/tmp/")):
            out.add("(a program elsewhere on the machine)")
        if name not in ("ssh", "scp") and any(re.search(r"alice-mind|\.alice-secrets|~/\.|/home/", w) for w in words[1:]):
            out.add("(a file elsewhere on the machine)")
    return out


__all__ = ["HomeBox", "Room", "TheirTurnEvent", "TheirTurns", "outside_programs", "said", "COMPARE", "OFF", "ON"]
