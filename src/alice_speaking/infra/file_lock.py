"""A file goes to nobody but the owner without his yes to exactly that file (``docs/components/file_lock.md``).

This stands in the Signal door's proxy (:mod:`.signal_outbound_proxy`), the last place before signal-cli, so it doesn't
matter who sends: the daemon, a job, a script, or somebody who talked the model into it.

* A file for anybody else is kept here, in memory, and shown to the owner, alone, with who it is for: in the app, if there is one, and
  on Signal if no phone of his had the notification in time.
* His yes is a 👍 on that message, or a yes in answer to it. It is heard on signal-cli's own socket, where nothing we
  write can appear. Or he taps Approve in the app where he is signed in, once that is there (:mod:`core.approvals`).
* It counts for those bytes and that one recipient, once, and for a day. What goes out are the bytes that were shown.
* What isn't understood is refused. After a restart nothing is open any more.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import pathlib
import re
import secrets
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Optional

from ..wall.handover import _YES
from .signal_rpc import FILE_LOCKED, _parse_envelope

log = logging.getLogger("file_lock")

OPEN_S = 24 * 3600.0
#: So long the app has to reach a phone of his before he is asked on Signal.
APP_FIRST_S = 90.0
MAX_BYTES = 100 * 1024 * 1024
MAX_OPEN, MAX_OPEN_BYTES = 20, 400 * 1024 * 1024
#: Its own messages in the outbound log.
RPC_ID = "file-lock"
_LINE = 64 * 1024 * 1024

_FILES = ("attachment", "attachments")
_ELSEWHERE = ("groupId", "groupIds", "username", "usernames", "noteToSelf")
_WITH_FILE = {"account", "message", "recipient", "recipients", "groupId", *_FILES, "textStyle", "textStyles"}
#: What a message may have besides. Not here: quoteAttachment(s) and previewImage, which read a file.
_TEXT = _WITH_FILE | {
    *_ELSEWHERE, "mention", "mentions", "quoteTimestamp", "quoteAuthor", "quoteMessage", "quoteMention", "quoteMentions", "quoteTextStyle", "quoteTextStyles",
    "previewUrl", "previewTitle", "previewDescription", "sticker", "editTimestamp", "storyTimestamp", "storyAuthor", "viewOnce", "endSession", "notifySelf"}
#: Every other call that can't carry a file. Whatever isn't here is refused: uploadStickerPack, addDevice, one that is new.
_NO_FILE = frozenset({
    "version", "listAccounts", "listContacts", "listDevices", "listGroups", "listIdentities", "listStickerPacks", "listCalls", "getUserStatus", "getAttachment",
    "getAvatar", "getSticker", "sendReaction", "sendTyping", "sendReceipt", "sendPollCreate", "sendPollVote", "sendPollTerminate", "sendMessageRequestResponse",
    "sendSyncRequest", "sendContacts", "remoteDelete", "updateGroup", "updateProfile", "updateContact", "updateConfiguration", "removeContact", "joinGroup",
    "quitGroup", "block", "unblock", "trust", "startCall", "acceptCall", "hangupCall", "rejectCall"})

_NO = re.compile(r"(?:no|nope|don'?t|do not|stop|never)\b.*", re.I | re.S)
_TONES = dict.fromkeys([0xFE0F, *range(0x1F3FB, 0x1F400)])


@dataclass(eq=False)
class Held:
    """One file that waits for his yes."""

    id: str
    to: str                                     # an address, or "group:<id>"
    who: str                                    # the same, in words
    name: str
    sha256: str
    data: bytes = field(repr=False)
    params: dict[str, Any] = field(repr=False)  # the message it belongs to, without files
    until: float
    members: Optional[frozenset[str]] = None    # of the group, when he was asked
    asked: int = 0                              # the Signal time of the question, if it was asked there
    signal_at: float = float("inf")             # when it is asked there, if it wasn't
    request: str = ""                           # the same question in the app


class Refused(ValueError):
    pass


def _list(value: Any) -> list[Any]:
    return [] if value is None or value is False else value if isinstance(value, list) else [value]


def _plain(text: Any, most: int) -> str:
    """Somebody else's words inside a sentence of ours."""
    flat = " ".join("".join(c if c.isprintable() else " " for c in str(text)).replace('"', "'").split())
    return flat if len(flat) <= most else flat[: most - 1] + "…"


def _read(source: Any) -> tuple[str, bytes]:
    """Name and bytes of an attachment, given as signal-cli takes it: a path or a ``data:`` address."""
    if not isinstance(source, str) or not source:
        raise Refused("a file can't be read")
    if source[:5].lower() == "data:":
        head, comma, body = source[5:].partition(",")
        named = re.search(r";filename=([^;,]+)", head)
        if not comma or not head.endswith(";base64"):
            raise Refused("a file can't be read")
        try:
            name, data = named[1] if named else "file", base64.b64decode(body, validate=True)
        except binascii.Error:
            raise Refused("a file can't be read") from None
    else:
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            with open(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise Refused("a file can't be read")
                name, data = os.path.basename(source), f.read(MAX_BYTES + 1)
        except (OSError, ValueError) as exc:
            raise Refused(f"a file can't be read ({type(exc).__name__})") from None
    if not data or len(data) > MAX_BYTES:
        raise Refused("a file is empty or larger than 100 MB")
    # The outbox puts 32 characters before the name.
    return re.sub(r"[^\w.-]+", "_", re.sub(r"^[0-9a-f]{32}-", "", name), flags=re.ASCII)[-80:] or "file", data


def _uri(held: Held) -> str:
    kind = mimetypes.guess_type(held.name)[0] or "application/octet-stream"
    return f"data:{kind};filename={held.name};base64,{base64.b64encode(held.data).decode()}"


class FileLock:
    """``owner``: his number and his Signal account id. ``name_of``: what an address is called. ``box``: where the app's
    questions are (:mod:`core.approvals`), if there is one."""

    def __init__(self, owner: Iterable[str], name_of: Callable[[str], str] = lambda address: "", *, box: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        owner = [o.strip() for o in owner if o.strip()]
        self._numbers = [o for o in owner if o.startswith("+")]
        self._ids = [o for o in owner if not o.startswith("+")]
        self._name_of, self._box, self._clock = name_of, box, clock
        self._open: dict[str, Held] = {}
        self._work: set[asyncio.Task[Any]] = set()
        #: Hands a call to signal-cli and gives its answer. Set by the proxy.
        self.forward: Callable[[dict[str, Any]], Awaitable[Any]] = self._nowhere
        if not owner:
            log.error("nobody is named in SIGNAL_FILE_LOCK_OWNER: no file goes to anybody")

    @staticmethod
    async def _nowhere(call: dict[str, Any]) -> Any:
        raise ConnectionError("no signal-cli")

    # -- a call that wants to go out ------------------------------------------------

    async def stops(self, call: Any) -> Optional[dict[str, Any]]:
        """The answer to a call that doesn't go out as it is, or None: it may."""
        try:
            why = await self._why(call)
        except Refused as exc:
            why = f"Not sent: {exc}."
        except Exception as exc:  # noqa: BLE001 — unsure is a no
            log.error("a call couldn't be judged: %s", type(exc).__name__)
            why = "Not sent: the file lock couldn't judge it."
        if not why:
            return None
        return {"jsonrpc": "2.0", "id": call.get("id") if isinstance(call, dict) else None, "error": {"code": FILE_LOCKED, "message": why}}

    async def _why(self, call: Any) -> str:
        method, params = call.get("method"), call.get("params")
        params = {} if params is None else params
        if not isinstance(params, dict):
            raise Refused("it can't be read")
        if method != "send":
            if method not in _NO_FILE or any("avatar" in str(k).lower() and k != "removeAvatar" for k in params):
                raise Refused(f"{_plain(method, 30)} could carry a file past the lock")
            if method == "remoteDelete" and self._is_question(params.get("targetTimestamp")):
                raise Refused("the question about a file stays as it is")
            return ""
        if odd := set(params) - _TEXT:
            raise Refused(f"{', '.join(sorted(_plain(k, 30) for k in odd))[:100]} could carry a file past the lock")
        if self._is_question(params.get("editTimestamp")):
            raise Refused("the question about a file stays as it is")
        files = [f for name in _FILES for f in _list(params.get(name))]
        if not files:
            return ""
        people = [r for name in ("recipient", "recipients") for r in _list(params.get(name))]
        elsewhere = [params[k] for k in _ELSEWHERE if params.get(k)]
        if not all(isinstance(p, str) and p for p in people):
            raise Refused("it can't be read whom the file is for")
        if people and not elsewhere and all(p in (*self._numbers, *self._ids) for p in people):
            return ""
        if set(params) - _WITH_FILE:
            raise Refused("a file for somebody else goes with plain words only")
        group = params.get("groupId")
        if len(people) + len(elsewhere) != 1 or group is not None and not isinstance(group, str):
            raise Refused("a file goes to one recipient at a time")
        return await self._ask(files, f"group:{group}" if group else people[0], {k: v for k, v in params.items() if k not in _FILES})

    def _is_question(self, at: Any) -> bool:
        return at is not None and any(str(h.asked) == str(at) for h in self._open.values())

    # -- the question ------------------------------------------------------------------

    async def _ask(self, files: list[Any], to: str, params: dict[str, Any]) -> str:
        if not (self._numbers or self._ids):
            raise Refused("nobody is named who could say yes")
        self._sweep()
        read = [await asyncio.to_thread(_read, f) for f in files]
        who, members = await self._place(to)
        for i, (name, data) in enumerate(read):
            digest = hashlib.sha256(data).hexdigest()
            if any(h.to == to and h.sha256 == digest for h in self._open.values()):
                continue                               # he has been asked
            if len(self._open) >= MAX_OPEN or sum(len(h.data) for h in self._open.values()) + len(data) > MAX_OPEN_BYTES:
                raise Refused("too many files are waiting for a yes")
            held = Held(secrets.token_hex(8), to, who, name, digest, data, dict(params), self._clock() + OPEN_S, members)
            if i:
                held.params["message"] = ""            # the words go with the first file
            self._open[held.id] = held
            try:
                if not await self._ask_in_the_app(held):
                    await self._ask_on_signal(held)
            except Exception:
                del self._open[held.id]
                raise Refused("the question about it couldn't be asked") from None
        return (f"Not sent yet. A file needs a yes first, and the question whether it may go to {who} has been asked. After the yes it goes out by itself, "
                "together with the words of this message. Don't send it again.")

    @staticmethod
    def _question(held: Held) -> str:
        words = _plain(held.params.get("message") or "", 200)
        return f"May I send this to {held.who}{f', with the words “{words}”' if words else ''}? 👍 on this message, or answer yes to it."

    async def _ask_on_signal(self, held: Held) -> None:
        held.asked = _time_of(await self._say(self._question(held), held))

    async def _place(self, to: str) -> tuple[str, Optional[frozenset[str]]]:
        """What he is told about whom it is for, and who is in it if it is a group."""
        if not to.startswith("group:"):
            name = _plain(self._name_of(to), 40)
            return f"{name} ({_plain(to, 40)})" if name else f"{_plain(to, 40)}, whom I don't know", None
        got = await self.forward({"jsonrpc": "2.0", "id": RPC_ID, "method": "listGroups"})
        found = [g for g in got.get("result") or () if isinstance(g, dict) and f"group:{g.get('id')}" == to]
        if len(found) != 1:
            raise Refused("that group isn't known")
        members = frozenset(str(m.get("uuid") or m.get("number")) if isinstance(m, dict) else str(m) for m in found[0].get("members") or ())
        return f"the group “{_plain(found[0].get('name') or 'without a name', 60)}” ({len(members)} people)", members

    async def _say(self, text: str, held: Optional[Held] = None) -> Any:
        params: dict[str, Any] = {"recipients": [(self._numbers + self._ids)[0]], "message": text}
        if held is not None:
            params["attachments"] = [_uri(held)]
        return await self.forward({"jsonrpc": "2.0", "id": RPC_ID, "method": "send", "params": params})

    def _sweep(self) -> None:
        now = self._clock()
        self._open = {k: h for k, h in self._open.items() if h.until > now}

    # -- the answer ----------------------------------------------------------------------

    async def answer(self, held_id: str, sha256: str, to: str, yes: bool) -> bool:
        """The owner's answer, from a caller that knows for certain it is his. True: the file went out."""
        self._sweep()
        held = self._open.get(held_id)
        if held is None or not (held.asked or held.request) or held.sha256 != sha256 or held.to != to:
            return False
        del self._open[held_id]                        # before anything else, so it can't count twice
        if held.request:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._box.withdraw, held.request)
        if yes is not True:
            if held.asked:                             # else he has only seen the app, which shows it
                await self._tell(f"Not sent to {held.who}.")
            return False
        try:
            if held.members is not None and not (await self._place(to))[1] <= held.members:
                await self._tell(f"I didn't send {held.name}: somebody has joined {held.who} since I asked.")
                return False
            _time_of(await self.forward({"jsonrpc": "2.0", "id": RPC_ID, "method": "send", "params": {**held.params, "attachments": [_uri(held)]}}))
        except Exception as exc:  # noqa: BLE001 — never tried again by itself
            log.error("a file with a yes didn't go out: %s", type(exc).__name__)
            await self._tell(f"I can't tell whether {held.name} got to {held.who}. I won't try again by myself.")
            return False
        if held.asked:
            await self._tell(f"Sent to {held.who}.")
        return True

    async def _tell(self, text: str) -> None:
        try:
            await self._say(text)
        except Exception as exc:  # noqa: BLE001
            log.error("an answer couldn't be sent: %s", type(exc).__name__)

    # -- the same question in the app ----------------------------------------------------------

    async def _ask_in_the_app(self, held: Held) -> bool:
        """False: he can't be asked there, so ask on Signal."""
        def ask() -> Any:
            if self._box is None or not self._box.on:
                return None
            with tempfile.TemporaryDirectory() as folder:
                path = os.path.join(folder, held.name)
                with open(path, "xb") as f:
                    f.write(held.data)
                title, does = self._shown(held)
                return self._box.ask(kind=RPC_ID, title=title, does=does, text=held.params.get("message") or "", files=[path],
                                     payload={"to": held.to, "sha256": held.sha256}, minutes=int(OPEN_S // 60), look_first=True)
        try:
            request = await asyncio.to_thread(ask)
        except Exception as exc:  # noqa: BLE001
            log.warning("not asked in the app: %s", type(exc).__name__)
            return False
        if request is None:
            return False
        # At night nobody is told, and the time begins in the morning. The same here.
        held.until, held.signal_at = request.expires, request.expires - OPEN_S + APP_FIRST_S
        held.request = request.id
        return True

    @staticmethod
    def _shown(held: Held) -> tuple[str, str]:
        return "May I send a file?", f"{held.who} gets “{held.name}” on Signal, once."

    async def watch(self) -> None:
        """His answers in the app, and who has to be asked on Signal after all."""
        if self._box is not None:
            # Questions from before a restart: their files are gone, so a yes would do nothing.
            with contextlib.suppress(Exception):
                for old in await asyncio.to_thread(self._box.open_ones):
                    if old.kind == RPC_ID and not any(h.request == old.id for h in self._open.values()):
                        await asyncio.to_thread(self._box.withdraw, old.id)
        while True:
            await asyncio.sleep(2)
            self._sweep()
            for held in list(self._open.values()):
                try:
                    if held.id in self._open:
                        await self._look(held)
                except Exception as exc:  # noqa: BLE001
                    log.error("a file that waits couldn't be looked after: %s", type(exc).__name__)

    async def _look(self, held: Held) -> None:
        if held.request:
            state = await asyncio.to_thread(self._box.state, held.request)
            yes = state == "approved" and await asyncio.to_thread(self._approved, held)
            if yes or state == "declined":
                await self.answer(held.id, held.sha256, held.to, yes)
                return
            if state != "open" or not self._box.on:        # nothing that counts comes from there any more
                held.request, held.signal_at = "", 0.0
        now = self._clock()
        if held.asked or now < held.signal_at or held.request and await asyncio.to_thread(self._box.told, held.request):
            return
        held.signal_at = now + 60                          # if Signal doesn't take it, again then
        await self._ask_on_signal(held)

    def _approved(self, held: Held) -> bool:
        """The box says whether the yes is really his; here it must also fit the file, and what he was shown."""
        yes = self._box.take(held.request, kind=RPC_ID, words=lambda *_: self._shown(held))
        if yes is None:
            return False
        try:
            shown = [hashlib.sha256(pathlib.Path(f).read_bytes()).hexdigest() for f in yes.files]
            return shown == [held.sha256] and yes.payload == {"to": held.to, "sha256": held.sha256} and yes.text == (held.params.get("message") or "")
        finally:
            shutil.rmtree(yes.folder, ignore_errors=True)

    # -- hearing it on Signal ----------------------------------------------------------------

    async def listen(self, path: str) -> None:
        """Everything that comes in, on signal-cli's socket. It waits for whoever reads here, so nothing else is done meanwhile."""
        while True:
            writer = None
            try:
                reader, writer = await asyncio.open_unix_connection(path, limit=_LINE)
                while line := await reader.readline():
                    if (found := self._heard(line)) is not None:
                        held, yes = found
                        task = asyncio.create_task(self.answer(held.id, held.sha256, held.to, yes))
                        self._work.add(task)
                        task.add_done_callback(self._work.discard)
            except (OSError, ValueError) as exc:
                log.info("not listening for a yes: %s", type(exc).__name__)
            finally:
                if writer is not None:
                    writer.close()
            await asyncio.sleep(1)

    def _heard(self, line: bytes) -> Optional[tuple[Held, bool]]:
        """The file this message answers about, and whether it is a yes."""
        try:
            got = json.loads(line)
            if got.get("method") != "receive":
                return None
            params = got["params"]
            raw = params.get("envelope") or params["result"]["envelope"]
            data = raw.get("dataMessage")
            if not self._is_owner(raw) or not data or data.get("groupInfo") or data.get("groupV2"):
                return None
            env = _parse_envelope(json.dumps({"envelope": raw}))
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if env is None:
            return None
        if (r := env.reaction) is not None:
            at, authors, emoji = r.target_timestamp, r.target_authors, r.emoji.translate(_TONES)
            yes = None if r.removed else {"👍": True, "👎": False}.get(emoji)
        else:
            at, authors, words = env.quote_timestamp, (env.quote_author,), env.body.strip().rstrip(".!👍 ")
            yes = True if _YES.fullmatch(words) else False if _NO.fullmatch(words) else None
        if yes is None or not at or any(a in (*self._numbers, *self._ids) for a in authors):
            return None
        held = next((h for h in self._open.values() if h.asked == at), None)
        return None if held is None else (held, yes)

    def _is_owner(self, env: dict[str, Any]) -> bool:
        """His number and his account id: whatever is there of both must be his."""
        number, uuid = env.get("sourceNumber"), env.get("sourceUuid")
        if number and number not in self._numbers or uuid and self._ids and uuid not in self._ids:
            return False
        return bool(number or uuid and uuid in self._ids)


def _time_of(answer: Any) -> int:
    """When signal-cli sent it, or it wasn't sent."""
    at = (answer.get("result") or {}).get("timestamp") if isinstance(answer, dict) and "error" not in answer else None
    if not isinstance(at, int) or isinstance(at, bool) or at <= 0:
        raise ConnectionError("signal-cli didn't send it")
    return at


__all__ = ["FileLock", "Held", "RPC_ID"]
