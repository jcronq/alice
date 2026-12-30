"""Commands of the admin session, or of a job of hers, that would reach somebody else.

This recognises the usual ones and says what to do instead. It is no wall: a program can send by itself. For Signal
the wall is :mod:`..infra.signal_door`, which every program has to go through.
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Callable

from ..only_informs import exit_of

#: Recognised by :func:`.only_informs.exit_of`, and only ever hers or a home admin's.
_THEIR_OWN = frozenset({"a call", "something played to them", "a notification"})
_CHAT_OF = re.compile(r"/status/threads/([^/\s\"']+)\.jsonl")
#: Text for a command. In quotes, or without anything the shell would run in it, it is only that.
_HERE = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)^[ \t]*\2[ \t]*$", re.S | re.M)
_NAMES = {"notify", "status-chat", "status-reply"}


def _without_texts(command: str) -> str:
    def cut(m: re.Match[str]) -> str:
        if not m[1] and re.search(r"[$`]\(?", m[4]):
            raise ValueError("something may be run in it")
        return m[3]

    return _HERE.sub(cut, command)


def _calls(command: str) -> list[list[str]]:
    """The words of each simple command. Raises ``ValueError`` if it can't be read."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n`")
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    out: list[list[str]] = [[]]
    for word in lexer:
        if word and set(word) <= set("();<>|&\n`"):
            out.append([])
        else:
            out[-1].append(word)
    return out


def _goes_to(words: list[str]) -> list[str] | None:
    """To whom one of our own commands goes ("" is the owner's own chat). ``None``: it isn't one of them, or can't be told."""
    while words and re.fullmatch(r"\w+=.*", words[0]):
        words = words[1:]
    name = words[0].rsplit("/", 1)[-1] if words else ""
    if name not in _NAMES or any(w.startswith("$") for w in words[:3]):
        return None
    if name == "notify":
        return [next((w for w in words[1:] if not w.startswith("-")), "?")]
    to = [w.split("=", 1)[1] for w in words if w.startswith("--thread=")]
    to += [b for a, b in zip(words, words[1:]) if a == "--thread"]
    return None if any("$" in x for x in to) else to or [""]


def outside(tool: str, given: Any, is_home: Callable[[str], bool]) -> str:
    """What this call would send past the wall, or "". ``is_home``: is that name a home admin's?"""
    what = exit_of(tool, given)
    if not what or what in _THEIR_OWN:
        return ""
    if tool.rsplit("__", 1)[-1] in ("Write", "Edit", "write_file", "edit_file"):
        thread = _CHAT_OF.search(str(given.get("file_path") or given.get("path") or ""))
        return what if thread is not None and not is_home(thread[1]) else ""
    if tool != "Bash":
        return what
    try:
        sends = [_goes_to(words) for words in _calls(_without_texts(str(given.get("command") or "")))
                 if words and exit_of("Bash", {"command": shlex.join(words)})]
    except ValueError:
        return what
    if not sends or any(to is None for to in sends):
        return what
    return "" if all(not x or is_home(x) for to in sends for x in to or ()) else what


REFUSED = (
    "Not run: {what} would go to somebody who isn't a home admin, and from here nothing does. Hand over the exact words "
    "with the tool hand_over(to, text); your public self says them."
)
