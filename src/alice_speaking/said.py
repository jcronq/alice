"""What each of her has told whom, so that nobody hears it twice.

While a fork of her session is at work (:mod:`.session_fork`) there are two of her, and what
one says the other doesn't know. Every message goes through here first, whichever way it
goes out: ``send_message``, and ``status-chat`` in a shell.

Somebody is only ever told what was said **to the very person** it is writing to. So nothing
gets from one chat into another this way.

In memory only. After a restart it is empty; a fork that goes on then has its own session.
"""

from __future__ import annotations

import re
import shlex
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .one_at_a_time import MAIN

KEEP = 300
#: The main session answers people who are waiting. It is only held back if it is about to say
#: what the fork has just said: so many of the longer words are the same.
SAME = 0.6
_WORD = re.compile(r"\w{4,}")
_STATUS_CHAT = re.compile(r"(?:^|[;&|\n(]\s*)(?:[\w./~-]*/)?status-chat\s")
UNREADABLE = "(a message in the console's chat)"


@dataclass(eq=False)
class Line:
    n: int
    by: str
    #: Principal id, or the address where it isn't one person.
    to: str
    text: str
    at: float = field(default_factory=time.time)
    known: set[str] = field(default_factory=set)

    def __str__(self) -> str:
        return f"{time.strftime('%H:%M', time.localtime(self.at))}: {_short(self.text)}"


class Said:
    def __init__(self) -> None:
        self._lines: deque[Line] = deque(maxlen=KEEP)
        self._n = 0
        self._began: dict[str, int] = {}

    def now(self) -> int:
        """What is said after this isn't in a copy of the session made now."""
        return self._n

    def begin(self, who: str, at: int) -> None:
        """The fork ``who`` knows everything that was said up to ``at``."""
        self._began[who] = at

    def end(self, who: str) -> None:
        self._began.pop(who, None)

    def add(self, by: str, to: str, text: str) -> Line:
        """Noted before it goes out, so that two at the same moment see each other."""
        self._n += 1
        line = Line(self._n, by, to, text)
        self._lines.append(line)
        return line

    def drop(self, line: Line) -> None:
        """It didn't go out."""
        if line in self._lines:
            self._lines.remove(line)

    def news(self, who: str, to: str) -> list[Line]:
        """What the other one has told ``to`` and ``who`` doesn't know. Known from now on."""
        began = self._began.get(who, 0)
        # A fork that is over has told the main session in its record, and the other way
        # round nothing one fork said is news to the next: it began later.
        out = [x for x in self._lines if x.to == to and x.by != who and x.n > began and who not in x.known]
        for line in out:
            line.known.add(who)
        return out

    def by(self, who: str) -> list[Line]:
        return [x for x in self._lines if x.by == who]

    def hold(self, who: str, to: str, text: str) -> list[Line]:
        """What ``who`` has to know before it says ``text``. Empty: go ahead. Asked again,
        it knows, and may go ahead."""
        if who == MAIN and not any(
            _same(text, x.text) for x in self._lines if x.to == to and x.by != who and who not in x.known
        ):
            return []
        return self.news(who, to)


def refusal(lines: Iterable[Line], *, quote: bool) -> str:
    """The tool's answer when a message was held back."""
    said = "\n".join(f"- {x}" for x in lines) if quote else "- (not shown here, because others may be listening)"
    return ("Not sent yet: they have NOT got your message. Meanwhile the other part of you has told the same person:\n" + said +
            "\nIf that isn't what you were about to say, send yours again now, without what they know already. "
            "Leave it only if they have been told all of it.")


def in_command(command: str) -> Optional[tuple[Optional[str], str]]:
    """``(thread, text)`` of the ``status-chat`` in a shell command, else ``None``."""
    m = _STATUS_CHAT.search(command or "")
    if m is None:
        return None
    try:
        lexer = shlex.shlex(command[m.end():], posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        args = []
        for word in lexer:
            if word and set(word) <= set("();<>|&"):
                break
            args.append(word)
    except ValueError:
        return None, UNREADABLE
    thread, texts, i = None, [], 0
    while i < len(args):
        word, _, value = args[i].partition("=")
        if word == "--react" or args[i] in ("--help", "-h"):
            return None
        if word in ("--thread", "--attach") or args[i] == "-a":
            if not value and args[i] in ("--thread", "--attach", "-a"):
                i += 1
                value = args[i] if i < len(args) else ""
            thread = value if word == "--thread" else thread
        elif args[i] not in ("--status", "--"):
            texts.append(args[i])
        i += 1
    text = " ".join(texts)
    return thread, UNREADABLE if not text or "$(" in text or "`" in text else text


def _same(a: str, b: str) -> bool:
    x, y = ({w.lower() for w in _WORD.findall(t)} for t in (a, b))
    return min(len(x), len(y)) >= 3 and len(x & y) >= SAME * min(len(x), len(y))


def _short(text: str, limit: int = 400) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
