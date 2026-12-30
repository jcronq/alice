"""What a turn for somebody else may reach: the owner's notes, files and shell.

``search_notes`` has always asked who will read the reply
(:mod:`.retrieval.cue_query`). This asks the same question for every other tool,
in the daemon's tool gate (``SpeakingDaemon._pretooluse_hook``), so that a new
tool can't forget it.

**Off by default** (``speaking.other_people.lock``, read when the daemon starts).
While it is off nothing is refused, and the event log only gets who and which
tool, never the text: ``other_person_tool`` for each call that would have been
refused.

Whose turn it is
----------------

:class:`OtherPerson` is set for a turn when a direct message, a console thread of
their own, a call, a text conversation, an e-mail, the game or a peer started it
and that person is neither the owner nor in
``speaking.cue_runner.private_principals`` (nor an agent acting for one of them).
A job started in such a turn, and the turn that reports it, stay theirs. Her own
thoughts, timers and events belong to nobody and aren't touched; a group has its
own gate (:class:`.signal_group.GroupTurnACL`).

What it asks
------------

:func:`needed` says which activity a tool call is, and :func:`may` whether that
person may do it. Without a record of the people (:mod:`core.people`), or while that is
off, nobody else may do any of them; else it goes by their roles.
"""

from __future__ import annotations

import logging
import os
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Optional

from core import people as people_file

from .retrieval import cue_query
from .signal_group import fingerprint_posted, owner_principal_id, posted_paths

log = logging.getLogger(__name__)

#: The activities a call can need.
NOTES = "notes"              # her notes, thoughts, directive, settings, timers
FILES = "files.private"      # the private places below
SERVER = "server.run"        # any command: whoever has this has everything
UNKNOWN = "tool.unknown"     # one of her own tools that nobody has judged yet

#: They run whatever they are told, so no rule about files holds for them.
SHELLS = frozenset({"Bash", "Monitor", "mcp__alice__request_host_claude"})
_NOTE_TOOLS = frozenset({
    "mcp__alice__read_memory", "mcp__alice__read_notes", "mcp__alice__read_thoughts",
    "mcp__alice__read_directive", "mcp__alice__write_directive",
    "mcp__alice__read_config", "mcp__alice__write_config",
    "CronList",
})
#: Her other tools, looked at one by one: they give nothing of the owner's away, or
#: ask for themselves. A new one is refused until it stands here.
_HARMLESS = frozenset({
    f"mcp__alice__{name}" for name in (
        "search_notes", "send_message", "react", "append_note", "resolve_surface",
        "call_person", "end_call", "learn_voice", "conversation_audio",
        "steer_worker", "list_workers", "answer_in_chat",
        "arm_state", "arm_goto", "arm_choreo", "arm_abort",
        "request_worker_reload", "request_cozylobe_reload",
    )
})
_HER_FILE_TOOLS = frozenset({"mcp__alice__write_file", "mcp__alice__edit_file"})
_WRITES = _HER_FILE_TOOLS | {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_SEARCHES = frozenset({"Grep", "Glob", "LS"})
#: Where a call names files, whatever the tool is called.
_PATH_KEYS = ("file_path", "path", "notebook_path", "directory", "attachments")

#: Beside everything in the home directory that begins with a dot (logins, keys,
#: Claude's memory and transcripts, Signal's store).
_IN_HOME = re.compile(r"\..+|private.*")
_ROOTS = ("/state", "/proc", "/root", "/run/secrets")
_CREDENTIALS = re.compile(
    r"\.env(\..+)?|.+\.env|\.netrc|\.git-credentials|\.?credentials(\.(json|ya?ml|toml|ini|txt|csv|db))?|id_(rsa|dsa|ecdsa|ed25519)|.+\.(pem|key)",
    re.I,
)
_MAGIC = re.compile(r"[*?\[{(!]")

#: What each of them is in the record of a person (``core/people/roles.yaml``). Not here: closed to all but the owner.
_IN_RECORD = {NOTES: "notes.look", FILES: "files.private", SERVER: "server.run"}

_WHY = {
    NOTES: "notes, thoughts and settings are private",
    FILES: "this is a private place, or a search that would go through one",
    SERVER: "commands can't be run for them",
    UNKNOWN: "nobody has said yet that this tool may be used for them",
}

#: Before the prompt of such a turn, while the lock is on.
NOTICE = (
    "[This turn is for somebody who may not see your private notes: those, private files and commands are refused in it. "
    "Files they sent can be read. Answer in their console thread with the tool answer_in_chat, not with "
    "status-chat; everywhere else as usual.]\n\n"
)


@dataclass(frozen=True)
class OtherPerson:
    """Whose turn it is, when they may not see the owner's things."""

    #: Principal id, or "unknown".
    person: str
    #: Real paths of the files that came with their own messages.
    files: frozenset[str] = frozenset()
    #: Their console thread, when the message came from there.
    thread: str = ""
    #: How they came in (:data:`core.people.WAYS`).
    way: str = ""


def locked(speaking: Any) -> bool:
    """``speaking.other_people.lock``. Only a plain ``true`` switches it on."""
    got = (speaking or {}).get("other_people")
    return isinstance(got, dict) and got.get("lock") is True


# -- whose turn it is -----------------------------------------------------------


def _files(paths: Iterable[str]) -> frozenset[str]:
    """Regular files only: a link could lead anywhere."""
    return frozenset(fingerprint_posted(paths))


def _of(ctx: Any, record: Any, way: str, address: str, **more: Any) -> Optional[OtherPerson]:
    people = getattr(ctx.address_book, "people", None)
    if people is None or people.mode == people_file.OFF:
        return _by_lists(ctx, record, way=way, **more)
    old = _by_lists(ctx, record, way=way, **more) if people.mode == people_file.COMPARE else None
    who = people.person_of(way, address)

    def new() -> str:
        # The home admins share her, and she needs her tools for them. What only the owner may is asked at those places.
        return "" if who.is_owner or people_file.is_home_admin(who) and not who.blocked else who.speaker or "unknown"

    got = people.settle("whose turn it is", old.person if old is not None else "", new, "unknown")
    if people.mode != people_file.ON:
        return old
    return OtherPerson(got, way=way, **more) if got else None


def _by_lists(ctx: Any, record: Any, **more: Any) -> Optional[OtherPerson]:
    if cue_query._is_listed(ctx, record):
        return None
    book = ctx.address_book
    owner = owner_principal_id(book, getattr(getattr(getattr(ctx, "_personae", None), "user", None), "name", ""))
    if owner is None and not ((ctx.cfg.speaking or {}).get("cue_runner") or {}).get("private_principals"):
        # Nothing says who the owner is. Locking them out of their own Alice is worse.
        log.warning("other people: the address book has nobody by the name in personae.yml, so nobody is told apart and nothing is refused")
        return None
    meant = book.lookup_by_id(record.acts_on_behalf_of) if record is not None and record.acts_on_behalf_of else None
    if record is not None and owner is not None and owner in (record.id, meant.id if meant is not None else None):
        return None
    return OtherPerson(record.id if record is not None else "unknown", **more)


def for_message(ctx: Any, *, transport: str, native_id: str, attachments: Iterable[Any] = ()) -> Optional[OtherPerson]:
    """Whose turn a direct message starts. ``None``: the owner's, or one who may see the notes."""
    try:
        if cue_query.owners_only(ctx, transport, native_id):
            return None
        return _of(ctx, ctx.address_book.lookup_by_native(transport, native_id), transport, native_id,
                   files=_files(posted_paths(attachments)))
    except Exception:  # noqa: BLE001 — unsure means somebody else
        log.exception("other people: the check failed")
        return OtherPerson("unknown")


def for_chat(ctx: Any, *, thread: Optional[str], status_dir: Optional[pathlib.Path]) -> Optional[OtherPerson]:
    """Whose turn a message on the console's Chat tab starts (a call, too)."""
    if not thread:
        return None                            # the owner's own
    try:
        other = _of(ctx, ctx.address_book.lookup_by_way("console", thread), "console", thread, thread=thread)
        if other is not None and status_dir is not None:
            # From the log, which the server writes: the message itself could name any file.
            rows, _ = cue_query.chat_messages(status_dir, thread, "")
            other = replace(other, files=_files(_attached(rows)))
        return other
    except Exception:  # noqa: BLE001
        log.exception("other people: the check failed")
        return OtherPerson("unknown", thread=thread)


def _attached(rows: Iterable[dict]) -> Iterable[str]:
    for row in rows:
        for f in row.get("attachments") or () if row.get("from") != "alice" else ():
            if not isinstance(f, dict):
                continue
            video = f.get("video") if isinstance(f.get("video"), dict) else {}
            for part in (f, *(video.get("frames") or ())):
                if isinstance(part, dict) and isinstance(part.get("path"), str):
                    yield part["path"]


def for_event(ctx: Any, event: Any) -> Optional[OtherPerson]:
    """Whose message this is that joins a running turn."""
    envelope = getattr(event, "envelope", None)
    if envelope is not None:
        return for_message(ctx, transport="signal", native_id=envelope.source,
                           attachments=getattr(envelope, "attachments", None) or ())
    principal = getattr(getattr(event, "message", None), "principal", None)
    if principal is None:
        return None
    return for_message(ctx, transport=principal.transport, native_id=principal.native_id)


def joined(now: Optional[OtherPerson], new: Optional[OtherPerson]) -> Optional[OtherPerson]:
    """Whose turn it is once ``new`` has written into it. It never opens up again."""
    if now is None or new is None:
        return now or new
    return replace(now, files=now.files | new.files) if now.person == new.person else now


def kwargs(other: Optional[OtherPerson]) -> dict[str, OtherPerson]:
    """For ``ctx._run_turn``. Nothing for everybody who may see the notes."""
    return {"other": other} if other is not None else {}


# -- what a call needs ------------------------------------------------------------


def may(other: OtherPerson, activity: str, people: Optional[people_file.People] = None) -> bool:
    """May this person, who isn't the owner, have her do this? By their record; without one, nobody may."""
    if people is None:
        return False
    return people.settle(f"a tool for {other.person}", False,
                         lambda: people.would(people.by_id(other.person, other.way), _IN_RECORD.get(activity, activity)), False)


def needed(tool: str, given: Any, *, cwd: Optional[str], mind: pathlib.Path,
           files: frozenset[str] = frozenset()) -> str:
    """The activity this call is, or "" when it takes nothing of the owner's."""
    given = given if isinstance(given, dict) else {}
    if tool in SHELLS:
        return SERVER
    if tool in _NOTE_TOOLS:
        return NOTES
    if tool.startswith("mcp__alice__") and tool not in _HARMLESS | _HER_FILE_TOOLS:
        return UNKNOWN
    if tool in _SEARCHES:
        return FILES if _searches_private(tool, given, cwd, mind, files) else ""
    for key in _PATH_KEYS:
        value = given.get(key)
        for raw in value if isinstance(value, (list, tuple)) else () if value is None else (value,):
            if not isinstance(raw, str) or _is_private(raw, cwd, mind, frozenset() if tool in _WRITES else files):
                return FILES
    return ""


def refuse_people_file(ctx: Any, tool: str, given: Any, cwd: Optional[str] = None) -> str:
    """Why this edit may not go ahead, in anybody's turn: who may do what is changed in the console, by the owner.
    A shell gets past it. What keeps that out is the folder being mounted read-only."""
    mind = getattr(getattr(ctx, "cfg", None), "mind_dir", None)
    if tool not in _WRITES or not isinstance(given, dict) or mind is None:
        return ""
    folder = os.path.realpath(people_file.file_in(mind).parent)
    for key in _PATH_KEYS:
        if isinstance(raw := given.get(key), str) and any(_inside(p, folder) for p in _real(raw, cwd) or ()):
            return ("Blocked: who may do what is changed by the owner alone, in the console after a fresh sign-in. "
                    "You can read it. Tell them what you would change.")
    return ""


def refusal(activity: str) -> str:
    out = f"Blocked: this turn is for somebody who may not see your private notes, and {_WHY.get(activity, activity)}. Nothing was done."
    if activity == SERVER:
        out += (" To answer in their console thread use the tool answer_in_chat, not status-chat;"
                " on Signal use send_message.")
    return out + " Answer without it, don't look for another way, and say so if it was needed."


def _real(raw: str, cwd: Optional[str]) -> Optional[set[str]]:
    """Where a path really leads. A harness may take ``..`` out before it follows
    links or after, so both. ``None``: can't tell."""
    path = os.path.expanduser(raw.strip().removeprefix("file://"))
    if not os.path.isabs(path):
        if not cwd:
            return None
        path = os.path.join(cwd, path)
    try:
        return {os.path.realpath(path), os.path.realpath(os.path.normpath(path))}
    except (OSError, ValueError):
        return None


def _roots(mind: pathlib.Path) -> set[str]:
    named = os.environ.get("ALICE_SECRETS_DIR")       # else in the home directory, with a dot
    out = {os.path.realpath(p) for p in (mind, *_ROOTS, *([named] if named else []))} - {"/"}
    try:
        with os.scandir("/tmp") as tmp:       # what Claude Code keeps of its sessions
            out |= {e.path for e in tmp if e.name.startswith("claude-")}
    except OSError:
        pass
    return out


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def _private(path: str, mind: pathlib.Path) -> bool:
    home = os.path.realpath(pathlib.Path.home())
    if _inside(path, home) and path != home and _IN_HOME.fullmatch(path[len(home):].lstrip("/").split("/", 1)[0]):
        return True
    return _CREDENTIALS.fullmatch(os.path.basename(path)) is not None or any(_inside(path, r) for r in _roots(mind))


def _is_private(raw: str, cwd: Optional[str], mind: pathlib.Path, files: frozenset[str]) -> bool:
    real = _real(raw, cwd)
    return real is None or not real <= files and any(_private(p, mind) for p in real)


def _searches_private(tool: str, given: dict, cwd: Optional[str], mind: pathlib.Path, files: frozenset[str]) -> bool:
    """Grep or Glob: also not in a folder that has a private place somewhere below."""
    start = given.get("path") or cwd
    if not isinstance(start, str):
        return True
    starts = [start]
    pattern = str(given.get("pattern") or "") if tool == "Glob" else ""
    if re.search(r"[{,(|]\s*[/~]", pattern):
        return True
    if "/" in pattern or pattern.startswith("~"):
        # It may bring its own folder: the part before the first wildcard.
        head = []
        for part in pattern.split("/"):
            if _MAGIC.search(part):
                break
            head.append(part)
        if ".." in re.split(r"[/{},]", "/".join(pattern.split("/")[len(head):])):
            return True
        starts.append(os.path.join(start, os.path.expanduser("/".join(head) or ("/" if pattern.startswith("/") else ""))))
    home = os.path.realpath(pathlib.Path.home())
    for raw in starts:
        real = _real(raw, cwd)
        if real is None:
            return True
        if real <= files:
            continue
        for p in real:
            if _private(p, mind) or any(_inside(r, p) for r in (home, *_roots(mind))):
                return True
    return False
