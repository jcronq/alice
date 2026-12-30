"""Thin async client for signal-cli in daemon mode.

Sends go through signal-cli's JSON-RPC over HTTP. Receives come from tailing
signal-cli's stdout log (the daemon's HTTP mode has no push endpoint, and the
log is a durable record the bash bridge has proven reliable against).

Typing indicators are a heartbeat task per recipient — Signal's indicator has
a ~15s TTL, so we refresh every 10s.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import os
import pathlib
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional

import httpx

from core import secret_net

from . import signal_door, signal_net


log = logging.getLogger(__name__)

# signal-cli's message length cap (approximate). Match the bash bridge.
_CHUNK_LIMIT = 4000
_TYPING_REFRESH_SECONDS = 10

# -- Note-to-Self loop guards (see SignalRPC._allow_self_note) ----------------
# Alice sends replies to the same account she receives Note-to-Self on, so a
# naive "accept our own sync'd messages" would let her answer herself forever.
# Every guard below is independent; any one of them drops the message.
_SELF_SENT_TS_MEMORY = 512         # timestamps of our own sends to remember
_SELF_SENT_TEXT_MEMORY = 64        # recent outbound self-texts to remember
_SELF_SENT_TEXT_WINDOW_S = 120.0   # how long an outbound text counts as "ours"
_SELF_RATE_LIMIT = 5               # max accepted self-notes ...
_SELF_RATE_WINDOW_S = 60.0         # ... per this many seconds (circuit breaker)

# Timestamps of our own outbound *messages* (not reactions / typing), kept
# so the missed-reply guardrail can tell a delivery receipt for a real
# reply apart from one acking a reaction or an earlier turn's send.
_OUTBOUND_TS_MEMORY = 512

# Where signal-cli stores attachment files. Resolution order:
#   1. SIGNAL_ATTACHMENTS_DIR env var (explicit override).
#   2. ~/.local/share/signal-cli/attachments — the single ``alice`` container
#      bind-mounts the host's signal-cli data dir at the same path under $HOME.
#   3. /host-home/.local/share/signal-cli/attachments — legacy 3-service
#      layout, kept as the last-resort fallback.
_LEGACY_ATTACHMENTS_DIR = pathlib.Path(
    "/host-home/.local/share/signal-cli/attachments"
)


def _resolve_attachments_dir() -> pathlib.Path:
    override = os.environ.get("SIGNAL_ATTACHMENTS_DIR")
    if override:
        return pathlib.Path(override)
    home_dir = pathlib.Path.home() / ".local/share/signal-cli/attachments"
    if home_dir.is_dir():
        return home_dir
    return _LEGACY_ATTACHMENTS_DIR


DEFAULT_ATTACHMENTS_DIR = _resolve_attachments_dir()


#: The code of the file lock's answer (:mod:`.file_lock`): the message didn't go out, and its text says why.
FILE_LOCKED = -32050


class FileLocked(RuntimeError):
    """The file waits for the owner's yes, or may not go."""


@dataclass
class Attachment:
    """One inbound media attachment from a Signal message.

    ``path`` is a filesystem path Alice's tools can ``Read`` (image PDF,
    audio, etc. — Claude Code's Read tool handles common formats). The
    file is the raw blob signal-cli stored on disk; signal-cli generates
    the ``id`` filename and (sometimes) preserves the original
    ``filename`` and ``content_type`` from the sender.
    """

    id: str
    path: pathlib.Path
    content_type: str = "application/octet-stream"
    filename: Optional[str] = None
    size: Optional[int] = None
    # A password or key was cut out of the file.
    secret_removed: bool = False


@dataclass
class InboundReaction:
    """An emoji put on (or taken off) a message, as it came in."""

    emoji: str
    # Every address the envelope gives for the author of that message.
    target_authors: tuple[str, ...]
    target_timestamp: int
    removed: bool = False


@dataclass
class SignalEnvelope:
    timestamp: int
    source: str
    body: str
    attachments: list[Attachment] = field(default_factory=list)
    # True when this came from a Note-to-Self sync (sentMessage to our own
    # account) rather than a normal dataMessage from another account.
    from_self_sync: bool = False
    # Group chat (dataMessage.groupInfo / groupV2). ``None`` for 1:1.
    group_id: Optional[str] = None
    # Sender's profile name from the envelope (``sourceName``). Used for
    # group members the address book doesn't know.
    source_name: str = ""
    # Addresses (number and/or uuid) @mentioned in the message.
    mentions: list[str] = field(default_factory=list)
    # Author (number, else uuid) of the message this one quotes/replies to.
    quote_author: Optional[str] = None
    # Text of the quoted message (replies), truncated by the caller.
    quote_text: str = ""
    # Timestamp of that message.
    quote_timestamp: Optional[int] = None
    # Mention spans: ``{"start", "length", "number", "uuid", "name"}``.
    # Signal replaces each mention in ``body`` with U+FFFC; ``start`` /
    # ``length`` are UTF-16 code-unit offsets into ``body``.
    mention_spans: list[dict] = field(default_factory=list)
    # Group display name when the envelope carries it (newer signal-cli
    # emits ``groupInfo.groupName``); else resolved via ``listGroups``.
    group_name: str = ""
    # Set when this is a reaction, not a message: ``body`` is then empty.
    reaction: Optional[InboundReaction] = None
    # The message is its text and nothing else: no reply to something, no
    # attachment, mention, sticker or anything signal-cli may add one day.
    plain: bool = False

    @property
    def secret_removed(self) -> bool:
        """Was a password or key cut out of it (:mod:`core.secret_net`)?"""
        return secret_net.MARK in self.body or any(a.secret_removed for a in self.attachments)


def _group_target(recipient: str) -> Optional[str]:
    """Group id for a ``group:<id>`` recipient (see
    :mod:`alice_speaking.signal_group`), else ``None``."""
    if recipient and recipient.startswith("group:"):
        gid = recipient[len("group:"):].strip()
        return gid or None
    return None


def _target_params(recipient: str, *, key: str = "recipients") -> dict[str, Any]:
    """signal-cli addressing params: ``groupId`` for groups, else
    ``{key: [recipient]}``."""
    gid = _group_target(recipient)
    if gid is not None:
        return {"groupId": gid}
    return {key: [recipient]}


class SignalRPC:
    #: May whoever is speaking not write there (:meth:`alice_speaking.wall.Wall.refuses`)?
    wall: Optional[Callable[[str, str], bool]] = None
    #: Signs what goes to the Signal door (:mod:`.signal_door`), if there is one.
    door_key: Optional[bytes] = None

    def __init__(
        self,
        api: str,
        account: str,
        log_path: pathlib.Path,
        offset_path: pathlib.Path,
        note_to_self: bool = False,
    ) -> None:
        self.api = api.rstrip("/")
        self.account = account
        self.note_to_self = note_to_self
        # Loop-guard state (only used when note_to_self is on).
        self._sent_ts: collections.deque[int] = collections.deque(
            maxlen=_SELF_SENT_TS_MEMORY
        )
        self._sent_texts: collections.deque[tuple[float, str]] = collections.deque(
            maxlen=_SELF_SENT_TEXT_MEMORY
        )
        self._seen_self_ts: collections.deque[int] = collections.deque(
            maxlen=_SELF_SENT_TS_MEMORY
        )
        self._accepted_at: collections.deque[float] = collections.deque(
            maxlen=_SELF_RATE_LIMIT
        )
        # (recipient, signal timestamp ms) for every successful message
        # ``send`` — see :meth:`sent_message_timestamps`.
        self._outbound_ts: collections.deque[tuple[str, int]] = collections.deque(
            maxlen=_OUTBOUND_TS_MEMORY
        )
        self.log_path = log_path
        self.offset_path = offset_path
        # Where the net's switch is (:data:`core.secret_net.SWITCH`). None: on.
        self.net_folder: Optional[pathlib.Path] = None
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=3, read=10, write=10, pool=10)
        )
        self._typing: dict[str, asyncio.Task[None]] = {}

    async def aclose(self) -> None:
        for task in list(self._typing.values()):
            task.cancel()
        for task in list(self._typing.values()):
            with contextlib.suppress(BaseException):
                await task
        self._typing.clear()
        await self._http.aclose()

    async def wait_ready(self, timeout_seconds: float = 60.0) -> None:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout_seconds
        last_error: Optional[Exception] = None
        while loop.time() < deadline:
            try:
                await self._rpc("version", {})
                log.info("signal-cli daemon reachable at %s", self.api)
                return
            except httpx.HTTPError as exc:
                last_error = exc
            await asyncio.sleep(1)
        raise TimeoutError(
            f"signal-cli daemon not reachable at {self.api} after {timeout_seconds}s: {last_error}"
        )

    async def send(
        self,
        recipient: str,
        text: str,
        attachments: Optional[list[str]] = None,
        *,
        private: bool = False,
    ) -> list[int]:
        """Send a Signal message, optionally with one or more attachments.
        Returns the Signal timestamp of each part that was sent.

        ``private``: a notice of the privacy check. The outbound log leaves
        its text out, and it doesn't count as a reply.

        ``attachments`` is a list of filesystem paths visible **inside the
        signal-cli daemon's container**. Cross-container path resolution
        is the caller's responsibility — see ``tools/messaging.py`` for
        the spool-dir copy strategy that the MCP tool uses.

        Attachments only ride along on the FIRST chunk when the message
        is split — sending them on every chunk would multiply the upload
        and look like duplicate media to the recipient.
        """
        chunks = _chunk(text, _CHUNK_LIMIT)
        total = len(chunks)
        sent: list[int] = []
        for i, chunk in enumerate(chunks, start=1):
            payload = f"({i}/{total}) {chunk}" if total > 1 else chunk
            params: dict[str, Any] = {
                "account": self.account,
                "message": payload,
                **_target_params(recipient),
            }
            if attachments and i == 1:
                params["attachments"] = list(attachments)
            resp = await self._rpc(
                "send",
                params,
                # ``speaking-`` prefix lets the outbound-capture proxy
                # (signal_outbound_proxy) tell Speaking's own sends from
                # automations/scripts sharing the account.
                request_id=f"speaking-{'private-' if private else ''}send-{i}",
            )
            if isinstance(error := resp.get("error"), dict) and error.get("code") == FILE_LOCKED:
                raise FileLocked(f"{error.get('message')}{' Only the first part of the text is with it.' if total > 1 else ''}")
            ts = _response_timestamp(resp)
            if ts is not None:
                if not private:
                    self._outbound_ts.append((recipient, ts))
                sent.append(ts)
            if self.note_to_self and _same_account(recipient, self.account):
                self._remember_self_send(payload, resp)
        return sent

    def sent_message_timestamps(self, recipient: str, since_ms: int) -> set[int]:
        """Signal timestamps of messages we sent to ``recipient`` at/after
        ``since_ms``.

        Only ``send`` calls are recorded — reactions (the turn-state emoji),
        typing indicators and receipts are deliberately excluded: the
        recipient's phone acks reactions with delivery receipts too, and
        those must not count as a reply. The timestamp is the one
        signal-cli returned from the ``send`` RPC, i.e. exactly what a
        delivery receipt will ack.
        """
        return {
            ts for r, ts in self._outbound_ts if r == recipient and ts >= since_ms
        }

    async def send_typing(self, recipient: str) -> None:
        try:
            await self._rpc(
                "sendTyping",
                {"account": self.account, **_target_params(recipient)},
                request_id="typing",
            )
        except httpx.HTTPError:
            # Typing is best-effort; don't fail the turn because Signal is sulking.
            pass

    async def send_reaction(
        self,
        recipient: str,
        target_author: str,
        target_timestamp: int,
        emoji: str,
    ) -> None:
        """Send an emoji reaction to a prior message.

        ``target_author`` + ``target_timestamp`` together identify the
        message being reacted to. For 1:1 inbound, the author is the
        sender themselves and the recipient (where the reaction is
        delivered) is the same number.
        """
        resp = await self._rpc(
            "sendReaction",
            {
                "account": self.account,
                "emoji": emoji,
                "targetAuthor": target_author,
                "targetTimestamp": int(target_timestamp),
                **_target_params(recipient, key="recipient"),
            },
            request_id="react",
        )
        ts = _response_timestamp(resp)
        if ts is not None and self.note_to_self and _same_account(recipient, self.account):
            self._sent_ts.append(ts)

    async def start_typing(self, recipient: str) -> None:
        """Kick off a 10s typing heartbeat for the recipient."""
        await self.stop_typing(recipient)
        self._typing[recipient] = asyncio.create_task(
            self._typing_heartbeat(recipient), name=f"typing-{recipient}"
        )

    async def stop_typing(self, recipient: str) -> None:
        task = self._typing.pop(recipient, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(BaseException):
            await task

    async def receive(self) -> AsyncIterator[SignalEnvelope]:
        """Yield envelopes from the signal-cli log forever. Durable across restarts
        via the offset file."""
        offset = self._load_offset()
        async for line in self._tail_from(offset):
            env = _parse_envelope(
                line, account=self.account if self.note_to_self else None
            )
            if env is None:
                continue
            if env.from_self_sync and not self._allow_self_note(env):
                continue
            yield env

    # -- Note-to-Self loop guards ----------------------------------------------

    def _remember_self_send(self, payload: str, resp: Any) -> None:
        """Record an outbound message addressed to our own account so its
        echo (if signal-cli ever syncs it back) is recognised and dropped."""
        self._sent_texts.append((time.monotonic(), payload))
        result = resp.get("result") if isinstance(resp, dict) else None
        ts = result.get("timestamp") if isinstance(result, dict) else None
        if isinstance(ts, int):
            self._sent_ts.append(ts)

    def _allow_self_note(self, env: SignalEnvelope, *, now: Optional[float] = None) -> bool:
        """Decide whether a Note-to-Self sync is a real message from the owner.

        Drops (never accepts) when ANY of these hold, in order:
          1. its timestamp is one we got back from our own ``send`` RPC;
          2. its text equals something we sent to ourselves within the
             last ``_SELF_SENT_TEXT_WINDOW_S`` seconds (covers the race
             where the echo is tailed before ``send`` returns);
          3. we already accepted this timestamp (replayed log / duplicate);
          4. more than ``_SELF_RATE_LIMIT`` self-notes were accepted in the
             last ``_SELF_RATE_WINDOW_S`` seconds (circuit breaker: if a
             loop slips past 1-3, it is capped instead of runaway).
        """
        now = time.monotonic() if now is None else now
        if env.timestamp in self._sent_ts:
            log.info("note-to-self: dropping echo of our own send (ts=%s)", env.timestamp)
            return False
        if env.reaction is not None:
            return True  # never answered with a reaction, so it can't loop
        if self._sent_lately(env.body, now):
            log.info("note-to-self: dropping echo of our own text (ts=%s)", env.timestamp)
            return False
        if env.timestamp in self._seen_self_ts:
            log.info("note-to-self: dropping duplicate (ts=%s)", env.timestamp)
            return False
        while self._accepted_at and now - self._accepted_at[0] > _SELF_RATE_WINDOW_S:
            self._accepted_at.popleft()
        if len(self._accepted_at) >= _SELF_RATE_LIMIT:
            log.warning(
                "note-to-self: rate limit hit (%d in %.0fs); dropping ts=%s — "
                "possible reply loop",
                _SELF_RATE_LIMIT, _SELF_RATE_WINDOW_S, env.timestamp,
            )
            return False
        self._accepted_at.append(now)
        self._seen_self_ts.append(env.timestamp)
        return True

    def _sent_lately(self, body: Any, now: float) -> bool:
        return any(
            now - sent_at <= _SELF_SENT_TEXT_WINDOW_S and body in (text, secret_net.clean(text))
            for sent_at, text in self._sent_texts
        )

    async def list_groups(self) -> list[dict]:
        """signal-cli ``listGroups`` (id, name, members, ...). Raises on
        transport / RPC error so callers can decide on retry."""
        resp = await self._rpc(
            "listGroups", {"account": self.account}, request_id="listGroups"
        )
        if resp.get("error"):
            raise RuntimeError(f"listGroups error: {resp['error']}")
        result = resp.get("result")
        return [g for g in result if isinstance(g, dict)] if isinstance(result, list) else []

    async def self_uuid(self) -> Optional[str]:
        """ACI uuid of our own account via ``getUserStatus`` (cached).
        Mentions/quotes of us may carry only the uuid. ``None`` on error."""
        cached = getattr(self, "_self_uuid", None)
        if cached:
            return cached
        try:
            resp = await self._rpc(
                "getUserStatus",
                {"account": self.account, "recipient": [self.account]},
                request_id="getUserStatus",
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("getUserStatus failed: %s", exc)
            return None
        result = resp.get("result")
        if isinstance(result, list):
            for row in result:
                uuid = row.get("uuid") if isinstance(row, dict) else None
                if isinstance(uuid, str) and uuid.strip():
                    self._self_uuid = uuid.strip()
                    return self._self_uuid
        return None

    # -- internals -------------------------------------------------------------

    async def _rpc(self, method: str, params: dict, *, request_id: str = "rpc") -> dict:
        if self.wall is not None:
            to = [f"group:{params['groupId']}"] if params.get("groupId") else [*params.get("recipients", ()), *params.get("recipient", ())]
            if method.startswith("send") and any(self.wall("signal", x) for x in to):
                raise PermissionError(f"{method}: not from this session")
        body = {
            "jsonrpc": "2.0",
            "method": method,
            "id": request_id,
            "params": params,
        }
        if self.door_key is None:
            r = await self._http.post(f"{self.api}/api/v1/rpc", json=body)
        else:
            raw = json.dumps(body, ensure_ascii=False).encode()
            r = await self._http.post(f"{self.api}/api/v1/rpc", content=raw, headers={
                "content-type": "application/json", signal_door.HEADER: signal_door.sign(self.door_key, raw)})
        r.raise_for_status()
        return r.json()

    async def _typing_heartbeat(self, recipient: str) -> None:
        try:
            while True:
                await self.send_typing(recipient)
                await asyncio.sleep(_TYPING_REFRESH_SECONDS)
        except asyncio.CancelledError:
            raise

    def _load_offset(self) -> int:
        try:
            return int(self.offset_path.read_text().strip())
        except (FileNotFoundError, ValueError):
            return 0

    def _save_offset(self, offset: int) -> None:
        self.offset_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.offset_path.with_suffix(".tmp")
        tmp.write_text(str(offset))
        tmp.replace(self.offset_path)

    async def _tail_from(self, start_offset: int) -> AsyncIterator[str]:
        current = start_offset
        # If the log isn't there yet, wait patiently — daemon may still be warming up.
        while not self.log_path.exists():
            await asyncio.sleep(0.5)
        signal_net.lock(self.log_path)

        # Reset if saved offset overshoots (log was truncated since last run).
        if current > self.log_path.stat().st_size:
            log.warning("offset %d > log size; resetting to 0", current)
            current = 0
            self._save_offset(0)

        while True:
            try:
                size = self.log_path.stat().st_size
            except FileNotFoundError:
                await asyncio.sleep(0.5)
                continue

            if size < current:
                log.warning("log shrank (rotation?); resetting offset")
                current = 0

            if size == current:
                await asyncio.sleep(0.2)
                continue

            with self.log_path.open("rb") as f:
                f.seek(current)
                buf = f.read(size - current)

            whole = _whole_lines(buf)
            if not whole:
                await asyncio.sleep(0.2)
                continue
            # Before the offset is saved: after a crash the lines come again.
            lines, at = [], current
            for raw in whole.split(b"\n"):
                lines.append(self._screen(raw, at))
                at += len(raw) + 1
            current += len(whole)
            self._save_offset(current)

            for line in lines:
                if line:
                    yield line

    def _screen(self, raw: bytes, at: int) -> str:
        """One line of the log, which begins at byte ``at``. Secrets in it are cut
        out, in the log too, before anybody else sees it."""
        line = raw.decode("utf-8", errors="replace").strip()
        try:
            if self.net_folder is not None and not secret_net.enabled(self.net_folder):
                return line
            data = signal_net.screen(line, DEFAULT_ATTACHMENTS_DIR)
            return line if data is None else signal_net.rewrite(self.log_path, at, raw, data)
        except Exception as exc:  # noqa: BLE001 — a message must always arrive
            log.error("secret net failed, a message went through unchecked: %s", type(exc).__name__)
            return line


# -- module-level helpers (testable in isolation) ------------------------------


def _whole_lines(buf: bytes) -> bytes:
    """``buf`` up to the end of its last whole line. signal-cli may be in the
    middle of writing one; the rest is read next time."""
    end = buf.rfind(b"\n") + 1
    if end < len(buf):
        with contextlib.suppress(ValueError):
            json.loads(buf[end:])
            return buf
    return buf[:end]


def _response_timestamp(resp: Any) -> Optional[int]:
    """Pull the message timestamp out of a signal-cli ``send`` response."""
    result = resp.get("result") if isinstance(resp, dict) else None
    ts = result.get("timestamp") if isinstance(result, dict) else None
    if isinstance(ts, bool) or not isinstance(ts, int):
        return None
    return ts


def _chunk(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            parts.append(remaining)
            break
        head = remaining[:limit]
        cut = len(head)
        # Prefer splitting on a paragraph break so chunks read naturally.
        para_idx = head.rfind("\n\n")
        if para_idx > 0:
            cut = para_idx
        parts.append(remaining[:cut])
        remaining = remaining[cut:]
    return parts


def _same_account(a: str, b: str) -> bool:
    return bool(a) and bool(b) and a.strip() == b.strip()


#: What signal-cli says about a message that is only a text.
_PLAIN_MESSAGE = frozenset({"timestamp", "message", "expiresInSeconds"})


def _parse_envelope(line: str, *, account: Optional[str] = None) -> Optional[SignalEnvelope]:
    """Parse one signal-cli log line into an envelope.

    Returns ``None`` for non-message lines (typing receipts, sync messages
    with no dataMessage, etc.) or malformed JSON. A message qualifies if
    it has a source, a timestamp, and EITHER text body OR at least one
    attachment — image-only messages are valid inbound; we don't drop
    them just because the body is empty. A reaction qualifies too; it
    comes back with ``reaction`` set and nothing else to act on.

    When ``account`` is given (Note-to-Self enabled) one extra shape is
    accepted: a ``syncMessage.sentMessage`` that the owner sent from another
    device of OUR account to OUR account. Everything else in
    ``syncMessage`` (sent to someone else, group sends, read receipts,
    contacts) is still ignored. The result is flagged ``from_self_sync`` so
    the caller applies the loop guards.
    """
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return None
    env = data.get("envelope") or {}
    data_msg = env.get("dataMessage") or {}
    source = env.get("source") or env.get("sourceNumber")
    ts = env.get("timestamp")
    from_self_sync = False
    if not data_msg and account:
        sent = (env.get("syncMessage") or {}).get("sentMessage")
        if sent and _is_note_to_self(env, sent, account):
            data_msg = sent
            ts = sent.get("timestamp", ts)
            from_self_sync = True
    reaction = None
    if data_msg.get("reaction"):
        reaction = _parse_reaction(data_msg["reaction"])
        if reaction is None:
            return None
        data_msg = {k: data_msg.get(k) for k in ("groupInfo", "groupV2")}
    body = data_msg.get("message") or ""
    attachments = _parse_attachments(data_msg.get("attachments") or [])
    if not source or ts is None:
        return None
    if not body and not attachments and reaction is None:
        # Nothing to act on — ignore the envelope.
        return None
    # Group context only for real inbound dataMessages — a Note-to-Self
    # sync is never a group message (``_is_note_to_self`` rejects those).
    group_id = None if from_self_sync else _group_id(data_msg)
    return SignalEnvelope(
        timestamp=int(ts),
        source=str(source),
        body=str(body),
        attachments=attachments,
        from_self_sync=from_self_sync,
        group_id=group_id,
        source_name=str(env.get("sourceName") or "").strip(),
        mentions=_parse_mentions(data_msg.get("mentions")),
        quote_author=_quote_author(data_msg.get("quote")),
        quote_text=_quote_text(data_msg.get("quote")),
        quote_timestamp=_quote_timestamp(data_msg.get("quote")),
        mention_spans=_parse_mention_spans(data_msg.get("mentions")),
        group_name=_group_name(data_msg) if group_id else "",
        reaction=reaction,
        plain=bool(body) and not {k for k, v in data_msg.items() if v} - _PLAIN_MESSAGE,
    )


def _parse_reaction(raw: Any) -> Optional[InboundReaction]:
    """signal-cli's ``JsonReaction``: ``emoji``, ``targetAuthor`` (plus
    ``…Number`` / ``…Uuid``), ``targetSentTimestamp``, ``isRemove``."""
    if not isinstance(raw, dict):
        return None
    ts = raw.get("targetSentTimestamp")
    if isinstance(ts, bool) or not isinstance(ts, int):
        return None
    authors = (
        raw.get(k) for k in ("targetAuthorNumber", "targetAuthor", "targetAuthorUuid")
    )
    return InboundReaction(
        emoji=str(raw.get("emoji") or ""),
        target_authors=tuple(
            dict.fromkeys(a.strip() for a in authors if isinstance(a, str) and a.strip())
        ),
        target_timestamp=ts,
        removed=raw.get("isRemove") is True,
    )


def _group_id(data_msg: dict) -> Optional[str]:
    """Group id from a dataMessage. signal-cli emits ``groupInfo.groupId``
    (v1 and v2 groups); ``groupV2.id`` is accepted as a fallback shape."""
    for key, id_key in (("groupInfo", "groupId"), ("groupV2", "id")):
        block = data_msg.get(key)
        if isinstance(block, dict):
            gid = block.get(id_key) or block.get("groupId")
            if isinstance(gid, str) and gid.strip():
                return gid.strip()
    return None


def _parse_mentions(raw: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(raw, list):
        return out
    for m in raw:
        if not isinstance(m, dict):
            continue
        for key in ("number", "uuid"):
            val = m.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
    return out


def _group_name(data_msg: dict) -> str:
    for key in ("groupInfo", "groupV2"):
        block = data_msg.get(key)
        if isinstance(block, dict):
            name = block.get("groupName") or block.get("name") or block.get("title")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return ""


def _parse_mention_spans(raw: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for m in raw:
        if not isinstance(m, dict):
            continue
        try:
            start = int(m.get("start"))
            length = int(m.get("length", 1))
        except (TypeError, ValueError):
            continue
        if start < 0 or length < 0:
            continue
        out.append(
            {
                "start": start,
                "length": length,
                "number": str(m.get("number") or "").strip(),
                "uuid": str(m.get("uuid") or "").strip(),
                "name": str(m.get("name") or "").strip(),
            }
        )
    return out


def _quote_timestamp(raw: Any) -> Optional[int]:
    ts = raw.get("id") if isinstance(raw, dict) else None
    return ts if isinstance(ts, int) else None


def _quote_text(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    text = raw.get("text")
    return text.strip() if isinstance(text, str) else ""


def _quote_author(raw: Any) -> Optional[str]:
    if not isinstance(raw, dict):
        return None
    for key in ("authorNumber", "author", "authorUuid"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _is_note_to_self(env: dict, sent: dict, account: str) -> bool:
    """True only for a 1:1 message from our own account to our own account.

    Strict on purpose: the envelope source AND the sentMessage destination
    must both be our account, it must not be a group message, and when both
    UUIDs are present they must agree.
    """
    source = env.get("sourceNumber") or env.get("source")
    dest = sent.get("destinationNumber") or sent.get("destination")
    if not (_same_account(str(source or ""), account) and _same_account(str(dest or ""), account)):
        return False
    if sent.get("groupInfo") or sent.get("groupV2"):
        return False
    src_uuid, dest_uuid = env.get("sourceUuid"), sent.get("destinationUuid")
    if src_uuid and dest_uuid and src_uuid != dest_uuid:
        return False
    return True


def _parse_attachments(raw: list) -> list[Attachment]:
    """Convert signal-cli's dataMessage.attachments list into Attachment objects.

    signal-cli writes each attachment to ``<attachments_dir>/<id>``. The
    JSON entry carries the id, content type, and (sometimes) the original
    filename. Missing fields fall back to safe defaults.
    """
    out: list[Attachment] = []
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        attachment_id = entry.get("id")
        if not attachment_id:
            continue
        out.append(
            Attachment(
                id=str(attachment_id),
                path=DEFAULT_ATTACHMENTS_DIR / str(attachment_id),
                content_type=str(
                    entry.get("contentType") or "application/octet-stream"
                ),
                filename=entry.get("filename") or None,
                size=entry.get("size") if isinstance(entry.get("size"), int) else None,
                secret_removed=entry.get(signal_net.CUT) is True,
            )
        )
    return out


# Back-compat: the class was named ``SignalClient`` until plan 02
# renamed it to ``SignalRPC`` to disambiguate from
# ``transports/signal.py`` (the inbound transport that USES this
# JSON-RPC adapter). External callers using the old class name
# still work.
SignalClient = SignalRPC
