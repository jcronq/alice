"""Nothing said on a private call goes into her notes, unless they ask for it.

:mod:`.call_private` refuses a text that copies something private *she* said or looked up. What *they*
say is just as private, and most of what is worth a note is that. So in a turn that knows something
private nothing is noted at all, whatever the words (:func:`check`):

* ``append_note``, and the directive;
* a file of the mind that is memory, written with a file tool or by a shell command, and Claude Code's
  own memory folder;
* an event: a meal, a workout, a weight, a reminder, by the skill for it, ``event-log`` or the food sheet;
* a task under a name she gives it.

Such a turn (:func:`knows`) is one on a private call, in a private text conversation or in the console's
Fireside mode, also after somebody has come in; every turn of a session copied for such a call, its record included; what she does after
they have hung up; the minutes; the end of a job begun there; and the first time that person's conversation
goes quiet afterwards, when she is asked to note what is left. A job begun there may not note either.

**They may ask for it.** ``append_note`` with ``asked_to_note`` and ``reason``, the sentence they asked with,
goes through, if they did say that sentence. It is then in the innermost ring.

A shell command is judged by its looks: this stops her habits, not a trick. Logs name the kind only.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import re
from typing import Any, Optional

from alice_forge import job_tasks

from .internal import steerable_dispatch as dispatch_row

log = logging.getLogger(__name__)

#: How long that hook may take (its commands may take 10 s each).
HOOK_TRIES, HOOK_WAIT_S = 60, 1.0
_hiding: set[asyncio.Task] = set()

REFUSED = (
    "Not noted: this comes from a private call or conversation, and nothing of one goes into your notes. If it should be kept, "
    "ask them; when they say so, use append_note with `asked_to_note`: true and `reason`: their sentence, and note only that.")
NOT_SAID = (
    "Not noted: `reason` has to be the sentence they asked with, word for word, and they haven't said this one. "
    "Ask them whether you should note it.")
REFUSED_JOB = (
    "Not written: this job was begun in a private conversation, and nothing of one goes into the notes, the vault or the event log. "
    "Put it into your final report instead.")

_FILES = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
          "write_file": "path", "edit_file": "path"}
#: Where in the mind memory is.
_PLACES = ("cortex-memory", "memory", "inner/notes", "inner/thoughts", "inner/surface", "inner/tasks", "inner/ideas.md",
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
        if (calls.wordless_turn is True or getattr(getattr(calls, "_answering", None), "unnoted", False) is True
                or getattr(writing, "wordless", False) is True):
            return True
    return (getattr(getattr(daemon, "_fork", None), "private", False) is True
            or getattr(getattr(daemon, "noted", None), "private", False) is True)


def began(daemon: Any) -> None:
    """A turn has begun. If it is such a one, that is remembered of the person."""
    calls = getattr(daemon, "_calls", None)
    if calls is None or not knows(daemon) or daemon._current_turn_kind == "idle_flush":    # that is about earlier ones
        return
    writing = getattr(getattr(calls, "minutes", None), "writing", None)
    fork = getattr(daemon, "_fork", None)
    calls.private.was(writing.who.id if writing is not None else getattr(fork, "person", "") or calls.asker or calls.owner_id or "")


def _place(raw: str, cwd: Optional[str], mind: Any) -> str:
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
    if name in _FILES:
        raw = given.get(_FILES[name])
        return _place(str(raw), cwd, mind) if raw else ""
    if name != "Bash":
        return ""
    command = str(given.get("command") or "")
    if m := _EVENT_LOG.search(command):
        return _EVENTS.get(m[1], "event")
    if _SHEET.search(command):
        return "event"
    if _TASK.search(command):
        return "task"
    if (_INTO.search(command) or _CHANGES.search(command)) and (_PLACE.search(command) or cwd and _place(cwd, None, mind)):
        return "event" if "events.jsonl" in command else "note"
    return ""


def check(daemon: Any, tool: str, given: Any, cwd: Optional[str] = None) -> Optional[str]:
    """Why this tool call may not go ahead in the running turn. ``""``: they have asked for that note.
    ``None``: it notes nothing, or the turn isn't such a one."""
    if not knows(daemon) or not kind(tool, given, cwd=cwd, mind=daemon.cfg.mind_dir):
        return None
    if tool.rsplit("__", 1)[-1] != "append_note" or given.get("asked_to_note") is not True:
        return REFUSED
    said = [*getattr(daemon, "_turn_inbound", ())]
    return "" if daemon._calls.private.said(str(given.get("reason") or ""), said) else NOT_SAID


def told(daemon: Any, tool: str, given: Any, why: Optional[str]) -> None:
    """Into the logs: that there was something, and of which kind."""
    if why is None:
        return
    what = kind(tool, given, mind=daemon.cfg.mind_dir) or "note"
    daemon.events.emit("private_note_refused" if why else "private_note_asked_for", what=what)
    log.info("calls: something private was %s: %s", "not noted" if why else "noted because they asked", what)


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
    """The PreToolUse hook of a job that was begun in such a turn."""

    async def hook(input_data: dict[str, Any], _tool_use_id: Any, _context: Any) -> dict[str, Any]:
        tool, given, cwd = input_data.get("tool_name") or "", input_data.get("tool_input"), input_data.get("cwd")
        if not (what := kind(tool, given, cwd=cwd, mind=daemon.cfg.mind_dir)):
            return {}
        daemon.events.emit("private_note_refused", what=what)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": REFUSED_JOB}}

    return hook
