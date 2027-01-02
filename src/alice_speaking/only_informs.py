"""Only one of her talks: a fork of her session informs that one, and reaches nobody.

While a fork (:mod:`.session_fork`) deals with a finished job, the main session may be in the
middle of a conversation. If both speak, whoever listens hears two of her. So what a fork
wants to say is refused at every exit and kept as a suggestion (:class:`Tell`): it stands in the
fork's record, and the main session decides whether, when and how it is said.

* **Messages** (``send_message``, ``react``): ``SpeakingDaemon._send_message`` and ``_react``,
  and the fork's own outbox is closed (:meth:`.pipeline.outbox.OutboxRouter.closed`).
* **Other tools and shell commands**: :func:`exit_of`, asked by the tool gate of the fork and of
  the background workers it starts.
* **Our own commands** (``status-chat``, ``status-reply``) refuse by themselves when
  :data:`FORK_ENV` is set, so also from inside a script or a program. The variable is in the
  environment of the fork, of its background commands and of its workers.

A conversation's own session (:mod:`.talk_session`) is the one that talks there; none of this is for it.

What gets past :func:`exit_of`: a command put together in the shell, or a program that sends by itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .one_at_a_time import scripts
from .outbound_privacy import OutboundRefused

#: Keep in sync with ``status_site.cli.FORK_ENV``.
FORK_ENV = "ALICE_FORK"

NOW, SOON, LATER = "now", "soon", "later"

#: Tools that end at a person. ``send_message`` and ``react`` say no themselves: they keep the words.
_TOOLS = {
    "call_person": "a call", "end_call": "a call", "conversation_audio": "something played to them",
    "answer_in_chat": "a message in the chat", "PushNotification": "a notification",
    # What they asked for comes to them, or they are told when it is there (media/desk.py).
    "send_book": "a book", "add_film_or_series": "the news that it's there",
}
#: Where a command begins, with what may stand before its name.
_AT = r"(?:^|[;&|(\n`]|\b(?:then|do|else|exec|nohup|sudo|xargs|env|time)\s)\s*(?:\w+=\S*\s+)*[\"']?(?:[\w.~${}/-]*/)?"
_COMMANDS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), what)
    for pattern, what in (
        (_AT + r"status-(?:chat|reply)\b", "a message in the chat"),
        (_AT + r"page\s+reply\b", "an answer on a page"),
        (_AT + r"notify[\"']?\s", "a Signal message"),
        (r"\bsignal-cli\b[^\n|;&]*\s(?:send\w*|startCall)\b", "a Signal message"),
        (r"/api/v1/rpc\b[\s\S]*\bmethod\b\W{1,12}(?:send\w*|startCall)\b"
         r"|\bmethod\b\W{1,12}(?:send\w*|startCall)\b[\s\S]*/api/v1/rpc\b", "a Signal message"),
        (r"\bgog\b[^\n|;&]*\b(?:gmail|mail)\b[^\n|;&]*\s(?:send|reply|forward)\b", "an e-mail"),
        (_AT + r"(?:sendmail|msmtp|mailx?|mutt)\s", "an e-mail"),
        (r"\bgh\b[^\n|;&]*\b(?:issue|pr)\s+(?:comment|review)\b", "a comment on GitHub"),
        (r"\bgh\s+api\b[^\n|;&]*/comments\b[^\n|;&]*\s(?:-[fFX]|--(?:raw-)?field|--method|--input)\b", "a comment on GitHub"),
        (r">>?\s*[\"']?\S*/\.chat[\w-]*\.jsonl\b", "a message in the chat"),
    )
)
_IN_WORDS = re.compile(r"\b(?:status-(?:chat|reply)|notify)\s", re.I)
_CHAT_FILES = re.compile(r"/\.chat[\w-]*\.jsonl$|/status/threads/[^/]+\.jsonl$")

#: The end of a record: ``TELL robin [soon]: The boats are counted.`` In capitals the brackets may be
#: missing, or how urgent it is: ``TELL Robin now: …``, ``TELL Robin: …``. A line that isn't recognised
#: stays in the record as mere words, and whoever should have heard of it doesn't.
_LEAD, _END = r"^[ \t>*_-]*", r"[ \t*_]*:[ \t*_]*"
_TELL = re.compile(
    _LEAD + r"(?:(?i:TELL)[ \t]+(?P<to>[^\n\[\]]{1,80}?)[ \t]*\[(?P<when>(?i:now|soon|later))\]"
    r"|TELL[ \t]+(?P<bare_to>[^\n\[\]:]{1,80}?)(?:[ \t]+\(?(?P<bare_when>(?i:now|soon|later))\)?)?)" + _END, re.M)


_TELLING = re.compile(r"\b(?:tell|message|text|notify|inform)[ \t]+(?!nobody\b|no[ \t]one\b|you\b|me\b|of\b|is\b|was\b|in\b)[\w*`]+"
                      r"|\blet[ \t]+[\w*`]+[ \t]+know\b|\bshould[ \t]+(?:hear|know)\b", re.I)


@dataclass(frozen=True)
class Tell:
    """What a fork thinks somebody should hear. ``when`` is ``""`` if it didn't say how urgent it is."""

    to: str
    text: str
    when: str = SOON

    def __str__(self) -> str:
        return f"to {self.to or 'whoever is waiting for it'}{f' ({self.when})' if self.when else ''}: \"{self.text}\""


def refusal(what: str) -> str:
    return (f"Not sent: {what} would reach a person, and only your main session talks to people. This is automatic, nobody "
            "declined it, and there is no other way round it from here. It gets what you wanted to say with your record. "
            "Go on with the work, and at the end of your last text write a line `TELL <name> [now|soon|later]: <the text>`.")


class OnlyInforms(OutboundRefused):
    """``what`` doesn't go out, because a fork wanted to send it."""

    def __init__(self, what: str) -> None:
        super().__init__("a copy of her talks to nobody", "")
        self.for_alice = refusal(what)


def exit_of(tool: str, given: Any) -> str:
    """How this tool call would reach a person, or ``""``."""
    name = tool.rsplit("__", 1)[-1]
    if name in _TOOLS:
        return _TOOLS[name]
    if not isinstance(given, dict):
        return ""
    if name in ("Write", "Edit", "write_file", "edit_file"):
        path = str(given.get("file_path") or given.get("path") or "")
        return "a message in the chat" if _CHAT_FILES.search(path) else ""
    if name == "request_host_claude":                  # words, not a command
        task = " ".join(str(v) for v in given.values())
        return _in_text(task) or ("a message" if _IN_WORDS.search(task) else "")
    if name not in ("Bash", "BackgroundBash"):
        return ""
    command = str(given.get("command") or "").replace("\\\n", " ")
    return _in_text(command) or next((what for text in scripts(command) if (what := _in_text(text))), "")


def _in_text(text: str) -> str:
    return next((what for pattern, what in _COMMANDS if pattern.search(text)), "")


def read(words: str) -> tuple[str, list[Tell]]:
    """A fork's last text: the record, and what it thinks should be said."""
    found = list(_TELL.finditer(words))
    if not found:
        return words, []
    ends = [m.start() for m in found[1:]] + [len(words)]
    tells = [Tell((m["to"] or m["bare_to"]).strip(" `*_"), text, (m["when"] or m["bare_when"] or SOON).lower())
             for m, end in zip(found, ends) if (text := words[m.end():end].strip())]
    return words[: found[0].start()].rstrip(), tells


def speaks_of_telling(words: str) -> bool:
    """Might a record hold something for somebody that :func:`read` didn't recognise? Better asked once
    too often than lost without a sound. "Told him already" and "nobody needs to hear" aren't meant."""
    return bool(_TELLING.search(words))


__all__ = ["FORK_ENV", "LATER", "NOW", "SOON", "OnlyInforms", "Tell", "exit_of", "read", "refusal", "speaks_of_telling"]
