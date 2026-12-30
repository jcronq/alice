"""What only one of her may do at a time: merge to master, deploy, reload.

While a fork of her session is at work (:mod:`.session_fork`) there are two of her.
Before such a command runs, whoever wants to run it takes the :class:`Lock` and keeps it
until its turn is over, because a merge is followed by a deploy and a look whether it
works. The other one is told who has it, and doesn't wait inside a tool call.

It reads commands, and a script a command runs, so it is a guard against tripping over
oneself, not a security boundary. What gets past it: a bare ``git push`` while on master,
a name put together in the shell, a script on another machine or run by a program, and
background workers, which are sessions of their own. A command that only mentions such a
thing takes the lock too; that does no harm.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

#: The live session, as opposed to the handle of a fork.
MAIN = "main"

_END = r"(?=[\s;&|\"')]|$)"
_COMMANDS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), what)
    for pattern, what in (
        (r"\bgh\b[^\n|;&]*\bpr\s+(?:-\S+\s+\S+\s+)*merge\b|/pulls/[^\s/]+/merge\b|\bmergePullRequest\b", "a merge"),
        (r"\bgit\b[^\n|;&]*\bpush\b[^\n|;&]*(?:[\s:/+\"'](?:master|main)" + _END + r"|\s--(?:all|mirror)\b)", "a push to master"),
        # On master first, then a push that doesn't say where to.
        (r"\bgit\b[^\n|;&]*\b(?:checkout|switch)\s+(?:master|main)" + _END + r"[\s\S]*\bgit\b[^\n|;&]*\bpush\b", "a push to master"),
        (r"\balice-(?:deploy|update|migrate|release|hotswap-sync)\b", "a deploy"),
        (r"\breload-requested\b", "a reload"),
        (r"\balice-(?:up|down|speaking-bounce)\b|\bs6-(?:svc|rc|svscanctl)\b", "a restart"),
        (r"\bsystemctl\b[^\n|;&]*\b(?:re)?(?:start|stop|load|boot)\b|\bp?kill(?:all)?\b[^\n|;&]*\balice[_-]speaking\b", "a restart"),
        (r"\b(?:docker|podman)\b[^\n|;&]*\b(?:restart|start|stop|kill|up|down|(?<!-)rm)\b", "a restart"),
    )
)
_TOOLS = {"request_worker_reload": "a reload", "request_cozylobe_reload": "a reload"}
#: A script that is run: at the beginning of a command, or behind what runs it.
_RUNS = re.compile(
    r"(?:^|[\n;&|(]|\b(?:ba|z)?sh|\bpython[\d.]*|\bsource|\bexec|\bnohup|\bsudo|\btimeout\s+\S+)(?:\s+-\w+)*\s*"
    r"[\"']?([\w./~-]+\.(?:sh|bash|py))\b"
)
_CD = re.compile(r"\bcd\s+[\"']?([\w./~-]+)")
_LARGEST = 200_000


def what_is_it(tool: str, given: Any) -> str:
    """Which of these things the tool call would do, or ``""``."""
    name = tool.rsplit("__", 1)[-1]
    if name in _TOOLS:
        return _TOOLS[name]
    if not isinstance(given, dict):
        return ""
    if name in ("Write", "Edit", "write_file", "edit_file"):
        path = str(given.get("file_path") or given.get("path") or "")
        return "a reload" if path.endswith("/reload-requested") else ""
    if name == "request_host_claude":
        return _in_text(" ".join(str(v) for v in given.values()))
    if name not in ("Bash", "BackgroundBash"):
        return ""
    command = str(given.get("command") or "").replace("\\\n", " ")
    return _in_text(command) or next((what for text in _scripts(command) if (what := _in_text(text))), "")


def _in_text(text: str) -> str:
    return next((what for pattern, what in _COMMANDS if pattern.search(text)), "")


def _scripts(command: str) -> Iterator[str]:
    """What stands in the scripts it runs, as far as they are here and can be read."""
    folders = [os.path.expanduser(f) for f in _CD.findall(command)]
    for name in _RUNS.findall(command):
        name = os.path.expanduser(name)
        for path in [name] if os.path.isabs(name) else [os.path.join(f, name) for f in folders]:
            with contextlib.suppress(OSError):
                if os.path.isfile(path) and os.path.getsize(path) <= _LARGEST:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        yield fh.read().replace("\\\n", " ")


@dataclass
class Lock:
    holder: Optional[str] = None
    what: str = ""
    since: float = field(default=0.0)

    def take(self, who: str, what: str) -> str:
        """``""`` if ``who`` has it now, else why not."""
        if self.holder not in (None, who):
            return self._busy(who)
        if self.holder is None:
            self.holder, self.since = who, time.time()
        self.what = what
        return ""

    def pass_on(self, who: str, to: str) -> None:
        """What ``who`` began goes on without it, as the background command ``to``."""
        if self.holder == who:
            self.holder = to

    def release(self, who: str) -> None:
        if self.holder == who:
            self.holder, self.what = None, ""

    def _busy(self, who: str) -> str:
        other = "Your main session" if self.holder == MAIN else f"`{self.holder}`"
        text = (f"Not run: {other} is in the middle of {self.what} since {time.strftime('%H:%M', time.localtime(self.since))}, "
                "and only one of you may merge, deploy or reload at a time. This is automatic, nobody declined it. ")
        if who == MAIN:
            return text + "Don't wait for it in this turn: leave it to that one (steer_worker reaches a fork), or do it later."
        return text + "Do something else first, or wait a minute (`sleep 60`) and try again."
