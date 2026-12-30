"""What is left of a call when it is over.

Somebody says one thing more and hangs up, or hangs up while she is still busy with what
they asked. Then there is nobody to speak to, and she answers in writing: in that person's
own Signal chat, with ``send_message``, or not at all if there is nothing to say
(``turn.call_over.md.j2``). Her turn is such a one (:class:`Afterwards`) if

* the message says so (``call: over``, from the console by way of the status page),
* the console says so when the turn begins, or
* she was speaking, or about to, when they hung up. That turn is over or doesn't know, so it
  gets a second one, by a surface (:func:`drop_unheard`): she decides whether the rest matters.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import pathlib
import re
import time
import uuid
from typing import Any, Optional

from .call_answer import CallAnswer
from .domain.principals import PrincipalRecord

log = logging.getLogger(__name__)

#: They were on the phone a moment ago. This long after it, night is night again.
AWAKE_S = 3600.0


class Afterwards(CallAnswer):
    """Nothing she writes is passed on. What counts is what she sends."""

    def __init__(self, *, who: PrincipalRecord, addresses: list[str], **about: Any) -> None:
        super().__init__(**about)
        self.who, self._addresses = who, addresses
        #: They have got a message.
        self.sent = False
        #: What they said last was private, and the console can't say what it was.
        self.lost = False
        self._failed = False

    async def open(self) -> None:
        pass

    def elsewhere(self) -> None:
        pass

    def _send(self, **_msg: Any) -> None:
        pass

    @property
    def answered(self) -> bool:
        """Saying nothing is fine. But a turn that broke off runs again, unless they would get it twice."""
        return self.sent or not self._failed

    def is_theirs(self, transport: str, address: str) -> bool:
        return transport == "signal" and address in self._addresses

    @property
    def awake(self) -> bool:
        try:
            return time.time() - dt.datetime.fromisoformat(self.at).timestamp() < AWAKE_S
        except ValueError:
            return False

    def close(self, *, failed: bool = False) -> None:
        if self._ended.is_set():
            return
        self._failed = failed
        self._ended.set()
        if not failed and not self.sent and len(re.findall(r"\w+", self.text)) > 0:
            log.warning("calls: what she wrote after the call wasn't sent, so it is in the chat")
            self._put_in_chat(self.text)


def drop_unheard(surface_dir: pathlib.Path, *, at: str, thread: Optional[str], name: str,
                 unheard: list[tuple[str, str]]) -> None:
    """She hears that they hung up on this. On disk, so that a restart doesn't lose it."""
    said = "\n".join(
        f"You were saying: \"{' '.join(text.split())}\"\n"
        + (f"They heard: \"{' '.join(heard.split())}\"" if heard.strip() else "They heard nothing of it.")
        for text, heard in unheard)
    whose = f"chat_thread: {thread}\nprincipal: {thread}\n" if thread else ""
    now = time.strftime("%Y-%m-%dT%H-%M-%S")
    tmp = surface_dir / f".tmp-{uuid.uuid4().hex}-call-over"
    try:
        surface_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            f"""---
priority: action
type: status-chat
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
source: speaking
{whose}message_at: {at}
input: voice
voice_mode: call
call: over
---

# The call with {name} ended before all you had to say was heard

{said}
""",
            encoding="utf-8",
        )
        os.replace(tmp, surface_dir / f"{now}-call-over-{uuid.uuid4().hex[:6]}.md")
    except OSError:
        log.exception("calls: couldn't note what wasn't heard")
