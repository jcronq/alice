"""CLITransport: a Unix-domain-socket transport for local CLI / agent traffic.

Listens on a Unix socket inside the worker container (default
``/tmp/alice.sock``). Each connection is one ephemeral channel — when
the client disconnects, that ChannelRef is no longer reachable.

The socket lives on the container's local filesystem rather than a
bind-mounted directory because virtiofs/9p (Rancher Desktop, Docker
Desktop on macOS) doesn't support AF_UNIX sockets — bind() returns
EPERM. Container-local paths are always backed by overlayfs/tmpfs.

Wire protocol (line-delimited JSON, UTF-8):

  client → server:
    {"type": "message", "text": "...", "conversation": "<id>"?}
                                                    -- "conversation" (optional)
                                                       names a logical chat that
                                                       spans connections (one
                                                       ``alice-client -p`` per
                                                       message, e.g. a web chat).
                                                       While a turn for the same
                                                       conversation is running,
                                                       the message is steered into
                                                       it instead of queueing.
    {"type": "context", "include_text": true}      -- read-only RPC; "include_text"
                                                       defaults to true and controls
                                                       whether system_prompt /
                                                       pending_preamble bodies are
                                                       returned as full strings.

  server → client:
    {"type": "ack"}                                -- received, processing
    {"type": "chunk", "text": "..."}               -- one rendered chunk
    {"type": "tool_use", "name": "..."}            -- (optional) trace event
    {"type": "context_snapshot", "data": {...}}    -- live context composition
    {"type": "done"}                               -- turn ended; reply complete
    {"type": "queued"}                             -- this message was diverted into
                                                       the conversation's running
                                                       turn (pi steer inbox); it
                                                       reaches Alice at her next
                                                       step. ``steered`` follows
                                                       on delivery (not terminal).
    {"type": "tool_progress", "tool_use_id",       -- a running tool's status line
     "name", "message"?}                              (metadata only)
    {"type": "steered"}                            -- this message was delivered
                                                       into the conversation's
                                                       running turn; the reply
                                                       arrives on that turn's
                                                       connection. Followed by
                                                       ``done`` for this message.
    {"type": "retracted"}                          -- this queued message was taken
                                                       back by its sender before
                                                       Alice saw it (viewer-chat
                                                       ``retract_queued``). Followed
                                                       by ``done``.
    {"type": "error", "message": "..."}            -- something went wrong

  live reply drafts (additive; see ``pipeline/drafts.py``):
    {"type": "draft", "turn_id", "reply_index",    -- whole reply text so far
     "text", "source": "send_message"|"text"}         (throttled; idempotent)
    {"type": "draft_cancel", "turn_id",            -- drop that draft bubble
     "reply_index"}
    {"type": "reply", "turn_id", "reply_index",    -- final text for that draft;
     "text", "attachments"?}                          precedes the usual chunks.
                                                       "attachments" (only when
                                                       send_message carried files):
                                                       [{path, name, bytes,
                                                       content_type}] — path is a
                                                       durable in-container copy
                                                       (<outbox>/chat/, swept
                                                       after 2 days) to copy out.
    {"type": "trace", "turn_id", "step"}           -- ONLY when the message
                                                       carried ``"trace": true``:
                                                       one redacted thinking /
                                                       tool-call step (upsert by
                                                       step.id)

The connection stays open across turns; the client decides when to
disconnect. That's how interactive mode works: client loops `read line
→ send message → drain until done → next line`.

Identity: the connecting process's uid (read from ``SO_PEERCRED``) is
the principal's ``native_id``. Multiple simultaneous connections from
the same uid share the same Principal but get distinct ChannelRefs (so
two terminals can hold separate conversations).

ACL (Phase 3+): the daemon supplies an ``is_allowed`` callback that
consults the :class:`AddressBook`. The transport falls back to
"only-the-running-uid" when no callback is supplied — useful for tests
and standalone harnesses where there's no address book.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import socket
import struct
import time
import uuid
from dataclasses import dataclass
from typing import AsyncIterator, Callable, Optional

from .base import (
    CLI_CAPS,
    Capabilities,
    ChannelRef,
    DaemonContext,
    InboundMessage,
    OutboundMessage,
    Principal,
)


@dataclass
class CLIEvent:
    """An inbound CLI message wrapped for the dispatcher.

    Mirrors :class:`SignalEvent` but for the local CLI transport.
    Carries the full :class:`InboundMessage` so the handler can find the
    reply channel without extra plumbing. Re-exported from
    ``alice_speaking.daemon`` for back-compat.
    """

    message: InboundMessage


# Callback the transport invokes during connection accept to decide
# whether ``str(peer_uid)`` is allowed in. The daemon binds this to
# ``address_book.is_allowed("cli", uid)``; tests can pass a stub.
ACLCallable = Callable[[str], bool]


log = logging.getLogger(__name__)


# Linux SO_PEERCRED: returns (pid, uid, gid) as three int32.
_SCM_CREDS_STRUCT = struct.Struct("3i")


class CLITransport:
    """Unix-socket transport for in-container CLI/agent traffic.

    Construction does not open the socket; call :meth:`start` first.
    The class is intentionally minimal — no auth tokens, no TLS, no
    cross-host. Anyone with ``docker exec`` already has full container
    access; the uid check just prevents random in-container daemons
    from poking the socket.
    """

    name = "cli"
    caps: Capabilities = CLI_CAPS
    event_type = CLIEvent

    def __init__(
        self,
        *,
        socket_path: pathlib.Path,
        is_allowed: Optional[ACLCallable] = None,
        principal_name_for: Optional[Callable[[str], str]] = None,
        acts_on_behalf_of_for: Optional[Callable[[str], Optional[str]]] = None,
        context_probe: Optional[object] = None,
    ) -> None:
        self._socket_path = socket_path
        # ACL: defer to the address book when wired by the daemon. When no
        # callback is supplied (tests, standalone harnesses) accept the
        # current process's own uid only — a sensible local-dev default.
        if is_allowed is None:
            own_uid = str(os.getuid())
            is_allowed = lambda uid: uid == own_uid  # noqa: E731
        self._is_allowed = is_allowed
        # Optional display-name lookup (address-book backed). Falls back to
        # the legacy ``"local (uid=N)"`` rendering when not supplied.
        self._principal_name_for = principal_name_for
        # Optional delegation lookup (address-book backed). Returns the
        # display name of the principal the sender is acting for, or
        # ``None`` when the sender speaks for themselves. Used to render
        # a proxy-aware turn header — CLI inbound is rarely the operator
        # directly; usually a host-side agent driving the socket on
        # their behalf.
        self._acts_on_behalf_of_for = acts_on_behalf_of_for
        # Optional read-only context probe — when set, the socket
        # accepts ``{"type": "context"}`` requests and replies with a
        # ``context_snapshot`` event. The daemon constructs the
        # transport before the probe (the probe depends on TurnRunner
        # which depends on the transport) so the daemon assigns this
        # attribute post-hoc. Tests + standalone harnesses can leave
        # it None; the handler then errors any context request with
        # ``probe unavailable``.
        self.context_probe = context_probe
        self._server: Optional[asyncio.AbstractServer] = None
        self._inbox: asyncio.Queue[InboundMessage] = asyncio.Queue(maxsize=64)
        # connection_id → StreamWriter, so :meth:`send` can find the right
        # client to deliver an OutboundMessage to.
        self._writers: dict[str, asyncio.StreamWriter] = {}
        # uid (str) → set of active conn_ids. Lets the address book's
        # CLI channel — which uses uid as its address — broadcast to
        # every TUI/agent currently connected as that user. Without
        # this, surface- and emergency-driven sends to "owner" had no
        # way to reach a live socket: the address book stored uids but
        # :meth:`send` only knew conn_ids.
        self._conns_by_uid: dict[str, set[str]] = {}

    # ------------------------------------------------------------------
    # Lifecycle

    async def start(self) -> None:
        # Remove a stale socket file if one exists from a previous run.
        # asyncio.start_unix_server doesn't unlink for us.
        with contextlib.suppress(FileNotFoundError):
            self._socket_path.unlink()
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)

        self._server = await asyncio.start_unix_server(
            self._handle_connection, path=str(self._socket_path)
        )
        # Mode 0600 — only the alice user can connect.
        try:
            os.chmod(self._socket_path, 0o600)
        except OSError as exc:
            log.warning("could not chmod %s: %s", self._socket_path, exc)
        log.info("CLI transport listening at %s", self._socket_path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for writer in list(self._writers.values()):
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        self._writers.clear()
        with contextlib.suppress(FileNotFoundError):
            self._socket_path.unlink()

    # ------------------------------------------------------------------
    # Inbound stream

    async def messages(self) -> AsyncIterator[InboundMessage]:
        while True:
            msg = await self._inbox.get()
            yield msg

    # ------------------------------------------------------------------
    # Outbound

    async def send(self, out: OutboundMessage) -> int:
        """Deliver an OutboundMessage to the correct connection(s).

        ``out.destination.address`` is either:
        - a per-connection ``conn_id`` (assigned at accept time) — a
          turn replying on its inbound channel uses this form.
        - a uid string — what the address book stores when the channel
          comes from a principal lookup. Broadcasts to every active
          connection for that uid (e.g. a TUI session you have open
          when a surface wake fires). No live connections is logged
          and dropped — there's no offline queue for CLI.

        Renders + chunks per :data:`CLI_CAPS`. Returns the total chunk
        count (sum across all delivered connections).
        """
        from ..domain.render import render

        addr = out.destination.address
        writers: list[asyncio.StreamWriter] = []
        direct = self._writers.get(addr)
        if direct is not None:
            writers.append(direct)
        else:
            for cid in self._conns_by_uid.get(addr, set()):
                w = self._writers.get(cid)
                if w is not None:
                    writers.append(w)

        if not writers:
            log.warning(
                "cli send: no live connection for address %s; dropping %d chars",
                addr,
                len(out.text),
            )
            return 0

        chunks = render(out.text, self.caps)
        if not chunks:
            return 0
        total = 0
        for writer in writers:
            for chunk in chunks:
                await self._write_event(writer, {"type": "chunk", "text": chunk})
            total += len(chunks)
        return total

    async def typing(self, channel: ChannelRef, on: bool) -> None:
        """No-op for CLI — terminals don't have typing indicators."""
        return

    # ------------------------------------------------------------------
    # Prompt assembly (Phase 6c of plan 01)

    def build_prompt(
        self,
        *,
        principal_name: str,
        stamp: str,
        text: str,
        acts_on_behalf_of: Optional[str] = None,
    ) -> str:
        """Compose the prompt for a single CLI message.

        Body lives in
        ``prompts/templates/speaking/turn.cli.md.j2``
        (Plan 04 Phase 5).

        ``acts_on_behalf_of`` — when set, the rendered header notes
        that the sender is an agent acting for the named principal.
        CLI inbound is never the operator directly; the host runs a
        proxy agent that drives the socket on their behalf, and the
        prompt should make that relationship explicit so Alice
        doesn't mistake the agent for the operator.
        """
        from prompts import load as load_prompt
        from ..domain.render import capability_prompt_fragment

        return load_prompt(
            "speaking.turn.cli",
            principal_name=principal_name,
            stamp=stamp,
            text=text,
            acts_on_behalf_of=acts_on_behalf_of,
            capability=capability_prompt_fragment("cli", self.caps),
        )

    # ------------------------------------------------------------------
    # Dispatcher integration (Phase 2 of plan 01)

    def producer(self, ctx: DaemonContext) -> Optional[asyncio.Task]:
        """Pump :class:`InboundMessage` objects from the CLI inbox onto
        ``ctx._queue`` as :class:`CLIEvent` events.
        """
        return asyncio.create_task(self._produce(ctx), name="cli-produce")

    async def _produce(self, ctx: DaemonContext) -> None:
        async for msg in self.messages():
            event = CLIEvent(message=msg)
            # Mid-turn steering: only for messages that name a
            # conversation (opt-in). A bare per-connection message
            # keeps the old queue-as-next-turn behavior so interactive
            # TUIs never see a ``done`` for a turn they didn't start.
            if msg.origin.conversation_id:
                divert = getattr(ctx, "divert_to_mid_turn", None)
                if divert is not None and divert(msg.origin, msg.text, event):
                    continue
                # Another chat's turn is running, or others are in line.
                lock = getattr(ctx, "_turn_lock", None)
                if (lock is not None and lock.locked()) or not ctx._queue.empty():
                    with contextlib.suppress(Exception):
                        await self.signal_queued(msg.origin)
            await ctx._queue.put(event)

    async def handle(self, ctx: DaemonContext, event: CLIEvent) -> None:
        """Run one turn for one CLI event. Phase 2 — declared for
        protocol conformance; the daemon's consumer still calls
        :func:`_dispatch.handle_cli` directly until Phase 3."""
        from .._dispatch import handle_cli

        await handle_cli(ctx, event)

    # ------------------------------------------------------------------
    # Event sentinels for the daemon to write through us

    async def signal_done(self, channel: ChannelRef) -> None:
        """Tell the client a turn finished. Called by the daemon after the
        kernel run completes.
        """
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, {"type": "done"})

    async def signal_steered(self, channel: ChannelRef) -> None:
        """Tell a client its message was delivered into a running turn.

        Sent once the drain (Claude PostToolUse hook or pi steer
        receipt) confirms delivery. ``done`` follows so a one-shot
        ``alice-client -p`` exits; Alice's answer lands on the running
        turn's own connection.
        """
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, {"type": "steered"})
        await self._write_event(writer, {"type": "done"})

    async def signal_queued(self, channel: ChannelRef) -> None:
        """Tell a client its message waits: diverted into the running turn
        (not terminal: ``steered`` + ``done`` follow on delivery, or the
        turn-end flush runs it as the next turn on this connection), or
        behind another chat's turn (``turn_start`` follows)."""
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, {"type": "queued"})

    async def signal_retracted(self, channel: ChannelRef) -> None:
        """Tell a client its queued message was taken back before Alice
        saw it (console Edit on a queued bubble). Terminal: ``done``
        follows so a one-shot ``alice-client -p`` exits."""
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, {"type": "retracted"})
        await self._write_event(writer, {"type": "done"})

    async def signal_error(self, channel: ChannelRef, message: str) -> None:
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, {"type": "error", "message": message})

    async def push_trace(self, channel: ChannelRef, event: dict) -> None:
        """Forward an arbitrary event payload to a connected CLI client.

        Used by the daemon's CLI trace handler to surface tool_use and
        result events to TUIs that want to render them. No-op if the
        connection has gone away mid-turn.
        """
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, event)

    async def push_lifecycle_event(self, channel: ChannelRef, event: dict) -> None:
        """Forward a turn-lifecycle event to a connected CLI client.

        Same wire path as :meth:`push_trace` — line-delimited JSON over
        the per-connection writer. The lifecycle handler emits these
        during ``kernel.run()``; rendered ``chunk`` events still fire
        from :meth:`send` afterward (they're additive on the wire so
        old TUIs that don't know about lifecycle events keep working).
        """
        writer = self._writers.get(channel.address)
        if writer is None:
            return
        await self._write_event(writer, event)

    # ------------------------------------------------------------------
    # Internals

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer_uid = _peer_uid(writer)
        peer_uid_str = str(peer_uid) if peer_uid is not None else ""
        if peer_uid is None or not self._is_allowed(peer_uid_str):
            log.info("cli connection rejected: peer_uid=%s", peer_uid)
            with contextlib.suppress(Exception):
                await self._write_event(
                    writer,
                    {
                        "type": "error",
                        "message": (
                            f"unauthorized: uid {peer_uid} is not in the address book"
                        ),
                    },
                )
                writer.close()
                await writer.wait_closed()
            return

        conn_id = uuid.uuid4().hex[:12]
        if self._principal_name_for is not None:
            display_name = self._principal_name_for(peer_uid_str)
        else:
            display_name = f"local (uid={peer_uid})"
        principal = Principal(
            transport="cli",
            native_id=peer_uid_str,
            display_name=display_name,
        )
        # Resolve delegation up front so per-message dispatch can read
        # it from inbound.metadata without re-querying the address book.
        # ``None`` when no delegation is recorded (or the resolver is
        # not wired by tests / standalone harnesses).
        acts_on_behalf_of: Optional[str] = (
            self._acts_on_behalf_of_for(peer_uid_str)
            if self._acts_on_behalf_of_for is not None
            else None
        )
        channel = ChannelRef(transport="cli", address=conn_id, durable=False)
        self._writers[conn_id] = writer
        self._conns_by_uid.setdefault(peer_uid_str, set()).add(conn_id)
        log.info(
            "cli connection accepted: conn_id=%s uid=%d",
            conn_id,
            peer_uid,
        )

        try:
            while not reader.at_eof():
                try:
                    line = await reader.readline()
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                if not line:
                    break
                try:
                    payload = json.loads(line.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    await self._write_event(
                        writer,
                        {
                            "type": "error",
                            "message": f"bad json: {exc}",
                        },
                    )
                    continue

                if not isinstance(payload, dict):
                    await self._write_event(
                        writer,
                        {"type": "error", "message": "expected json object"},
                    )
                    continue

                ptype = payload.get("type")
                if ptype == "context":
                    await self._handle_context_request(writer, payload)
                    continue
                if ptype != "message":
                    await self._write_event(
                        writer,
                        {
                            "type": "error",
                            "message": f"unknown event type: {ptype!r}",
                        },
                    )
                    continue

                text = payload.get("text") or ""
                if not isinstance(text, str) or not text.strip():
                    await self._write_event(
                        writer,
                        {
                            "type": "error",
                            "message": "message.text must be a non-empty string",
                        },
                    )
                    continue

                conversation = payload.get("conversation")
                if not isinstance(conversation, str) or not conversation.strip():
                    conversation = None
                else:
                    conversation = conversation.strip()[:128]
                metadata: dict = {}
                if acts_on_behalf_of:
                    metadata["acts_on_behalf_of"] = acts_on_behalf_of
                if payload.get("trace") is True:
                    # Client opt-in: stream a redacted thinking/tool trace
                    # for this message's turn (owner console only).
                    metadata["trace"] = True
                voice_mode = payload.get("voice_mode")
                if isinstance(voice_mode, str) and voice_mode.strip():
                    # alice-console open-mic mode → turn thinking level.
                    metadata["voice_mode"] = voice_mode.strip()[:32]
                inbound = InboundMessage(
                    principal=principal,
                    origin=(
                        ChannelRef(
                            transport="cli",
                            address=conn_id,
                            durable=False,
                            conversation_id=conversation,
                        )
                        if conversation
                        else channel
                    ),
                    text=text,
                    timestamp=time.time(),
                    metadata=metadata,
                )
                await self._write_event(writer, {"type": "ack"})
                try:
                    self._inbox.put_nowait(inbound)
                except asyncio.QueueFull:
                    await self._write_event(
                        writer,
                        {
                            "type": "error",
                            "message": "alice's queue is full; try again later",
                        },
                    )
        finally:
            self._writers.pop(conn_id, None)
            uid_conns = self._conns_by_uid.get(peer_uid_str)
            if uid_conns is not None:
                uid_conns.discard(conn_id)
                if not uid_conns:
                    self._conns_by_uid.pop(peer_uid_str, None)
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
            log.info("cli connection closed: conn_id=%s", conn_id)

    async def _handle_context_request(
        self,
        writer: asyncio.StreamWriter,
        payload: dict,
    ) -> None:
        """Reply to a ``{"type": "context"}`` request with a snapshot of
        live daemon state.

        Sequence: ``ack`` → ``context_snapshot`` → ``done``. Mirrors the
        regular message flow so :func:`alice-client.drain_one_turn` can
        consume the reply without special-casing. Errors (no probe wired,
        snapshot failure) come back as ``error`` followed by ``done``.
        """
        await self._write_event(writer, {"type": "ack"})
        if self.context_probe is None:
            await self._write_event(
                writer,
                {"type": "error", "message": "context probe unavailable"},
            )
            await self._write_event(writer, {"type": "done"})
            return
        include_text = bool(payload.get("include_text", True))
        try:
            snap = self.context_probe.snapshot(include_text=include_text)
            data = snap.to_dict()
        except Exception as exc:  # noqa: BLE001
            log.exception("context probe snapshot failed")
            await self._write_event(
                writer,
                {
                    "type": "error",
                    "message": f"snapshot failed: {type(exc).__name__}: {exc}",
                },
            )
            await self._write_event(writer, {"type": "done"})
            return
        await self._write_event(
            writer, {"type": "context_snapshot", "data": data}
        )
        await self._write_event(writer, {"type": "done"})

    async def _write_event(
        self,
        writer: asyncio.StreamWriter,
        event: dict,
    ) -> None:
        try:
            writer.write((json.dumps(event) + "\n").encode("utf-8"))
            await writer.drain()
        except (ConnectionError, BrokenPipeError) as exc:
            log.debug("cli write failed: %s", exc)


def _peer_uid(writer: asyncio.StreamWriter) -> Optional[int]:
    """Read SO_PEERCRED from the underlying socket and return the uid.

    Linux-only. Returns None if the socket isn't AF_UNIX or the lookup
    fails (which would be a kernel/setup bug — we log and reject).
    """
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        creds = sock.getsockopt(
            socket.SOL_SOCKET,
            socket.SO_PEERCRED,
            _SCM_CREDS_STRUCT.size,
        )
    except OSError as exc:
        log.warning("SO_PEERCRED lookup failed: %s", exc)
        return None
    _pid, uid, _gid = _SCM_CREDS_STRUCT.unpack(creds)
    return int(uid)
