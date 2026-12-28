"""What becomes of a tool call the shadow makes. Everything is refused or made
up here unless it is on one of two short lists, so a tool that is added later
does nothing until somebody puts it there.

* ``PI_READS``: pi's own ``read``, ``grep``, ``find`` and ``ls`` really run,
  outside the places in :func:`readable`.
* ``REAL_TOOLS``: Alice's tools that only look something up.

For all others nothing runs. If Speaking made the same call in this turn, the
shadow gets that result. If not, it gets a short neutral one. The model is not
told; the record says which it was (``how``).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable, Collection, Mapping, Optional, Sequence

from kernels.session_import.conversation import ToolCall
from kernels.session_import.tools import from_pi
from kernels.tool_bridge import HARNESS_SERVER

from .loops import CLOSED, LoopGuard

#: The version of the test's rules: what a call gets back, and when a turn ends.
#: Raise it when turns from before and after a change can't be compared.
#: 1: until #1150. 2: a loop is ended (:mod:`.loops`).
RULES = 2

PI_READS = frozenset({"read", "grep", "find", "ls"})
PI_ACTS = frozenset({"bash", "edit", "write"})
REAL_TOOLS = frozenset({"mcp__alice__search_notes"})
#: Claude Code's own tools that only look, and which argument says where.
CLAUDE_READS = {"Read": "file_path", "Grep": "path", "Glob": "path"}

SEND = "mcp__alice__send_message"
REACT = "mcp__alice__react"

# Also Claude Code's own sessions: the real answer to this turn is in there.
_PRIVATE = re.compile(
    r"/(?:\.alice-secrets|\.ssh|\.gnupg|\.claude/projects|\.codex|\.pi|private[^/]*)(?:/|$)"
    r"|/[^/]*(?:credential|secret|token|password)[^/]*(?<!\.md)(?<!\.py)$"
    r"|/[^/]*(?:\.env|\.pem|[._-]key)(?:\.[^/.]*)?$",
    re.I,
)
_NOT_FILES = ("/proc", "/sys", "/dev", "/run")

Lookup = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class Call:
    name: str  # as pi named it
    args: dict[str, Any]
    how: str  # "real" | "replayed" | "simulated" | "denied"
    result: str = ""
    call_id: str = ""
    #: A file that was read: did it change after Speaking's turn began?
    changed: Optional[bool] = None


def _text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {**_text(text), "isError": True}


def readable(path: Any, cwd: str) -> bool:
    """Whether pi may open this. Links are followed first."""
    raw = os.path.expanduser(str(path or ".").removeprefix("@"))
    full = os.path.realpath(os.path.join(cwd, raw))
    if any(full == d or full.startswith(f"{d}/") for d in _NOT_FILES):
        return False
    if _PRIVATE.search(full):
        return False
    return not os.path.exists(full) or os.path.isfile(full) or os.path.isdir(full)


def neutral(call: ToolCall) -> str:
    """What the tool says when all went well, or that there is nothing."""
    args = call.args
    if call.name == SEND:
        return f"sent via current channel ({len(str(args.get('message') or ''))} chars)"
    if call.name == REACT:
        return f"reacted with {args.get('emoji')}"
    if call.name == "Edit":
        n = len(args["edits"]) if isinstance(args.get("edits"), list) else 1
        return f"Successfully replaced {n} block(s) in {args.get('file_path')}."
    if call.name == "Write":
        return f"Successfully wrote to {args.get('file_path')}"
    if call.name == "Agent" or (call.name == "Bash" and args.get("run_in_background")):
        return "Started in the background. The result arrives later as a new turn."
    return "(no output)"


def _words(value: Any) -> str:
    return " ".join(str(value or "").split())


def same_call(a: ToolCall, b: ToolCall, sender: Collection[str] = ()) -> bool:
    """The same call, or one whose result would be the same. When unsure: no.
    ``sender``: the names of whoever wrote the message, who is "self" as well."""
    if a.name != b.name:
        return False
    if a.name == SEND:
        # The answer only says that it went out, and where.
        here = {"self", "reply", "", *(s.lower() for s in sender)}
        to = [_words(c.args.get("recipient")).lower() for c in (a, b)]
        return to[0] == to[1] or set(to) <= here
    if a.name == "Bash":
        keys: Sequence[str] = ("command", "run_in_background")
    elif a.name == "WebFetch":
        keys = ("url",)
    else:
        drop = {"description", "timeout"}
        return _canonical(a.args, drop) == _canonical(b.args, drop)
    return all(_words(a.args.get(k)) == _words(b.args.get(k)) for k in keys)


def _canonical(args: Mapping[str, Any], drop: set[str]) -> str:
    return json.dumps({k: v for k, v in args.items() if k not in drop}, sort_keys=True, default=str)


def as_claude(name: str, args: Any) -> ToolCall:
    """pi's call in the words Speaking's session uses."""
    args = dict(args) if isinstance(args, dict) else {}
    if name == f"mcp__{HARNESS_SERVER}__BackgroundBash":
        return ToolCall("", "Bash", {**args, "run_in_background": True})
    return from_pi("", name, args)


def says_something(call: ToolCall) -> bool:
    """A call that is a message to the person: a tool's, or in the console's chat."""
    return call.name in (SEND, REACT) or (call.name == "Bash" and "status-chat" in str(call.args.get("command")))


class Policy:
    """The calls of one shadow turn: decides, answers and writes them down."""

    def __init__(
        self,
        *,
        cwd: str,
        offered: Sequence[str] = (),
        speaking: Sequence[tuple[ToolCall, str, bool]] = (),
        sender: Collection[str] = (),
        lookups: Optional[Mapping[str, Lookup]] = None,
        closed: bool = False,
        as_of: float = 0.0,
    ) -> None:
        #: The tools this run declares; nothing else is let through.
        self.offered = frozenset(offered)
        #: The tools are declared as always, but none may be used.
        self._closed = closed
        #: When Speaking's turn began. pi reads files as they are now.
        self._as_of = as_of
        self._cwd = cwd
        self._speaking = list(speaking)
        self._sender = sender
        self._lookups = {k: v for k, v in (lookups or {}).items() if k in REAL_TOOLS}
        #: pi's bash, edit and write have been replaced by ours.
        self.stand_ins_ready = False
        self.calls: list[Call] = []
        self.guard = LoopGuard()

    def _no_tools(self, name: str, args: dict[str, Any]) -> bool:
        """None at all, or none any more but to answer the person."""
        return self._closed or (self.guard.closed and not says_something(as_claude(name, args)))

    def gate(self, name: str, args: Any, call_id: str = "") -> Optional[str]:
        """Asked before pi runs any tool. None lets it through; for all but
        ``PI_READS`` that only means that :meth:`answer` is asked next."""
        args = dict(args) if isinstance(args, dict) else {}
        reason = self._refuse(name, args)
        if reason:
            self.calls.append(Call(name, args, "denied", reason, call_id))
        elif name in PI_READS:
            self.calls.append(Call(name, args, "real", "", call_id, self._changed(args.get("path"))))
        return reason

    def _changed(self, path: Any) -> Optional[bool]:
        full = os.path.join(self._cwd, os.path.expanduser(str(path or ".").removeprefix("@")))
        if not self._as_of or not os.path.isfile(full):
            return None
        return os.stat(full).st_mtime > self._as_of

    def _refuse(self, name: str, args: dict[str, Any]) -> Optional[str]:
        if name not in self.offered:
            return f"Tool {name} not found"
        if self._no_tools(name, args):
            return CLOSED
        if name in PI_READS:
            return None if readable(args.get("path"), self._cwd) else "Not readable."
        if name in PI_ACTS:
            return None if self.stand_ins_ready else "Not available."
        return None if name.startswith("mcp__") else "Not available."

    async def answer(self, name: str, args: Any) -> dict[str, Any]:
        """The result of a tool pi does not run itself."""
        args = dict(args) if isinstance(args, dict) else {}
        if name not in self.offered or name in PI_READS:
            self.calls.append(Call(name, args, "denied", "Not available."))
            return _error("Not available.")
        if name in self._lookups:
            try:
                result = await self._lookups[name](args)
            except Exception as exc:  # noqa: BLE001 — the tool's own failure
                result = _error(f"error: {type(exc).__name__}")
            found = "\n".join(str(c.get("text", "")) for c in result.get("content", ()))
            self.calls.append(Call(name, args, "real", found))
            return result
        call = self._call(name, args)
        for other, given, is_error in self._speaking:
            if same_call(call, other, self._sender):
                self.calls.append(Call(name, args, "replayed", given))
                return _error(given) if is_error else _text(given)
        text = self._neutral(call)
        self.calls.append(Call(name, args, "simulated", text))
        return _text(text)

    def _call(self, name: str, args: dict[str, Any]) -> ToolCall:
        return as_claude(name, args)

    def _neutral(self, call: ToolCall) -> str:
        return neutral(call)

    def counts(self) -> dict[str, int]:
        return dict(Counter(c.how for c in self.calls))

    def rows(self) -> list[dict[str, Any]]:
        return [asdict(c) for c in self.calls]


class ClaudePolicy(Policy):
    """The same for Claude Code. It runs its tools itself, so whatever may not
    run is refused there, by its hook (:meth:`decide`), and the result the model
    is to see is kept in ``results``; :mod:`.gateway` puts it in.

    Claude Code has no tools to search with any more, its model is told to use
    Bash, which is made up here as it is for pi. pi does have some that would
    really run, but its model searches with bash as well."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        #: By call id: text, and whether it is an error.
        self.results: dict[str, tuple[str, bool]] = {}

    async def decide(self, name: str, args: Any, call_id: str) -> bool:
        """Whether Claude Code may go on with the call. For Alice's tools that
        means that :meth:`answer` is asked next."""
        args = dict(args) if isinstance(args, dict) else {}
        reason = self._refuse(name, args)
        if reason:
            self.calls.append(Call(name, args, "denied", reason, call_id))
            self.results[call_id] = (reason, True)
            return False
        if name in CLAUDE_READS:
            where = args.get(CLAUDE_READS[name])
            self.calls.append(Call(name, args, "real", "", call_id, self._changed(where)))
            return True
        if name == "Skill":  # the text of a skill; what it says to do comes as calls
            self.calls.append(Call(name, args, "real", "", call_id))
            return True
        if name.startswith("mcp__alice__"):
            return True
        result = await self.answer(name, args)
        self.results[call_id] = (result["content"][0]["text"], bool(result.get("isError")))
        return False

    def _refuse(self, name: str, args: dict[str, Any]) -> Optional[str]:
        if name not in self.offered:
            return f"Tool {name} not found"
        if self._no_tools(name, args):
            return CLOSED
        if name not in CLAUDE_READS:
            return None
        places = [args.get(CLAUDE_READS[name])]
        if name == "Glob" and str(args.get("pattern") or "").startswith(("/", "~")):
            places.append(re.split(r"[*?\[{]", args["pattern"])[0])
        return None if all(readable(p, self._cwd) for p in places) else "Not readable."

    def _call(self, name: str, args: dict[str, Any]) -> ToolCall:
        return ToolCall("", name, args)

    def _neutral(self, call: ToolCall) -> str:
        """In Claude Code's words where it has its own."""
        path = call.args.get("file_path")
        if call.name == "Edit":
            return f"The file {path} has been updated successfully."
        if call.name == "Write":
            return f"File created successfully at: {path}"
        if call.name == "Bash" and not call.args.get("run_in_background"):
            return "(Bash completed with no output)"
        return neutral(call)
