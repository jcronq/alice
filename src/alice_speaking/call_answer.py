"""Her answer in a conversation by voice: spoken while she is still writing it.

On a call, and in the console's conversation mode, the answer is simply the text
of the turn. This handler passes it on to the web console as it comes (``speak``
on ``bridge.sock``, see ``apps/alice-console/backend/calls/bridge.py``), and that
or the browser says it sentence by sentence. When it has been said, or was cut
off, the console tells how much was heard, and that goes into the chat as one
message.

Thinking never leaves this process. If the console can't take the answer (no call
any more, calls switched off), all of it goes into the chat instead, where the
browser reads it from.

More than a sentence or two right before a tool call reaches us only as a summary
(``on_update``), and that is said then. The prompt asks her to use her tools first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import re
import time
import uuid
from typing import Any, Callable, Optional

from core.kernel import NullHandler, StreamDelta
from status_site.chat_status import describe_tool, now_iso

log = logging.getLogger(__name__)

OPEN_TIMEOUT_S = 3.0
#: A turn is stopped in the middle of a tool only after this long: what it does
#: (a message, a job) should be done or not done, and she should know which.
TOOL_TIMEOUT_S = 3.0
#: What stands in the chat for something said in private (calls/private.py in the console).
SAID = "(said in private)"
#: Tools that change nothing, so there is nothing to wait for or to tell.
_ONLY_LOOKS = frozenset({
    "Read", "Grep", "Glob", "LS", "NotebookRead", "WebSearch", "WebFetch", "ToolSearch", "TodoWrite", "Skill",
    "search_notes", "read_memory", "read_notes", "read_thoughts", "read_directive", "read_config",
    "list_workers", "arm_state", "resolve_surface",
})


class CallAnswer(NullHandler):
    op = "speak"

    def __init__(self, *, bridge: pathlib.Path, chat_log: Optional[pathlib.Path], at: str,
                 thread: Optional[str] = None, mode: str = "call") -> None:
        self.at, self.thread, self.mode = at, thread, mode
        #: The last of their messages that this turn answers: more may have joined it.
        self.last = at
        #: The caller has said more, so this turn is to end.
        self.stopped = asyncio.Event()
        #: What the turn did, for the one that takes its place.
        self.did: list[str] = []
        self._bridge, self._chat_log = bridge, chat_log
        self._id = uuid.uuid4().hex
        self._r: Optional[asyncio.StreamReader] = None
        self._w: Optional[asyncio.StreamWriter] = None
        self._messages: list[str] = [""]    # what she wrote; the last one is being written
        self._message = ""                  # the kernel's name for that one
        self._whole = True                  # …and nothing of it is missing
        self._blocks: dict[str, str] = {}   # its texts that haven't been confirmed
        self._tools: dict[str, str] = {}    # running tools that may change something
        self._elsewhere = False
        #: More for the console to know when this begins.
        self.more: dict[str, Any] = {}
        #: The console says that only they hear her (:mod:`.call_private`)…
        self.private = False
        #: …and that this has ended since this turn began,
        self.private_over = False
        #: or before it did, and no turn knows yet.
        self.was_private = False
        #: She is told something private, though the turn isn't a private one: the call is over,
        #: or somebody has come in since it was said.
        self.discreet = False
        #: She is told nothing private, but this call was at some time (:func:`.private_notes.knows`).
        self.after_private = False
        #: What they said in private on a call that is careful now (instead of ``real``).
        self.theirs: dict[str, Any] = {}
        #: Where the words go for which the chat shows ``SAID``: id of the row, text.
        self.hide: Callable[[str, str], None] = lambda _row_id, _text: None
        #: What stands as ``call_private.SAID`` in the message.
        self.real: dict[str, Any] = {}
        #: Whether this person may be, and who remembers what was private.
        self.may_be_private = False
        self.keep: Callable[..., None] = lambda _text, **_kw: None
        #: That call has ended, so nobody is there to speak to (:mod:`.call_over`).
        self.over = False
        #: What they hung up on before they had heard all of it, and what they did hear.
        self.unheard: list[tuple[str, str]] = []
        self._ended = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    @property
    def text(self) -> str:
        """All she has written."""
        return " ".join(m.strip() for m in self._messages if m.strip())

    @property
    def answered(self) -> bool:
        """Has she done what the turn asks of her?"""
        return bool(self.text)

    @property
    def wordless(self) -> bool:
        """No words of this turn go into a log, a status or the chat."""
        return self.private or self.discreet

    @property
    def taken(self) -> bool:
        """Does the console say what she writes?"""
        return self._w is not None

    @property
    def busy(self) -> bool:
        """Is a tool at work that may change something?"""
        return bool(self._tools)

    # -- to the console ----------------------------------------------------

    async def open(self) -> None:
        try:
            async with asyncio.timeout(OPEN_TIMEOUT_S):
                self._r, self._w = await asyncio.open_unix_connection(str(self._bridge))
                self._send(op=self.op, at=self.at, id=self._id, mode=self.mode, thread=self.thread, **self.more)
                taken = json.loads(await self._r.readline())
                if taken.get("ok") is not True:
                    self.over = self.mode == "call" and taken.get("over") is True
                    self._hang_up()
                elif self.mode == "call" and self.may_be_private:
                    self.private = taken.get("private") is True
                    self.was_private = taken.get("was_private") is True
                    self.real = taken["real"] if self.private and isinstance(taken.get("real"), dict) else {}
                    self.theirs = taken["theirs"] if not self.private and isinstance(taken.get("theirs"), dict) else {}
                    self.discreet = bool(self.theirs)
        except (FileNotFoundError, ConnectionRefusedError):
            self.over = self.mode == "call"    # no console, no call
            self._hang_up()
        except (OSError, ValueError, AttributeError, TimeoutError):
            self._hang_up()
        self._task = asyncio.create_task(self._see_it_through())

    def _hang_up(self) -> None:
        if self._w is not None:
            self._w.close()
        self._r = self._w = None

    def _send(self, **msg: Any) -> None:
        if self._w is not None:
            try:
                self._w.write(json.dumps(msg).encode() + b"\n")
            except (OSError, RuntimeError):
                self._hang_up()

    def _say(self, text: str) -> None:
        self._messages[-1] += text
        if not self._elsewhere:
            self._send(text=text)

    def _pause(self, **more: Any) -> None:
        self._messages[-1] += " "
        self._send(pause=True, **more)

    def elsewhere(self) -> None:
        """Something typed has joined the turn. What she writes from here on may
        be about that, and others may be listening: it is only written."""
        if not self._elsewhere and self.mode == "call":
            self._elsewhere = True
            self._send(elsewhere=True)

    # -- from the kernel ---------------------------------------------------

    def _begin(self, message: str) -> None:
        if message == self._message:
            return
        if self._whole:
            self._messages.append("")
            self._send(message=True)
        else:                               # the connection broke; it is written once more
            self._again()
        self._message, self._whole, self._blocks = message, False, {}

    def _again(self) -> None:
        self._messages[-1] = ""
        self._blocks = {}
        self._send(again=True)

    async def on_stream_delta(self, delta: StreamDelta) -> None:
        if delta.kind == "message_end":
            self._whole = True
            return
        self._begin(delta.key.rsplit(":", 1)[0])
        if delta.kind == "text" and delta.delta:
            self._blocks[delta.key] = self._blocks.get(delta.key, "") + delta.delta
            self._say(delta.delta)
        elif delta.kind == "block_end":
            self._pause()

    async def on_text(self, text: str) -> None:
        """A whole paragraph. Usually it has been said by now."""
        key = next(iter(self._blocks), None)
        got = self._blocks.pop(key) if key is not None else ""
        if not text.startswith(got):
            self._again()
            got = ""
        if text[len(got):]:
            self._say(text[len(got):])
            self._pause()

    async def on_update(self, text: str) -> None:
        """She wrote this to them, but the model hands over only a summary of it. Better than nothing."""
        self._say(text)
        self._pause()

    async def on_user_message(self, content: Any) -> None:
        self._whole = True

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        # In conversation mode the client says "Still looking." if this takes long; a call has its own words for it.
        self._pause(**({"tool": True} if self.mode == "conversation" else {}))
        if name.rsplit("__", 1)[-1] not in _ONLY_LOOKS:
            self._tools[id] = describe_tool(name, input)[0]

    async def on_tool_result(self, tool_use_id: str, content: Any, is_error: bool) -> None:
        self._whole = True
        if self.private:
            self.keep(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str))
        if is_error and self.stopped.is_set():
            return                          # broken off: it may have happened
        what = self._tools.pop(tool_use_id, None)
        if what is not None and not is_error:
            self.did.append(what)

    # -- the end -----------------------------------------------------------

    async def finish_tools(self) -> None:
        """Wait for tools that change something, but not for long."""
        until = time.monotonic() + TOOL_TIMEOUT_S
        while self.busy and time.monotonic() < until:
            await asyncio.sleep(0.02)

    def unsure(self) -> list[str]:
        return list(self._tools.values())

    def close(self, *, failed: bool = False) -> None:
        """The turn is over."""
        if self.private:
            self.keep(self.text)
        if not self._ended.is_set():
            self._send(end=True, failed=failed and bool(self.text))    # else it is tried again
            self._ended.set()

    async def _see_it_through(self) -> None:
        result: dict[str, Any] = {}
        if self._r is not None:
            try:
                result = json.loads(await self._r.readline())
            except (OSError, ValueError):
                pass
        cut = result.get("why") == "cut"
        if not cut or self._elsewhere:
            await self._ended.wait()
        if self._elsewhere or not (cut or self.stopped.is_set()):
            self._put_in_chat(self.text)
            if result.get("why") == "over" and not self._elsewhere:
                self._note_unheard(self.text, str(result.get("heard") or ""))
        else:
            self._put_in_chat(str(result.get("heard") or ""), cut=True)
        self._send(noted=True)
        self._hang_up()

    def _note_unheard(self, text: str, heard: str) -> None:
        if re.findall(r"\w+", text) != re.findall(r"\w+", heard):
            self.unheard.append((SAID, SAID if heard.strip() else "") if self.wordless else (text, heard))

    def _put_in_chat(self, text: str, **more: Any) -> None:
        if self.wordless and text.strip() and self._chat_log is not None:
            self.hide(str(more.get("id") or self._id), text.strip())
            text = SAID
        # The browser's draft of it becomes this row.
        put_in_chat(self._chat_log, text, self._id, self.at, turn_id=self._id, reply_index=0, **more)


def put_in_chat(chat_log: Optional[pathlib.Path], text: str, row_id: str, at: str, **more: Any) -> None:
    """Something she said, as a message of hers that answers the one from ``at``. "…" is how she
    stays silent: it shows that she heard it."""
    if not text.strip() or chat_log is None:
        return
    row = {"id": row_id, "from": "alice", "at": now_iso(), "text": text.strip(),
           "kind": "reply", "in_reply_to": at, **more}
    try:
        with chat_log.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        log.exception("calls: couldn't put the answer in the chat")
