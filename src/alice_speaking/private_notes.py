"""Nothing of a Fireside talk is noted. And who else could learn what was said in private: nobody.

**Fireside** (the console's mode for a talk between people). In a turn on one nothing is noted, whatever
the words (:func:`check`): no note, no file of the mind that is memory, no event (a meal, a workout, a
weight, a reminder), no task under a name of hers. The same holds for the end of a job begun there and for the
job itself, and for the first time that person's conversation goes quiet afterwards, when she is asked to
note what is left. The one exception is the turn in which they tap "save a summary".

Everything else that is said to her, on a call, in a conversation in the console or in an app, private or not, is
noted like a text message. What is private about it is in the note's fields (:mod:`.note_owner`).

**Private conversations** (:mod:`.call_private`, :mod:`.text_talk`). A job begun in a turn that knows what was said
in one (:func:`knows`) gets a neutral name, because names of jobs stand on the status site and in logs.

A shell command is judged by its looks: this stops her habits, not a trick. Logs name the kind only.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import re
from typing import Any, Optional

from alice_forge import job_tasks
from indexer import folders

from .internal import steerable_dispatch as dispatch_row

log = logging.getLogger(__name__)

#: How long that hook may take (its commands may take 10 s each).
HOOK_TRIES, HOOK_WAIT_S = 60, 1.0
_hiding: set[asyncio.Task] = set()

REFUSED = "Not noted: this comes from a Fireside talk, and nothing of one is kept. They can save a summary themselves when it ends."
REFUSED_JOB = (
    "Not written: this job was begun in a Fireside talk, and nothing of one goes into the notes, the vault or the event log. "
    "Put it into your final report instead.")

FILES = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
          "write_file": "path", "edit_file": "path"}
#: Where in the mind memory is.
_PLACES = (folders.MAIN, folders.SECOND, "memory", "inner/notes", "inner/thoughts", "inner/surface", "inner/tasks", "inner/ideas.md",
           "inner/directive.md")
_SKILLS = {"log-meal": "meal", "log-workout": "workout", "update-weight": "weight", "log-journal": "note"}
_EVENTS = {"meal": "meal", "workout": "workout", "lift": "workout", "lift-change": "weight", "weight": "weight",
           "reminder": "reminder", "note": "note"}

_START = r"(?:^|[\s;&|(/'\"])"
_EVENT_LOG = re.compile(rf"{_START}event-log\s+[\"']?([\w-]+)")
_SHEET = re.compile(rf"{_START}gog\s[^\n;|]*\bsheets?\b[^\n;|]*\b(?:append|update|write)\b")
_TASK = re.compile(rf"{_START}task\s+(?:--?[\w-]+(?:=\S+)?\s+)*(?:create|note|request)\b")
_PLACE = re.compile(r"\binner/(?:notes|thoughts|surface|tasks|ideas|directive)\b|\bcortex-memory\b|\bevents\.jsonl\b"
                    r"|(?<![\w/-])(?:\S*/alice-mind/|\S*/projects/[^/\s]+/|\./)?memory/|(?<![\w/.-])(?:notes|dailies)/")
#: Into a file, and not only an error message, a scratch file or another stream.
_INTO = re.compile(r"(?<![0-9&=<-])>>?\|?\s*(?![&\s]|/dev/|[\"']?/tmp/)")
_CHANGES = re.compile(
    rf"{_START}(?:tee|cp|mv|touch|install|rsync|dd|ln|truncate)\s|{_START}(?:sed|perl)\s[^\n;|]*-\w*i"
    r"|write_text|write_bytes|\.write\(|open\([^)\n]*,\s*(?:mode=)?[\"'][wax]")


def knows(daemon: Any) -> bool:
    """Does the running turn know what was said in private?"""
    calls = getattr(daemon, "_calls", None)
    if calls is not None:
        writing = getattr(getattr(calls, "minutes", None), "writing", None)
        if (calls.wordless_turn is True or getattr(getattr(calls, "_answering", None), "after_private", False) is True
                or getattr(writing, "wordless", False) is True):
            return True
    return getattr(getattr(daemon, "_fork", None), "private", False) is True or unnoted(daemon)


def unnoted(daemon: Any) -> bool:
    """Is nothing of the running turn to be noted?"""
    return getattr(getattr(daemon, "noted", None), "unnoted", False) is True


def began(daemon: Any) -> None:
    """A turn has begun. If it is such a one, that is remembered of the person."""
    calls = getattr(daemon, "_calls", None)
    if calls is None or not knows(daemon) or daemon._current_turn_kind == "idle_flush":    # that is about earlier ones
        return
    writing = getattr(getattr(calls, "minutes", None), "writing", None)
    fork = getattr(daemon, "_fork", None)
    person = writing.who.id if writing is not None else getattr(fork, "person", "") or calls.asker or calls.owner_id or ""
    calls.private.was(person, unnoted=unnoted(daemon))


def place(raw: str, cwd: Optional[str], mind: Any) -> str:
    """Which kind of memory this file is, "" if none."""
    try:
        path = pathlib.Path(cwd or "", raw).expanduser().resolve()
        root = pathlib.Path(mind).resolve()
    except (OSError, ValueError, RuntimeError, TypeError):
        return ""
    if path.is_relative_to(root):
        rest = path.relative_to(root)
        if not any(rest.is_relative_to(p) for p in _PLACES) and not (len(rest.parts) == 1 and rest.suffix == ".md"):
            return ""
        return "event" if rest.name == "events.jsonl" else "task" if rest.is_relative_to("inner/tasks") else "note"
    return "note" if re.search(r"/\.claude/projects/[^/]+/memory/", str(path)) else ""


def kind(tool: str, given: Any, *, cwd: Optional[str] = None, mind: Any = "") -> str:
    """What this tool call would note: "note", "meal", "event" … "" if it notes nothing."""
    if not isinstance(given, dict):
        return ""
    name = tool.rsplit("__", 1)[-1]
    if name == "append_note":
        return "note"
    if name == "write_directive":
        return "directive"
    if name == "Skill":
        return _SKILLS.get(str(given.get("skill") or given.get("name") or "").rsplit(":", 1)[-1].strip(), "")
    if name in FILES:
        raw = given.get(FILES[name])
        return place(str(raw), cwd, mind) if raw else ""
    if name != "Bash":
        return ""
    command = str(given.get("command") or "")
    if m := _EVENT_LOG.search(command):
        return _EVENTS.get(m[1], "event")
    if _SHEET.search(command):
        return "event"
    if _TASK.search(command):
        return "task"
    if (_INTO.search(command) or _CHANGES.search(command)) and (_PLACE.search(command) or cwd and place(cwd, None, mind)):
        return "event" if "events.jsonl" in command else "note"
    return ""


def check(daemon: Any, tool: str, given: Any, cwd: Optional[str] = None) -> str:
    """Why this tool call may not go ahead in the running turn, or ""."""
    if not unnoted(daemon) or not (what := kind(tool, given, cwd=cwd, mind=daemon.cfg.mind_dir)):
        return ""
    daemon.events.emit("private_note_refused", what=what)
    return REFUSED


def hide_task(daemon: Any, tool_use_id: str, name: str) -> None:
    """Claude Code's own hook writes a task for every job, under the name she gave it, at about the same
    moment. This waits for that and takes the name out."""
    mind = getattr(daemon.cfg, "mind_dir", None)
    if mind is None:
        return

    async def wait() -> None:
        for _ in range(HOOK_TRIES):
            try:
                if await asyncio.to_thread(job_tasks.make_neutral, pathlib.Path(mind) / "inner" / "tasks", tool_use_id, name,
                                           start_log=dispatch_row.DISPATCH_LOG):
                    return
            except Exception as e:  # noqa: BLE001 — never the words
                log.warning("calls: the task of a private job keeps its name for now (%s)", type(e).__name__)
            await asyncio.sleep(HOOK_WAIT_S)

    task = asyncio.create_task(wait(), name="hide-private-task")
    _hiding.add(task)
    task.add_done_callback(_hiding.discard)


def job_gate(daemon: Any) -> Any:
    """The PreToolUse hook of a job that was begun in a Fireside talk."""

    async def hook(input_data: dict[str, Any], _tool_use_id: Any, _context: Any) -> dict[str, Any]:
        tool, given, cwd = input_data.get("tool_name") or "", input_data.get("tool_input"), input_data.get("cwd")
        if not (what := kind(tool, given, cwd=cwd, mind=daemon.cfg.mind_dir)):
            return {}
        daemon.events.emit("private_note_refused", what=what)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": REFUSED_JOB}}

    return hook
