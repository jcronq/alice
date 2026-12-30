"""What only one of her may do at a time: merge to master, deploy, reload.

While a fork of her session is at work (:mod:`.session_fork`) there are two of her.
Before such a command runs, whoever wants to run it takes the :class:`Lock` and keeps it
until its turn is over, because a merge is followed by a deploy and a look whether it
works. The other one is told who has it, and doesn't wait inside a tool call.

It reads commands, so it is a guard against tripping over oneself, not a security
boundary. Background workers are sessions of their own and don't pass here.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

#: The live session, as opposed to the handle of a fork.
MAIN = "main"

_COMMANDS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), what)
    for pattern, what in (
        (r"\bgh\s+pr\s+merge\b|\bgh\s+api\b[^\n]*/pulls/\d+/merge\b", "a merge"),
        (r"\bgit\b[^\n|;&]*\bpush\b[^\n|;&]*[\s:/](?:master|main)(?=[\s;&|\"')]|$)", "a push to master"),
        (r"\balice-(?:deploy|update)\b", "a deploy"),
        (r"\breload-requested\b", "a reload"),
        (r"\bs6-svc\b|\bsystemctl\b[^\n|;&]*\b(?:re)?(?:start|stop|load)\b", "a restart"),
        (r"\b(?:docker|podman)\b[^\n|;&]*\b(?:restart|stop|up|down|rm)\b", "a restart"),
    )
)
_TOOLS = {"request_worker_reload": "a reload", "request_cozylobe_reload": "a reload"}


def what_is_it(tool: str, given: Any) -> str:
    """Which of these things the tool call would do, or ``""``."""
    name = tool.rsplit("__", 1)[-1]
    if name in _TOOLS:
        return _TOOLS[name]
    if name not in ("Bash", "BackgroundBash") or not isinstance(given, dict):
        return ""
    command = str(given.get("command") or "")
    return next((what for pattern, what in _COMMANDS if pattern.search(command)), "")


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
