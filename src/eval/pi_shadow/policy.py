"""What becomes of a tool call the shadow makes. Everything is refused or made
up here unless it is on one of two short lists, so a tool that is added later
does nothing until somebody puts it there.

* ``PI_READS``: pi's own ``read``, ``grep``, ``find`` and ``ls`` really run,
  outside the places in :func:`readable`.
* ``REAL_TOOLS``: Alice's tools that only look something up.

For all others: if Speaking made the same call in this turn, the shadow gets that
result. If not:

* a shell command that only looks really runs, locked in (:mod:`.shell`);
* what acts (a message, a note, an edit, a job in the background) is made up, as
  if all had gone well. Nothing happens;
* what would have told the model something says "Not available.".

The record says which it was (``how``).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Collection, Mapping, Optional, Sequence

from kernels.session_import.conversation import ToolCall
from kernels.session_import.tools import from_pi
from kernels.tool_bridge import HARNESS_SERVER

from .loops import CLOSED, LoopGuard
from .shell import CHAT_SENT, UNAVAILABLE, Ran, Shell, named_files
from .withheld import withheld, within

#: The version of the test's rules: what a call gets back, and when a turn ends.
#: Raise it when turns from before and after a change can't be compared.
#: 1: until #1150. 2: a loop is ended (:mod:`.loops`). 3: the shell really looks,
#: and what isn't there says so; before, both were "(no output)".
RULES = 3

PI_READS = frozenset({"read", "grep", "find", "ls"})
PI_ACTS = frozenset({"bash", "edit", "write"})
REAL_TOOLS = frozenset({"mcp__alice__search_notes"})
#: Claude Code's own tools that only look, and which argument says where.
CLAUDE_READS = {"Read": "file_path", "Grep": "path", "Glob": "path"}

#: How much of a command's output the model gets: pi the end, Claude Code the beginning.
PI_LINES, PI_BYTES, CLAUDE_CHARS = 2000, 50 << 10, 30_000
#: Claude Code doesn't call it an error when these find nothing.
_NOTHING_FOUND = re.compile(r"(?:^|[|;&\s])(?:[ef]?grep|rg|find|diff|test|\[)\s[^|;&]*$")

SEND = "mcp__alice__send_message"
REACT = "mcp__alice__react"

Lookup = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class Call:
    name: str  # as pi named it
    args: dict[str, Any]
    how: str  # "real" | "replayed" | "simulated" | "unavailable" | "denied"
    result: str = ""
    call_id: str = ""
    #: A file that was read: did it change after Speaking's turn began?
    changed: Optional[bool] = None
    #: It looked at a file it believes to have changed in this turn: it saw the
    #: old one, so what it does next may be the test's fault.
    undone: bool = False
    #: Of a shell command: the programs that did not run, the files not written.
    unavailable: list[str] = field(default_factory=list)


def _text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {**_text(text), "isError": True}


def readable(path: Any, cwd: str) -> bool:
    """Whether pi may open this. Links are followed first."""
    raw = os.path.expanduser(str(path or ".").removeprefix("@"))
    full = os.path.realpath(os.path.join(cwd, raw))
    if withheld(full):
        return False
    return not os.path.exists(full) or os.path.isfile(full) or os.path.isdir(full)


#: Alice's tools that would tell the model something. Not made up.
_TELLS = re.compile(r"mcp__alice__(?:read_|list_|get_|search_|arm_state)")


def neutral(call: ToolCall) -> Optional[str]:
    """What a tool that acts says when all went well. None: it doesn't act."""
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
    if call.name == "Bash" and says_something(call):
        return CHAT_SENT
    if call.name.startswith("mcp__alice__") and not _TELLS.match(call.name):
        return "(no output)"
    return None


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


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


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
        shell: Optional[Shell] = None,
    ) -> None:
        #: The tools this run declares; nothing else is let through.
        self.offered = frozenset(offered)
        #: The tools are declared as always, but none may be used.
        self._closed = closed
        #: When Speaking's turn began. pi reads files as they are now.
        self._as_of = as_of
        self._cwd = cwd
        self._shell = shell
        #: What an edit was made up for.
        self._edited: set[str] = set()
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
            self.calls.append(self._read(name, args, call_id, args.get("path")))
        return reason

    def _read(self, name: str, args: dict[str, Any], call_id: str, path: Any) -> Call:
        return Call(name, args, "real", "", call_id, self._changed(path), self._full(path) in self._edited)

    def _full(self, path: Any) -> str:
        return os.path.realpath(os.path.join(self._cwd, os.path.expanduser(str(path or ".").removeprefix("@"))))

    def _changed(self, path: Any) -> Optional[bool]:
        full = self._full(path)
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
        if self._shell and call.name == "Bash" and not call.args.get("run_in_background"):
            if done := await self._look(name, args, call):
                return done
        if text is None:
            self.calls.append(Call(name, args, "unavailable", UNAVAILABLE))
            return _error(UNAVAILABLE)
        if call.name in ("Edit", "Write"):
            self._edited.add(self._full(call.args.get("file_path")))
        self.calls.append(Call(name, args, "simulated", text))
        return _text(text)

    async def _look(self, name: str, args: dict[str, Any], call: ToolCall) -> Optional[dict[str, Any]]:
        """The command, run where it can only look. None: that isn't possible."""
        assert self._shell
        command, cwd = str(args.get("command") or ""), self._shell_cwd()
        ran = await self._shell.run(command, cwd, self._seconds(args))
        if ran is None:
            return None
        text, is_error = self._ran(command, ran)
        files = named_files(command, cwd)
        after = [os.stat(f).st_mtime > self._as_of for f in files if os.path.isfile(f)] if self._as_of else []
        how = "simulated" if says_something(call) else "unavailable" if ran.unavailable else "real"
        undone = any(f in self._edited for f in files) or any(e in command for e in self._edited)
        self.calls.append(Call(name, args, how, text, "", any(after) if after else None, undone, ran.unavailable))
        return _error(text) if is_error else _text(text)

    # What is the harness's own: pi's words here, Claude Code's below.

    def _shell_cwd(self) -> str:
        return self._cwd

    def _seconds(self, args: Mapping[str, Any]) -> Optional[float]:
        return _number(args.get("timeout"))

    def _ran(self, command: str, ran: Ran) -> tuple[str, bool]:
        lines = ran.text.split("\n")
        kept = lines[-PI_LINES:]
        while len(kept) > 1 and len("\n".join(kept).encode()) > PI_BYTES:
            kept.pop(0)
        text = "\n".join(kept).encode()[-PI_BYTES:].decode("utf-8", "ignore")
        if ran.cut or len(text) < len(ran.text):
            text += f"\n\n[Showing the last {len(kept)} lines]"
        if ran.why or ran.code:
            return f"{text}\n\n{ran.ending or f'Command exited with code {ran.code}'}".strip(), True
        return text or "(no output)", False

    def _call(self, name: str, args: dict[str, Any]) -> ToolCall:
        return as_claude(name, args)

    def _neutral(self, call: ToolCall) -> Optional[str]:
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
    Bash, which is ours here as it is for pi."""

    def __init__(self, *, work_in: Sequence[str] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        #: Next to its directory: where its shell may stay.
        self._work_in = work_in
        self._now_in = self._cwd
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
            self.calls.append(self._read(name, args, call_id, where))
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

    def _shell_cwd(self) -> str:
        return self._now_in if os.path.isdir(self._now_in) else self._cwd

    def _seconds(self, args: Mapping[str, Any]) -> Optional[float]:
        given = _number(args.get("timeout"))
        return given / 1000 if given else None

    def _ran(self, command: str, ran: Ran) -> tuple[str, bool]:
        text = ran.text
        if len(text) > CLAUDE_CHARS or ran.cut:
            left_out = len(text) - CLAUDE_CHARS
            text = f"{text[:CLAUDE_CHARS]}\n\n... [{max(left_out, 1)} characters truncated] ..."
        if not ran.why and ran.cwd:
            # Its shell stays where a command went, within the places it may work in.
            if any(within(ran.cwd, [os.path.realpath(p)]) for p in (self._cwd, *self._work_in)):
                self._now_in = ran.cwd
            elif ran.cwd != os.path.realpath(self._cwd):
                self._now_in = self._cwd
                text += f"\nShell cwd was reset to {self._cwd}"
        if ran.why:
            return f"{text}\n{ran.ending}".strip(), True
        if ran.code and not (ran.code == 1 and _NOTHING_FOUND.search(command)):
            return f"Exit code {ran.code}\n{text}".strip(), True
        return text.strip("\n") or "(Bash completed with no output)", False

    def _neutral(self, call: ToolCall) -> Optional[str]:
        """In Claude Code's words where it has its own."""
        path = call.args.get("file_path")
        if call.name == "Edit":
            return f"The file {path} has been updated successfully."
        if call.name == "Write":
            return f"File created successfully at: {path}"
        return neutral(call)
