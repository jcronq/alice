"""SignalTransport: wraps :class:`SignalClient` under the Transport interface.

Owns Signal's full inbound pipeline end-to-end:

- :meth:`producer` returns one supervisor task that runs two inner
  loops: a *production* loop reading the Signal RPC (ACL gate +
  dedup + display-name lookup, then push to the per-transport
  inbox), and a *consumer* loop draining the inbox in same-sender
  bursts and running one kernel turn per burst. A daemon-level
  ``_turn_lock`` serialises with the main consumer so kernel state
  isn't shared across concurrent turns.
- :meth:`send` applies :func:`render` (markdown stripping + chunking
  via :data:`SIGNAL_CAPS`) before handing each chunk to
  :meth:`SignalClient.send`. Multi-chunk messages get a ``(i/N)``
  prefix so recipients can tell they go together. Attachments ride on
  chunk 1 only — same rule as :meth:`SignalClient.send`.
- :meth:`typing` delegates to the client's typing heartbeat.

Phase 2a of plan 01 moved batch coalescing here from
``SpeakingDaemon._drain_signal_batch``. Today's main consumer reaches
into the shared queue — that broke the "add a transport = one new
file" promise the moment a developer wrote a transport that bursts.
A per-transport inbox keeps that asymmetry inside Signal where it
belongs.

The class composes :class:`SignalClient` rather than reimplementing it —
``signal-cli``'s JSON-RPC, the receive log tail, the offset file, etc.
all stay where they are. Lifecycle (``wait_ready``, ``aclose``) stays
with the daemon for the same reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import pathlib
import logging
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

from core import secret_net
from core.mentions import own_mentions

from .. import signal_group, signal_reactions, silent_ack
from ..infra.signal_rpc import SignalEnvelope
from ..internal.inbound_journal import JournaledQueue
from ..signal_dispatch import (
    Delivery,
    DeliveryResult,
    ForwardRule,
    build_forward_payload,
    deliver_forward,
    forward_token,
    pause,
)
from .base import (
    SIGNAL_CAPS,
    Capabilities,
    ChannelRef,
    DaemonContext,
    InboundMessage,
    OutboundMessage,
)


def _format_envelope_time(timestamp_ms: int) -> str:
    """Render a Signal envelope's millisecond Unix timestamp as a
    local time string. Used in multi-message prompts so Alice can
    see when each queued message arrived relative to the others.
    """
    try:
        dt = datetime.datetime.fromtimestamp(int(timestamp_ms) / 1000).astimezone()
    except (OSError, ValueError, OverflowError):
        return str(timestamp_ms)
    return dt.strftime("%-I:%M:%S %p %Z")


# What a relayed sender is told. Plain words for people who don't know
# there is a relay; each claims only what the outcome supports.
_NOTICE_NOT_DELIVERED = (
    "Sorry, I couldn't get your message through to your assistant just now. "
    "Please try sending it again in a few minutes."
)
_NOTICE_UNKNOWN = (
    "I'm not sure whether your message got through to your assistant. An "
    "answer may still be on its way. If you don't hear back in the next few "
    "minutes, please send it again."
)
# With an unknown outcome, the sender hears nothing before this long after
# their message: a slow answer usually arrives first.
_UNKNOWN_NOTICE_AFTER_S = 60.0
# On shutdown, how long forwards get to finish, then to report.
_FORWARD_DRAIN_S = 20.0
_FORWARD_REPORT_S = 8.0
_NOTICE_TIMEOUT_S = 30.0


def _write_forward_surface(
    *,
    ctx: Any,
    sender: str,
    rule: ForwardRule,
    result: DeliveryResult,
    told_sender: bool,
    timestamp_ms: int,
) -> None:
    """Drop a metadata-only surface into ``mind/inner/surface/`` so the
    local Alice can investigate the relay at her next wake. It states
    what is known and nothing more. The message text is intentionally
    excluded — the local Alice must never see a forwarded sender's
    message, even on failure (tenant isolation).

    Best-effort: swallows all exceptions so a filesystem hiccup can't
    stop the Signal pipeline. Operator still has the ``log.warning``
    trail from the caller.
    """
    unknown = result.outcome is Delivery.UNKNOWN
    kind = "signal-forward-unconfirmed" if unknown else "signal-forward-failure"
    try:
        mind_dir = getattr(getattr(ctx, "cfg", None), "mind_dir", None)
        if mind_dir is None:
            log.warning("signal forward surface skipped: ctx.cfg.mind_dir is None")
            return
        surface_dir = pathlib.Path(mind_dir) / "inner" / "surface"
        surface_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H-%M-%S")
        safe_label = "".join(
            c if c.isalnum() or c in "-_" else "-" for c in rule.label
        )
        path = surface_dir / f"{stamp}-{kind}-{safe_label}-{timestamp_ms}.md"
        if unknown:
            title = "Signal forward unconfirmed"
            known = (
                f"The message was sent to `{rule.label}` ({rule.target}) but no "
                f"confirmation came back (`{result.detail}`). It is NOT known "
                f"whether it arrived. The assistant there may have it and may "
                f"already have answered; do not treat it as lost."
            )
            if result.sends > 1:
                known += (
                    f" It was sent {result.sends} times; the other side "
                    f"recognises repeats and answers once."
                )
            elif not result.peer_dedups:
                known += (
                    " It was not sent again: the other side does not say it "
                    "recognises repeats, so a second copy could have been "
                    "answered twice."
                )
            told = "that it is not certain their message got through"
            check = "Its log shows `a2a_inbound_accepted` if the message arrived."
        else:
            title = "Signal forward failure"
            known = (
                f"The message did not reach the assistant at `{rule.label}` "
                f"({rule.target}): `{result.detail}`. It was not handled "
                f"anywhere else."
            )
            told = "that their message did not get through and to try again"
            check = (
                "Check the WG tunnel handshake (`sudo wg show`), peer container "
                "state, A2A port exposure on the target, and "
                "`signal.dispatch.forwards` in `alice.config.json`."
            )
        notice = (
            f"The sender was told over Signal {told}."
            if told_sender
            else "A Signal notice to the sender was tried but not confirmed, "
            "so they may not know."
        )
        path.write_text(
            f"---\n"
            f"type: {kind}\n"
            f"source: signal_dispatch\n"
            f"created: {now.date().isoformat()}\n"
            f"reply_expected: false\n"
            f"sender: \"{sender}\"\n"
            f"target: {rule.target}\n"
            f"label: {rule.label}\n"
            f"delivery: {result.outcome.value}\n"
            f"error: \"{result.detail}\"\n"
            f"signal_timestamp: {timestamp_ms}\n"
            f"---\n"
            f"\n"
            f"# {title}\n"
            f"\n"
            f"{known}\n"
            f"\n"
            f"{notice} The message text is not included here: the local "
            f"instance never sees a forwarded sender's messages.\n"
            f"\n"
            f"{check}\n"
        )
        log.info("signal forward surface: %s", path)
    except Exception as write_exc:  # noqa: BLE001
        log.warning("signal forward surface write failed: %s", write_exc)


@dataclass
class SignalEvent:
    """One inbound Signal message, carried with the resolved sender display
    name so handlers and the prompt builder don't have to re-look it up.

    Lives next to :class:`SignalTransport` (Phase 2 / Plan 01 Phase 4): the
    transport produces this type, and the dispatcher routes by
    ``type(event)`` to :meth:`SignalTransport.handle`. Daemon code
    historically defined the dataclass; it's re-exported from
    ``alice_speaking.daemon`` for back-compat with callers and tests.
    """

    envelope: SignalEnvelope
    sender_name: str
    # Group turns only: True when the sender is the owner (Jason). A
    # non-actionable group event drives a conversation-only turn.
    actionable: bool = False
    # Group turns only: why the message counts as addressed to Alice
    # (``signal_group.is_addressed``), or None — an owner message that
    # may be aimed at others (she can stay silent).
    addressed_by: Optional[str] = None
    # Group turns only: not addressed, but plainly a response to Alice's
    # last post (``silent_ack.is_follow_up``).
    follow_up: bool = False
    # Set when this isn't a message but a reaction to one of Alice's that
    # deserves a turn; ``envelope.body`` then describes it.
    reaction: Optional[signal_reactions.Reaction] = None

    @property
    def group_id(self) -> Optional[str]:
        return getattr(self.envelope, "group_id", None)

    @property
    def batch_key(self) -> tuple[Optional[str], str]:
        """Events batch together only within one (group, sender) pair —
        a group message never shares a turn with a DM, and two members
        never share a group turn (so ACL stays per-sender)."""
        return (self.group_id, self.envelope.source)


log = logging.getLogger(__name__)

# Retry interval for a group-name lookup that missed (listGroups failure
# or an unknown group id).
GROUP_NAME_RETRY_S = 300.0


# Per-message state -> emoji. The daemon transitions an inbound through
# received -> replied | abandoned and the transport renders the state as
# a reaction on the originating message. Cosmetic feedback only — never
# load-bearing.
_STATE_EMOJI: dict[str, str] = {
    "received": "👀",
    "replied": "✅",
    "abandoned": "❌",
}


def _as_own(ev: SignalEvent) -> str:
    """The body of a message the owner sent, for the prompt. A reaction's
    body quotes the message reacted to, which isn't the owner's words."""
    body = ev.envelope.body or ""
    return own_mentions(body) if ev.reaction is None else body


def _secret_note(batch: list[SignalEvent], *, owner: bool, owner_name: str, group: bool = False) -> str:
    """What Alice is told when a password or key was cut out of one of these."""
    for ev in batch:
        if getattr(ev.envelope, "secret_removed", False):
            return "\n\n" + secret_net.note(
                ev.sender_name, owner="" if owner else owner_name or "the operator", group=group
            )
    return ""


class SignalTransport:
    """Transport adapter for Signal. Wraps an existing :class:`SignalClient`."""

    name = "signal"
    caps: Capabilities = SIGNAL_CAPS
    event_type = SignalEvent

    def __init__(
        self,
        *,
        signal_client,
        inbox_size: int = 64,
        inbound_journal=None,
        group_store_dir: Optional[pathlib.Path] = None,
        reaction_log_path: Optional[pathlib.Path] = None,
    ) -> None:
        # Delayed import-style annotation: SignalClient lives in a sibling
        # module and importing it eagerly would create a cycle through
        # alice_speaking.daemon. Type-checkers can still see it via
        # `from .signal_client import SignalClient` at the call site.
        self._signal = signal_client
        # Per-transport inbox for inbound SignalEvents (Phase 2a of plan
        # 01). Keeps Signal's same-sender batching from reaching into
        # the daemon's shared queue.
        # Journaled so a hard kill mid-turn (or with messages still
        # queued) leaves a record the next process turns into a
        # "this request was cut off" turn-log entry.
        self._inbox: JournaledQueue = JournaledQueue(
            inbound_journal, maxsize=inbox_size
        )
        # Tracked so the daemon can drain Signal independently from the
        # rest of shutdown: cancel _produce_task to stop ingesting from
        # signal-cli, then await _inbox.join() to let _consume_task
        # finish anything already queued.
        self._produce_task: Optional[asyncio.Task] = None
        # When True, skip the inbound receive loop in _run and
        # only service outbound sends. Set by the daemon from
        # Config.signal_outbound_only. Multi-tenant deploys use
        # this for non-gateway tenants sharing an account.
        self._outbound_only: bool = False
        self._consume_task: Optional[asyncio.Task] = None
        # Group chat state (see :mod:`alice_speaking.signal_group`).
        self.group_history = signal_group.GroupHistory()
        self.group_rate_limiter = signal_group.GroupRateLimiter()
        # (group_id, source) pairs already logged as group-only principals.
        self._group_principals_seen: set[tuple[str, str]] = set()
        # group id -> display name ("The Example Group"), from the
        # envelope or signal-cli ``listGroups``. Lookups on a miss are
        # throttled to one per GROUP_NAME_RETRY_S.
        self._group_names: dict[str, str] = {}
        self._group_names_tried_at: float = 0.0
        # Our own account's uuid (mentions/quotes may carry only that).
        self._self_uuid: Optional[str] = None
        self._self_uuid_tried_at: float = 0.0
        # Signal number/uuid -> last seen profile name (group members the
        # address book doesn't know), for rendering @mentions.
        self._member_names: dict[str, str] = {}
        # Durable group log (every non-dropped group message + Alice's
        # group replies) and the not-yet-seen chatter queued as context
        # for Alice's next turn on any channel.
        self.group_store = signal_group.GroupStore(group_store_dir)
        self._group_cursor: dict[str, float] = {}
        self._unseen_group: list[tuple[str, signal_group.HistoryEntry]] = []
        # Reactions people put on messages, and Alice's recent messages.
        self.reactions = signal_reactions.ReactionLog(
            reaction_log_path, turns_recovered=inbound_journal is not None
        )
        self._settle_tasks: set[asyncio.Task] = set()
        self._settle_now = asyncio.Event()
        # (group_id, member) -> when we last put a reaction on one of their
        # messages, so an exchange collects at most one thumbs up.
        self._group_reacted_at: dict[tuple[str, str], float] = {}
        self._ack_tasks: set[asyncio.Task] = set()
        # Relayed messages on their way to a peer Alice. Each sender's
        # latest one leaves an event that the next one waits for.
        self._forward_tasks: set[asyncio.Task] = set()
        self._forward_last: dict[str, asyncio.Event] = {}
        self._forward_closing = asyncio.Event()
        self._seed_group_state()

    # ------------------------------------------------------------------
    # Lifecycle (no-op — SignalClient lifecycle stays on the daemon)

    async def start(self) -> None:
        """No-op. The daemon owns ``signal_client.wait_ready()`` because
        the readiness check happens before any transports start.
        """
        return

    async def stop(self) -> None:
        """No-op. The daemon calls ``signal_client.aclose()`` itself
        during shutdown.
        """
        return

    # ------------------------------------------------------------------
    # Inbound — events flow through the per-transport inbox below, not
    # through :meth:`Transport.messages`. Signal's dedup + allowed-sender
    # + per-source batching don't fit the InboundMessage iterator shape.

    def messages(self) -> AsyncIterator[InboundMessage]:
        raise NotImplementedError(
            "SignalTransport doesn't expose messages() — its producer "
            "publishes SignalEvent onto a per-transport inbox the "
            "transport drains itself"
        )

    # ------------------------------------------------------------------
    # Prompt assembly (Phase 6c of plan 01)

    def build_prompt(
        self,
        *,
        sender_name: str,
        stamp: str,
        batch: list[SignalEvent],
        own: bool = False,
        owner_name: str = "",
    ) -> str:
        """Compose the per-turn prompt for one or more Signal envelopes.
        ``own``: the owner wrote them, so their file references work.

        Body lives in
        ``prompts/templates/speaking/turn.signal.md.j2``
        (Plan 04 Phase 5). Pre-flattens the batch into a list of
        ``{body, attachments, timestamp_str}`` dicts so the template
        owns the single-vs-multi rendering branch.
        """
        from prompts import load as load_prompt
        from ..domain.render import capability_prompt_fragment

        messages = []
        for ev in batch:
            env = ev.envelope
            messages.append(
                {
                    "body": (_as_own(ev) if own else env.body)
                    or "(no text — see attachments below)",
                    "attachments": [
                        {
                            "path": att.path,
                            "content_type": att.content_type,
                            "filename": att.filename,
                        }
                        for att in env.attachments
                    ],
                    "timestamp_str": _format_envelope_time(env.timestamp),
                }
            )
        return load_prompt(
            "speaking.turn.signal",
            sender_name=sender_name,
            stamp=stamp,
            messages=messages,
            capability=capability_prompt_fragment("signal", SIGNAL_CAPS),
            reaction_only=all(ev.reaction for ev in batch),
        ) + _secret_note(batch, owner=own, owner_name=owner_name)

    def _seed_group_state(self) -> None:
        """Rebuild group history + the unseen queue from the durable log."""
        import time as _time

        try:
            since = _time.time() - signal_group.HISTORY_MAX_AGE_S
            records = self.group_store.load(since=since)
            self._group_cursor = self.group_store.load_cursor()
        except Exception:  # noqa: BLE001 — never block startup
            log.exception("group log seed failed")
            return
        for gid, entry, action in records:
            self.group_history.add(
                gid,
                entry.sender_name,
                entry.body,
                at=entry.at,
                from_alice=entry.from_alice,
                source=entry.source,
                reaction=entry.reaction,
            )
            if entry.source and entry.sender_name and not entry.from_alice:
                self._member_names.setdefault(entry.source, entry.sender_name)
            if action == "history" and entry.at > self._group_cursor.get(gid, 0.0):
                self._unseen_group.append((gid, entry))

    def take_unseen_group_context(
        self,
        *,
        exclude_group: Optional[str] = None,
        owner_name: str = "",
        hold_others: bool = False,
    ) -> str:
        """Pop group chatter Alice hasn't seen into a prompt preamble.

        ``exclude_group``: the group a group turn is running for — its
        chatter is already in that turn's history block, so it's marked
        seen without being repeated. Advances + persists the cursor.
        ``hold_others``: keep other groups' chatter queued for a later turn.
        """
        if not self._unseen_group:
            return ""
        pending, self._unseen_group = self._unseen_group, []
        if hold_others:
            self._unseen_group = [(g, e) for g, e in pending if g != exclude_group]
            pending = [(g, e) for g, e in pending if g == exclude_group]
        for gid, entry in pending:
            if entry.at > self._group_cursor.get(gid, 0.0):
                self._group_cursor[gid] = entry.at
        self.group_store.save_cursor(self._group_cursor)
        shown = [(g, e) for g, e in pending if g != exclude_group]
        return signal_group.render_unseen_context(shown, self.group_label, owner_name)

    def group_label(self, group_id: str) -> str:
        """Human label for a group: its name, else a short id."""
        name = self._group_names.get(group_id or "")
        # Members can rename the group.
        return signal_group.plain_mentions(name or f"group {(group_id or '')[:8]}")

    async def knows_group(self, group_id: str) -> bool:
        """Its name is known, or can be found out now. After a restart it isn't until somebody writes there."""
        if group_id not in self._group_names:
            try:
                for g in await asyncio.wait_for(self._signal.list_groups(), 10):
                    if isinstance(g.get("name"), str) and g["name"].strip() and g.get("id"):
                        self._group_names.setdefault(g["id"], g["name"].strip())
            except Exception as exc:  # noqa: BLE001 — then it isn't known
                log.warning("group names not found out: %s", type(exc).__name__)
        return group_id in self._group_names

    async def _ensure_group_meta(self, ctx: DaemonContext, env: SignalEnvelope) -> None:
        """Best-effort: cache the group's name and our own uuid before
        routing. Never raises; only queries for allowlisted groups."""
        import time as _time

        gid = env.group_id or ""
        allowed = getattr(getattr(ctx, "cfg", None), "signal_groups", ()) or ()
        if gid not in allowed:
            return
        if env.group_name:
            self._group_names[gid] = env.group_name
        if gid not in self._group_names:
            now = _time.monotonic()
            lister = getattr(self._signal, "list_groups", None)
            if lister is not None and (
                not self._group_names_tried_at
                or now - self._group_names_tried_at >= GROUP_NAME_RETRY_S
            ):
                self._group_names_tried_at = now
                try:
                    for g in await lister():
                        gid_ = g.get("id") or g.get("groupId")
                        name = g.get("name") or g.get("title")
                        if isinstance(gid_, str) and isinstance(name, str) and name.strip():
                            self._group_names[gid_] = name.strip()
                except Exception as exc:  # noqa: BLE001
                    log.info("listGroups failed (group name lookup): %s", exc)
        if self._self_uuid is None and (
            not self._self_uuid_tried_at
            or _time.monotonic() - self._self_uuid_tried_at >= GROUP_NAME_RETRY_S
        ):
            self._self_uuid_tried_at = _time.monotonic()
            getter = getattr(self._signal, "self_uuid", None)
            if getter is not None:
                with contextlib.suppress(Exception):
                    self._self_uuid = await getter()

    def _self_ids(self) -> tuple[str, ...]:
        acct = getattr(self._signal, "account", "") or ""
        return tuple(i for i in (acct, self._self_uuid or "") if i)

    def _mention_name(self, ctx: DaemonContext, span: dict, agent_name: str) -> str:
        if signal_group.span_is_self(span, self._self_ids()):
            return agent_name or "me"
        book = getattr(ctx, "address_book", None)
        for key in ("number", "uuid"):
            addr = span.get(key) or ""
            if not addr:
                continue
            rec = book.lookup_by_native("signal", addr) if book is not None else None
            if rec is not None and getattr(rec, "display_name", ""):
                return rec.display_name
            if addr in self._member_names:
                return self._member_names[addr]
        return span.get("number") or "someone"

    def build_group_prompt(
        self,
        *,
        sender_name: str,
        stamp: str,
        batch: list[SignalEvent],
        owner_name: str,
    ) -> str:
        """Per-turn prompt for a group turn: ACL framing, recent group
        history (context only), the addressing message(s), etiquette."""
        from prompts import load as load_prompt
        from ..domain.render import capability_prompt_fragment

        head = batch[0]
        gid = head.group_id or ""
        actionable = all(ev.actionable for ev in batch)
        addressed = any(getattr(ev, "addressed_by", None) for ev in batch)
        follow_up = any(getattr(ev, "follow_up", False) for ev in batch)
        history = signal_group.render_history(
            self.group_history.recent(gid, before=head.envelope.timestamp / 1000.0)
        )
        messages = []
        for ev in batch:
            env = ev.envelope
            quote = ""
            if getattr(env, "quote_text", ""):
                q = " ".join(env.quote_text.split())
                if len(q) > 200:
                    q = q[:199] + "…"
                author = getattr(env, "quote_author", None) or ""
                who = (
                    "you"
                    if author and author in self._self_ids()
                    else self._member_names.get(author) or "someone"
                )
                quote = f'{who}: "{q}"'
            messages.append(
                {
                    "body": (_as_own(ev) if ev.actionable else env.body)
                    or "(no text — attachment only)",
                    "quote": quote,
                    "attachments": [
                        {
                            "path": att.path,
                            "content_type": att.content_type,
                            "filename": att.filename,
                        }
                        for att in env.attachments
                    ],
                    "timestamp_str": _format_envelope_time(env.timestamp),
                }
            )
        return load_prompt(
            "speaking.turn.signal_group",
            group_label=self.group_label(gid),
            sender_name=sender_name,
            stamp=stamp,
            actionable=actionable,
            addressed=addressed,
            silent_thumbs_up=addressed or follow_up,
            owner_name=owner_name or "the operator",
            history=history,
            messages=messages,
            capability=capability_prompt_fragment("signal", SIGNAL_CAPS),
            reaction_only=all(ev.reaction for ev in batch),
        ) + _secret_note(batch, owner=actionable, owner_name=owner_name, group=True)

    # ------------------------------------------------------------------
    # Dispatcher integration (Phase 2a of plan 01)

    def producer(self, ctx: DaemonContext) -> Optional[asyncio.Task]:
        """Supervisor task that runs Signal's full inbound pipeline.

        Internally schedules two sub-tasks:

        - ``_produce`` reads the Signal RPC, gates by ACL + dedup, and
          pushes :class:`SignalEvent` objects onto :attr:`_inbox`.
        - ``_consume`` drains :attr:`_inbox` in same-sender bursts and
          runs one kernel turn per burst, holding ``ctx._turn_lock``
          across the pre-turn services + handler so it serialises with
          the daemon's main consumer.

        Returning a single supervisor task lets the daemon supervise
        Signal's pipeline with the same start/cancel semantics as any
        other transport. The two sub-tasks shut down together.
        """
        return asyncio.create_task(self._run(ctx), name="sig-produce")

    async def _run(self, ctx: DaemonContext) -> None:
        if not self._outbound_only:
            self._produce_task = asyncio.create_task(
                self._produce(ctx), name="sig-prod-inner"
            )
        self._consume_task = asyncio.create_task(
            self._consume(ctx), name="sig-cons-inner"
        )
        try:
            # return_exceptions=True so cancelling _produce_task during
            # drain doesn't propagate cancellation to _consume_task via
            # gather. Drain explicitly stops _produce, lets _consume
            # finish the inbox, then cancels the supervisor.
            tasks = [t for t in (self._produce_task, self._consume_task) if t is not None]
            await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for task in (self._produce_task, self._consume_task):
                if task is not None:
                    task.cancel()
            for task in (self._produce_task, self._consume_task):
                if task is None:
                    continue
                with contextlib.suppress(BaseException):
                    await task
            raise

    async def drain(self) -> None:
        """Stop ingesting new envelopes; wait for the inbox to fully drain.

        Daemon-orchestrated graceful shutdown: cancels :attr:`_produce_task`
        so signal-cli polling stops (no new events into :attr:`_inbox`),
        then waits for :meth:`_consume` to finish anything already
        queued. Returns when ``_inbox`` is empty and ``task_done`` has
        matched every prior ``put``.

        Caller is expected to subsequently cancel the supervisor task
        returned by :meth:`producer` to release ``_consume_task``.
        """
        if self._produce_task is not None and not self._produce_task.done():
            self._produce_task.cancel()
            with contextlib.suppress(BaseException):
                await self._produce_task
        self._settle_now.set()
        if self._settle_tasks:
            await asyncio.wait(set(self._settle_tasks))
        await self._settle_forwards()
        await self._inbox.join()

    async def _settle_forwards(self) -> None:
        """Shutdown: stop retrying, give requests in flight a moment, then
        cut them off. Each one still reports what it knows."""
        self._forward_closing.set()
        if not self._forward_tasks:
            return
        _, pending = await asyncio.wait(
            set(self._forward_tasks), timeout=_FORWARD_DRAIN_S
        )
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=_FORWARD_REPORT_S)

    def _start_forward(
        self, ctx: DaemonContext, rule: ForwardRule, env: SignalEnvelope, sender_name: str
    ) -> None:
        """Relay one message in the background, after the same sender's
        previous one is settled."""
        previous = self._forward_last.get(env.source)
        settled = asyncio.Event()
        self._forward_last[env.source] = settled
        task = asyncio.create_task(
            self._forward(ctx, rule, env, sender_name, previous, settled),
            name="sig-forward",
        )
        self._forward_tasks.add(task)
        task.add_done_callback(self._forward_tasks.discard)

    async def _forward(
        self,
        ctx: DaemonContext,
        rule: ForwardRule,
        env: SignalEnvelope,
        sender_name: str,
        previous: Optional[asyncio.Event],
        settled: asyncio.Event,
    ) -> None:
        received_at = asyncio.get_running_loop().time()
        result = DeliveryResult(Delivery.NOT_DELIVERED, "interrupted by a shutdown")
        try:
            if previous is not None:
                await previous.wait()
            result = await deliver_forward(
                rule=rule,
                payload=build_forward_payload(
                    body=env.body or "",
                    sender=env.source,
                    sender_name=sender_name,
                    timestamp_ms=env.timestamp,
                    label=rule.label,
                    attachments=env.attachments,
                ),
                token=forward_token(getattr(ctx, "cfg", None)),
                received_at=received_at,
                closing=self._forward_closing,
            )
        except asyncio.CancelledError:
            pass  # cut off before anything was sent; still tell the sender
        except Exception as exc:  # noqa: BLE001 — building the request failed
            result = DeliveryResult(Delivery.NOT_DELIVERED, type(exc).__name__)
        finally:
            settled.set()
            if self._forward_last.get(env.source) is settled:
                del self._forward_last[env.source]

        if result.outcome is Delivery.DELIVERED:
            log.info(
                "signal forward: ts=%d from=%s -> %s (%s); local inbox skipped%s",
                env.timestamp,
                env.source,
                rule.target,
                rule.label,
                f" (sent {result.sends} times)" if result.sends > 1 else "",
            )
            return
        unknown = result.outcome is Delivery.UNKNOWN
        log.warning(
            "signal forward %s (ts=%d sender=%s target=%s label=%s sends=%d): %s",
            "unconfirmed" if unknown else "failed",
            env.timestamp,
            env.source,
            rule.target,
            rule.label,
            result.sends,
            result.detail,
        )
        if unknown:
            waited = asyncio.get_running_loop().time() - received_at
            with contextlib.suppress(asyncio.CancelledError):
                await pause(_UNKNOWN_NOTICE_AFTER_S - waited, self._forward_closing)
        told = False
        try:
            await asyncio.wait_for(
                self._signal.send(
                    env.source, _NOTICE_UNKNOWN if unknown else _NOTICE_NOT_DELIVERED
                ),
                _NOTICE_TIMEOUT_S,
            )
            told = True
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            # Cancelled = shutting down: still leave the surface below.
            log.warning(
                "signal forward notice not confirmed (sender=%s): %s",
                env.source,
                type(exc).__name__,
            )
        _write_forward_surface(
            ctx=ctx,
            sender=env.source,
            rule=rule,
            result=result,
            told_sender=told,
            timestamp_ms=env.timestamp,
        )

    async def _produce(self, ctx: DaemonContext) -> None:
        """Push raw Signal envelopes onto the per-transport inbox.

        Owns ACL gating (``ctx.address_book.is_allowed``), envelope
        dedup (``ctx.dedup``), and display-name resolution — all the
        per-source state that used to live in
        ``SpeakingDaemon._signal_producer``.
        """
        from .base import ChannelRef

        async for env in self._signal.receive():
            if getattr(env, "reaction", None) is not None:
                try:
                    event = await self._route_reaction(ctx, env)
                except Exception:  # noqa: BLE001 — never stop listening over an emoji
                    log.exception("signal reaction handling failed")
                    event = None
                if event is not None:
                    task = asyncio.create_task(self._settle(event), name="sig-reaction")
                    self._settle_tasks.add(task)
                    task.add_done_callback(self._settle_tasks.discard)
                continue
            if getattr(env, "group_id", None) is not None:
                await self._ensure_group_meta(ctx, env)
                event = self._route_group_envelope(ctx, env)
                if event is not None:
                    await self._inbox.put(event)
                continue
            if not ctx.address_book.is_allowed("signal", env.source):
                log.info("ignoring envelope from %s", env.source)
                continue
            if ctx.dedup.seen(env.timestamp):
                log.debug("duplicate ts=%d; skipping", env.timestamp)
                continue
            ctx.dedup.mark(env.timestamp)
            sender_name = ctx.address_book.display_name_for("signal", env.source)
            # Sender-based dispatch fork — if a forward rule covers
            # this sender, POST the envelope to a peer Alice via A2A
            # JSON-RPC and skip the local inbox entirely. Forwarding
            # wins over the mid-turn divert below: a forwarded sender
            # is explicitly NOT Alice's conversation to hold, so
            # stitching their follow-up into her local turn would be
            # wrong.
            #
            # The POST runs in the background: a slow peer must not hold up
            # everyone else's messages. Whatever its outcome we do NOT fall
            # through to the local inbox: cross-tenant leakage (one
            # user's message handled by a different household's Alice)
            # breaks the isolation the forward is designed to enforce.
            # See :mod:`alice_speaking.signal_dispatch`.
            dispatch_cfg = getattr(getattr(ctx, "cfg", None), "signal_dispatch", None)
            rule = dispatch_cfg.lookup(env.source) if dispatch_cfg else None
            if rule is not None:
                self._start_forward(ctx, rule, env, sender_name)
                continue
            if await self._answers_a_request(ctx, env) or await self._answers_a_notice(ctx, env):
                continue
            self.reactions.answered(env.source, env.timestamp)
            # "Private", "not private": a switch for phone calls, decided by code. No turn.
            private = getattr(getattr(ctx, "_calls", None), "private", None)
            if private is not None and (on := private.texted(env)) is not None:
                task = asyncio.create_task(private.switch(ctx, env, sender_name, on), name="sig-private")
                self._ack_tasks.add(task)
                task.add_done_callback(self._ack_tasks.discard)
                continue
            event = SignalEvent(envelope=env, sender_name=sender_name)
            # Mid-turn context injection: if Alice is currently in a
            # turn for THIS same Signal channel, divert the message
            # into her active-turn inbox so the PostToolUse hook can
            # surface it as additionalContext at the next tool
            # boundary. ``divert_to_mid_turn`` returns False when no
            # in-flight turn matches — fall through to the normal
            # per-transport inbox in that case.
            channel = ChannelRef(transport="signal", address=env.source, durable=True)
            divert = getattr(ctx, "divert_to_mid_turn", None)
            owner_name = getattr(getattr(getattr(ctx, "_personae", None), "user", None), "name", "") or ""
            text = (env.body or "") + _secret_note(
                [event],
                owner=signal_group.is_owner_source(ctx.address_book, owner_name, env.source),
                owner_name=owner_name,
            )
            if divert is not None and divert(channel, text, event):
                # Mid-turn stitch: the message rolled into the active
                # turn instead of starting a new one. Fire a reaction
                # on the inbound so the sender sees "yes, caught it"
                # immediately — otherwise there's no signal back to
                # them until Alice's reply lands. Fire-and-forget;
                # failure inside ``react`` is logged, never raised.
                ack_emoji = ""
                speaking_cfg = getattr(getattr(ctx, "cfg", None), "speaking", None)
                if isinstance(speaking_cfg, dict):
                    ack_emoji = speaking_cfg.get("inbound_stitch_ack_emoji", "") or ""
                if ack_emoji:
                    asyncio.create_task(
                        self.react(channel, env.timestamp, ack_emoji),
                        name="sig-stitch-ack",
                    )
                continue
            await self._inbox.put(event)

    def _route_group_envelope(
        self, ctx: DaemonContext, env: SignalEnvelope
    ) -> Optional["SignalEvent"]:
        """Apply the group policy to one inbound group message.

        Returns a :class:`SignalEvent` when a group turn should run, else
        ``None`` (dropped, or recorded in the history buffer only). Group
        messages bypass the 1:1 unknown-number filter (members of an
        allowlisted group may talk), the A2A forward rules (those are for
        DMs) and the mid-turn divert (a member's text must never be
        stitched into another sender's — possibly actionable — turn).
        """
        gid = env.group_id or ""
        cfg = getattr(ctx, "cfg", None)
        allowed_groups = getattr(cfg, "signal_groups", ()) or ()
        book = ctx.address_book
        record = book.lookup_by_native("signal", env.source)
        personae = getattr(ctx, "_personae", None)
        owner_name = getattr(getattr(personae, "user", None), "name", None)
        agent_name = getattr(getattr(personae, "agent", None), "name", None) or ""
        is_owner = signal_group.is_owner_source(book, owner_name, env.source)
        if record is not None:
            sender_name = record.display_name
        else:
            sender_name = signal_group.plain_mentions(env.source_name or env.source)
        account = getattr(self._signal, "account", "") or ""
        if env.source_name:
            self._member_names[env.source] = env.source_name
        if record is not None:
            self._member_names.setdefault(env.source, record.display_name)

        # Cheap pre-checks before dedup / addressed detection.
        if gid not in allowed_groups:
            log.info("ignoring group message from non-allowlisted group %s", gid)
            return None
        if ctx.dedup.seen(env.timestamp):
            log.debug("duplicate group ts=%d; skipping", env.timestamp)
            return None
        ctx.dedup.mark(env.timestamp)

        # Signal sends @mentions as U+FFFC placeholders + a span list; put
        # the names back so the turn (and history) read "hi @Alice".
        spans = getattr(env, "mention_spans", None) or []
        if spans or signal_group.MENTION_PLACEHOLDER in (env.body or ""):
            env.body = signal_group.resolve_mentions(
                env.body or "",
                spans,
                lambda sp: self._mention_name(ctx, sp, agent_name),
            )

        if record is None and (gid, env.source) not in self._group_principals_seen:
            self._group_principals_seen.add((gid, env.source))
            log.info(
                "group-only principal: %s (%s) in group %s",
                sender_name, env.source, gid,
            )
            with contextlib.suppress(Exception):
                ctx.events.emit(
                    "signal_group_principal",
                    group_id=gid,
                    source=env.source,
                    display_name=sender_name,
                    scope="group-only",
                )

        addressed_by = signal_group.is_addressed(
            body=env.body,
            agent_name=agent_name,
            account=account,
            mentions=env.mentions,
            quote_author=env.quote_author,
            alice_spoke_at=self.group_history.alice_spoke_at(gid),
            self_ids=self._self_ids(),
        )
        decision = signal_group.decide(
            group_id=gid,
            allowed_groups=allowed_groups,
            source=env.source,
            account=account,
            is_owner=is_owner,
            blocked=record is not None and not record.allowed,
            addressed_by=addressed_by,
            quiet=signal_group.in_group_quiet_hours(),
            rate_ok=lambda: self.group_rate_limiter.allow(gid),
        )
        debug: dict = {}
        if decision.addressed_by is None and decision.action != "drop":
            # Addressing inputs (never the body) so a missed "was I
            # talked to?" call can be debugged from the event log.
            debug = {
                "mention_ids": [
                    sp.get("number") or sp.get("uuid") or ""
                    for sp in (getattr(env, "mention_spans", None) or [])
                ]
                or list(env.mentions),
                "quote_author": env.quote_author,
                "has_name": bool(
                    agent_name
                    and signal_group._name_pattern(agent_name).search(env.body or "")
                ),
                "self_ids": list(self._self_ids()),
                "alice_spoke_at": self.group_history.alice_spoke_at(gid),
            }
        with contextlib.suppress(Exception):
            ctx.events.emit(
                "signal_group_inbound",
                group_id=gid,
                source=env.source,
                sender_name=sender_name,
                action=decision.action,
                reason=decision.reason,
                addressed_by=decision.addressed_by,
                actionable=decision.actionable,
                **debug,
            )
        if decision.action == "drop":
            log.info("dropping group message from %s: %s", env.source, decision.reason)
            return None
        follow_up = decision.addressed_by is None and self._is_follow_up(env, sender_name)
        # What others write is only text, in this turn and wherever it is
        # repeated later (history, turn log, the owner's next turn).
        if not is_owner:
            env.body = signal_group.plain_mentions(env.body or "")
            for att in env.attachments:
                att.filename = signal_group.plain_mentions(att.filename or "") or None
        if not signal_group.is_owner_source(book, owner_name, env.quote_author or ""):
            env.quote_text = signal_group.plain_mentions(env.quote_text)
        if is_owner:
            self.reactions.answered(signal_group.group_address(gid), env.timestamp)
        # Every non-dropped message becomes context for later group turns.
        body = env.body or ""
        if env.attachments:
            body = (body + f" [+{len(env.attachments)} attachment(s)]").strip()
        entry = self.group_history.add(
            gid, sender_name, body, at=env.timestamp / 1000.0, source=env.source
        )
        self.group_store.append(gid, entry, action=decision.action)
        if decision.action != "turn":
            # Not a turn — but Alice must still learn it was said: queue
            # it as context for her next turn (any channel).
            self._unseen_group.append((gid, entry))
            if follow_up and not signal_group.in_group_quiet_hours():
                self._spawn_follow_up_ack(ctx, env)
            return None
        return SignalEvent(
            envelope=env,
            sender_name=sender_name,
            actionable=decision.actionable,
            addressed_by=decision.addressed_by,
            follow_up=follow_up,
        )

    # -- reactions people put on messages (see signal_reactions) ---------

    async def _route_reaction(
        self, ctx: DaemonContext, env: SignalEnvelope
    ) -> Optional["SignalEvent"]:
        """Record one inbound reaction. Returns an event only when it
        deserves a turn (see :mod:`.signal_reactions`)."""
        raw = env.reaction
        assert raw is not None
        gid = env.group_id
        book = ctx.address_book
        cfg = getattr(ctx, "cfg", None)
        personae = getattr(ctx, "_personae", None)
        owner_name = getattr(getattr(personae, "user", None), "name", None)
        is_owner = signal_group.is_owner_source(book, owner_name, env.source)
        record = book.lookup_by_native("signal", env.source)
        if gid is not None:
            decision = signal_group.decide(
                group_id=gid,
                allowed_groups=getattr(cfg, "signal_groups", ()) or (),
                source=env.source,
                account=getattr(self._signal, "account", "") or "",
                is_owner=is_owner,
                blocked=record is not None and not record.allowed,
                addressed_by=None,
                quiet=False,
                rate_ok=lambda: False,
            )
            if decision.action == "drop":
                log.info("ignoring group reaction: %s", decision.reason)
                return None
            await self._ensure_group_meta(ctx, env)
            chat = signal_group.group_address(gid)
            sender_name = record.display_name if record else env.source_name or env.source
            self._member_names.setdefault(env.source, sender_name)
        else:
            if not book.is_allowed("signal", env.source):
                log.info("ignoring reaction from %s", env.source)
                return None
            dispatch_cfg = getattr(cfg, "signal_dispatch", None)
            if dispatch_cfg and dispatch_cfg.lookup(env.source) is not None:
                # Another household's conversation: nothing of it stays here.
                log.info("ignoring reaction from a relayed sender")
                return None
            chat = env.source
            sender_name = book.display_name_for("signal", env.source)
        if ctx.dedup.seen(env.timestamp):
            return None
        ctx.dedup.mark(env.timestamp)
        if await self._answers_a_request(ctx, env) or await self._answers_a_notice(ctx, env):
            return None

        ts = raw.target_timestamp
        mine = self.reactions.find_sent(chat, ts)
        said = self._find_group_message(gid, ts) if gid is not None and mine is None else None
        if mine is not None:
            target = f'your message: "{signal_reactions.excerpt(mine.text)}"'
        elif said is not None:
            whose = "their own" if said.source == env.source else f"{said.sender_name}'s"
            target = f'{whose} message: "{signal_reactions.excerpt(said.body)}"'
        elif not env.from_self_sync and set(raw.target_authors) & set(self._self_ids()):
            target = "an earlier message of yours"
        else:
            target = "an earlier message"
        reaction = signal_reactions.Reaction(
            chat=chat,
            source=env.source,
            sender_name=sender_name,
            emoji=signal_reactions.clean_emoji(raw.emoji),
            target_ts=ts,
            ts=env.timestamp,
            target=target,
            removed=raw.removed,
        )
        turn_for = set()
        if is_owner:
            turn_for = {signal_reactions.NO, signal_reactions.UNCLEAR}
        # In a group only the owner's 👍 can be an answer, and not to a
        # question put to somebody else.
        if gid is None or (
            is_owner
            and mine is not None
            and not silent_ack.meant_for_someone_else(
                mine.text, sender_name, self._member_names.values()
            )
        ):
            turn_for.add(signal_reactions.YES)
        outcome = self.reactions.add(reaction, turn_for=turn_for)
        with contextlib.suppress(Exception):
            ctx.events.emit(
                "signal_reaction_inbound",
                group_id=gid,
                source=env.source,
                emoji=reaction.emoji,
                removed=raw.removed,
                target_found=mine is not None or said is not None,
                outcome=outcome,
            )
        if outcome != "turn" or mine is None:
            return None
        env.body = signal_reactions.turn_text(reaction, mine.text)
        return SignalEvent(
            envelope=env,
            sender_name=signal_group.plain_mentions(sender_name),
            actionable=gid is not None and is_owner,
            reaction=reaction,
        )

    async def _settle(self, event: "SignalEvent") -> None:
        """Queue the turn for a reaction once it has stood for a moment."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._settle_now.wait(), signal_reactions.SETTLE_S)
        assert event.reaction is not None
        if self.reactions.ready(event.reaction):
            await self._inbox.put(event)

    def _find_group_message(self, gid: str, ts: int) -> Optional[signal_group.HistoryEntry]:
        """A member's message by its Signal timestamp: recent, else on disk."""
        found = self.group_history.find(gid, ts)
        if found is None:
            for g, e, _ in self.group_store.load(since=ts / 1000.0 - 1):
                if g == gid and round(e.at * 1000) == ts and not (e.from_alice or e.reaction):
                    return e
        return found

    def _file_in_history(self, shown: list[signal_reactions.Reaction]) -> None:
        """Reactions Alice has now seen join their group's recent history."""
        for r in shown:
            gid = signal_group.parse_group_address(r.chat)
            if gid is None:
                continue
            entry = self.group_history.add(
                gid,
                signal_group.plain_mentions(r.sender_name),
                r.what(),
                at=r.ts / 1000.0,
                source=r.source,
                reaction=True,
            )
            self.group_store.append(gid, entry, action="reaction")

    def take_reaction_context(self, chat: str) -> str:
        """Reactions in ``chat`` that Alice hasn't seen, as a prompt block.
        Each is shown once; call after the prompt's history is rendered."""
        shown = self.reactions.take(chat)
        self._file_in_history(shown)
        return signal_reactions.render_context(shown)

    def _claim_reactions(self, batch: list[SignalEvent]) -> list[SignalEvent]:
        """``batch`` without reactions that were taken back or changed while
        they waited for their turn."""
        live = []
        for ev in batch:
            if ev.reaction is not None:
                if not self.reactions.claim(ev.reaction):
                    continue
                self._file_in_history([ev.reaction])
            live.append(ev)
        return live

    # -- thumbs up when there's nothing to say (see silent_ack) ----------

    def _is_follow_up(self, env: SignalEnvelope, sender_name: str) -> bool:
        """Call before ``env`` itself is added to the history."""
        if env.attachments:
            return False
        now = time.time()
        return silent_ack.is_follow_up(
            body=env.body,
            source=env.source,
            sender_name=sender_name,
            at=env.timestamp / 1000.0,
            now=now,
            history=[
                e
                for e in self.group_history.recent(env.group_id or "", now=now)
                if not e.reaction
            ],
            member_names=self._member_names,
            mentions=env.mentions,
            quote_author=env.quote_author,
        )

    def _spawn_follow_up_ack(self, ctx: DaemonContext, env: SignalEnvelope) -> None:
        """React to a group message no turn will run for. Fire-and-forget."""
        if self.reacted_in_exchange(env.group_id or "", env.source):
            return
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(
                self.acknowledge(
                    ctx,
                    ChannelRef(
                        transport="signal",
                        address=signal_group.group_address(env.group_id or ""),
                        durable=True,
                    ),
                    env.source,
                    env.timestamp,
                    reason="group_follow_up",
                ),
                name="sig-group-ack",
            )
            self._ack_tasks.add(task)
            task.add_done_callback(self._ack_tasks.discard)

    def reacted_in_exchange(self, group_id: str, source: str) -> bool:
        """True when we already reacted to this member in the current
        exchange: within ``EXCHANGE_S``, and Alice hasn't posted since."""
        at = self._group_reacted_at.get((group_id, source))
        if at is None or time.time() - at > silent_ack.EXCHANGE_S:
            return False
        return at >= (self.group_history.alice_spoke_at(group_id) or 0.0)

    async def acknowledge(
        self,
        ctx: DaemonContext,
        channel: ChannelRef,
        author: str,
        target_timestamp: int,
        *,
        reason: str,
        **fields: Any,
    ) -> None:
        """Put the "nothing to add" thumbs up on ``author``'s message."""
        ok = await self.react(
            channel, target_timestamp, silent_ack.THUMBS_UP, target_author=author
        )
        with contextlib.suppress(Exception):
            ctx.events.emit(
                "signal_silent_ack",
                channel=channel.address,
                source=author,
                reason=reason,
                ok=ok,
                **fields,
            )

    async def _consume(self, ctx: DaemonContext) -> None:
        """Drain the inbox in same-sender bursts and run one turn per burst."""
        from .._dispatch import handle_signal

        while True:
            head = await self._inbox.get()
            batch = [head]
            try:
                batch = self._drain_batch(head)
                async with ctx._turn_lock:
                    live = self._claim_reactions(batch)
                    if not live:
                        self._inbox.finish(batch)
                        continue
                    # Plan 01 Phase 6b routes the compaction policy
                    # through CompactionTrigger.should_run; pass the
                    # batch head so the deep-thread deferral hook (TODO
                    # — needs SessionDepthSignal) has the inbound event
                    # to inspect.
                    ctx.face.set_state("thinking")
                    try:
                        self._inbox.begin(batch)
                        await ctx._pre_turn(live[0])
                        await handle_signal(ctx, live)
                    finally:
                        # Send-now chat corrections the turn never drained
                        # fall back to their own queued turn.
                        flush = getattr(ctx, "_flush_chat_injects", None)
                        if flush is not None:
                            with contextlib.suppress(Exception):
                                flush()
                        ctx.face.set_idle()
                # Only on a turn that ran to completion (handle_signal
                # wrote its turn-log entries). A cancelled turn keeps
                # its journal records for the next process.
                self._inbox.finish(batch)
            except Exception:  # noqa: BLE001
                log.exception("signal consume error")
                with contextlib.suppress(Exception):
                    self._inbox.finish(batch)
            finally:
                self._inbox.task_done()

    def _drain_batch(self, head: SignalEvent) -> list[SignalEvent]:
        """Coalesce all currently-queued :class:`SignalEvent` objects from
        ``head``'s source into a batch.

        Best-effort coalescing: anything that arrives during the turn this
        batch produces will hit the next consumer iteration. Like Claude
        Code, queued input applies to the NEXT turn, not the current one.

        Events from a different sender stay on the inbox in their original
        order — they're popped, classified, and (when not part of the
        current batch) put back. Each ``get_nowait`` is matched by a
        ``task_done`` for queue-counter symmetry.
        """
        batch: list[SignalEvent] = [head]
        held: list[SignalEvent] = []
        while True:
            try:
                ev = self._inbox.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._inbox.task_done()
            if ev.batch_key == head.batch_key:
                batch.append(ev)
            else:
                held.append(ev)
        for ev in held:
            self._inbox.put_nowait(ev)
        return batch

    def requeue(self, events: list[SignalEvent]) -> None:
        """Put messages a running turn held but never read back in line,
        ahead of whatever arrived after them. Never drops one: these were
        already accepted, so ``maxsize`` doesn't apply."""
        waiting: list[SignalEvent] = []
        while not self._inbox.empty():
            waiting.append(self._inbox.get_nowait())
            self._inbox.task_done()
        limit, self._inbox._maxsize = self._inbox._maxsize, 0
        try:
            for ev in [*events, *waiting]:
                self._inbox.put_nowait(ev)
        finally:
            self._inbox._maxsize = limit

    async def handle(self, ctx: DaemonContext, event: SignalEvent) -> None:
        """Run one turn for one Signal event.

        Reachable only through Phase 3's registry dispatch — Signal's
        own consumer loop drives turns in Phase 2a. Kept for protocol
        conformance and as the entry point an external caller (a test,
        a future replay tool) can use to drive a single signal turn
        without spinning up the inbox loop.
        """
        from .._dispatch import handle_signal

        await handle_signal(ctx, [event])

    # ------------------------------------------------------------------
    # Outbound

    async def send(self, out: OutboundMessage) -> int:
        """Render Alice's text per :data:`SIGNAL_CAPS`, then send chunk-by-chunk.

        ``render()`` strips markdown (Signal renders none) and chunks to
        ``SIGNAL_CAPS.max_message_bytes`` (2000). Each chunk is delivered
        as a separate Signal message. When there are multiple chunks we
        prepend ``(i/N)`` so the recipient can see they go together. When
        there's only one chunk, no prefix — looks like a normal message.

        Attachments ride on the FIRST chunk only. signal-cli stores the
        attachment alongside the message; sending it on every chunk
        would multiply the upload and look like duplicate media.

        Returns the number of chunks delivered (0 when ``render`` produces
        an empty list — e.g. text was whitespace).
        """
        # Lazy import: alice_speaking.render imports transports.base, so
        # importing it at module scope would cycle through this module
        # back to render before render finishes initializing.
        from ..domain.render import render

        chunks = render(out.text, self.caps)
        if not chunks:
            log.debug("signal send: render produced no chunks; nothing to do")
            return 0

        recipient = out.destination.address
        group_id = signal_group.parse_group_address(recipient)
        if group_id is not None:
            # Alice's own group replies are context for later group turns
            # (and open the "active exchange" window for follow-up questions).
            entry = self.group_history.add(group_id, "", out.text, from_alice=True)
            self.group_store.append(group_id, entry, action="alice")
        attachments = list(out.attachments) if out.attachments else None
        total = len(chunks)
        for i, chunk in enumerate(chunks, start=1):
            payload = f"({i}/{total}) {chunk}" if total > 1 else chunk
            # signal-cli's _CHUNK_LIMIT is 4000 chars and our chunks are
            # ≤2000 bytes (≤2000 chars in the worst case), so SignalClient
            # treats each call as one message and won't add its own (i/N).
            sent = await self._signal.send(
                recipient,
                payload,
                attachments=attachments if i == 1 else None,
            )
            for ts in sent if isinstance(sent, list) else ():
                self.reactions.sent(recipient, ts, chunk)
        return total

    async def send_notice(self, address: str, text: str, attachments: Optional[list[str]] = None) -> list[int]:
        """A notice of the privacy check, to the owner, or a request for his yes. It
        quotes what was stopped, so nothing here remembers its text (see ``send``)."""
        files = {"attachments": attachments} if attachments else {}
        return await self._signal.send(address, text, private=True, **files)

    async def take_back(self, address: str, timestamp: int) -> None:
        """Delete a message of ours in that chat."""
        await self._signal.remote_delete(address, timestamp)

    def _last_message_to(self, ctx: DaemonContext, source: str) -> int:
        """Timestamp of the last ordinary message to that person, under whichever of
        their Signal ids it went out, and also if that was before a restart; else 0."""
        person = ctx.address_book.lookup_by_native("signal", source)
        ids = {source} | {c.address for c in (person.channels if person else ()) if c.transport == "signal"}
        return max(max(self.reactions.last_sent(i), *self.sent_message_timestamps(i, 0), 0) for i in ids)

    async def _answers_a_request(self, ctx: DaemonContext, env: SignalEnvelope) -> bool:
        """A 👍, 👎, "yes" or "no" to something that needs this person's yes, in their
        own chat (:mod:`alice_speaking.approvals`). Plain code; there is no turn."""
        approvals = getattr(ctx, "approvals", None)
        if approvals is None or env.group_id is not None:
            return False
        user = getattr(getattr(ctx, "_personae", None), "user", None)
        if signal_group.is_owner_source(ctx.address_book, getattr(user, "name", None), env.source):
            person = ""
        else:
            record = ctx.address_book.lookup_by_native("signal", env.source)
            if record is None or not record.id:
                return False
            person = record.id
        try:
            if env.reaction is not None:
                return await approvals.reacted(person, env.reaction.target_timestamp, env.reaction.emoji, env.reaction.removed)
            return not env.attachments and await approvals.answered(
                person, env.body, env.quote_timestamp, self._last_message_to(ctx, env.source))
        except Exception as exc:  # noqa: BLE001 — never stop listening over it
            log.error("answer to a request failed: %s", type(exc).__name__)
            return False

    async def _answers_a_notice(
        self, ctx: DaemonContext, env: SignalEnvelope
    ) -> bool:
        """The owner's 👍 or "send it" to a notice about a stopped message, in
        his own chat: plain code deals with it, there is no turn."""
        privacy = getattr(ctx, "privacy", None)
        personae = getattr(ctx, "_personae", None)
        if (
            privacy is None
            or env.group_id is not None
            or not signal_group.is_owner_source(
                ctx.address_book,
                getattr(getattr(personae, "user", None), "name", None),
                env.source,
            )
        ):
            return False
        try:
            if env.reaction is not None:
                return await privacy.reacted(
                    env.reaction.target_timestamp, env.reaction.emoji, env.reaction.removed
                )
            return not env.attachments and await privacy.answered(
                env.body,
                env.quote_timestamp,
                self._last_message_to(ctx, env.source),
            )
        except Exception as exc:  # noqa: BLE001 — never stop listening over it
            log.error("answer to a privacy notice failed: %s", type(exc).__name__)
            return False

    def sent_message_timestamps(self, address: str, since_ms: int) -> set[int]:
        """Timestamps of messages (not reactions) we sent to ``address``
        since ``since_ms``. Empty when the client doesn't track them."""
        getter = getattr(self._signal, "sent_message_timestamps", None)
        if getter is None:
            return set()
        try:
            return set(getter(address, since_ms))
        except Exception:  # noqa: BLE001 — advisory only
            log.exception("sent_message_timestamps lookup failed")
            return set()

    async def typing(self, channel: ChannelRef, on: bool) -> None:
        """Drive the typing-indicator heartbeat for a recipient."""
        if on:
            await self._signal.start_typing(channel.address)
        else:
            await self._signal.stop_typing(channel.address)

    async def push_lifecycle_event(self, channel: ChannelRef, event: dict) -> None:
        """No-op: Signal has no streaming channel. ``SIGNAL_CAPS.lifecycle_events``
        is False so the bridge handler short-circuits before reaching
        here; this stub exists so the runtime-checkable ``Transport``
        protocol is still satisfied structurally."""
        return None

    async def set_message_state(
        self,
        channel: ChannelRef,
        target_timestamp: int,
        state: str,
    ) -> None:
        """React to a prior inbound message with the emoji for ``state``.

        Known states: ``received`` (we accepted it), ``replied`` (we sent
        a response), ``abandoned`` (we gave up — error or no reply).
        Unknown states are logged and skipped. Reactions are cosmetic;
        any RPC failure is swallowed rather than failing the turn.
        """
        if signal_group.parse_group_address(channel.address) is not None:
            # No 👀/✅ state reactions in group chats — noisy for everyone
            # else in the room, and the author isn't the channel address.
            return
        emoji = _STATE_EMOJI.get(state)
        if not emoji:
            log.warning("unknown signal message state %r; skipping", state)
            return
        try:
            await self._signal.send_reaction(
                recipient=channel.address,
                target_author=channel.address,
                target_timestamp=target_timestamp,
                emoji=emoji,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "send_reaction failed (ts=%d state=%s): %s",
                target_timestamp,
                state,
                exc,
            )

    async def react(
        self,
        channel: ChannelRef,
        target_timestamp: int,
        emoji: str,
        *,
        target_author: Optional[str] = None,
    ) -> bool:
        """React to a prior inbound message with an explicit emoji.

        Companion to :meth:`set_message_state` — same wire protocol, but
        the caller supplies the emoji rather than naming a state. Used
        for the mid-turn stitch ack from :meth:`_produce`: when a
        follow-up gets diverted into the active turn's context inbox,
        the sender needs an immediate cue that the message was caught
        (the eventual reply can be a minute or more out).

        ``target_author`` is who wrote the message; required for a group,
        where the channel address isn't a person. Defaults to the 1:1 peer.

        Empty emoji is a no-op so callers can pass the config value
        through without an extra branch. RPC failures are logged, never
        raised — reactions are cosmetic and must never trip a turn.
        Returns whether the reaction went out.
        """
        author = target_author or channel.address
        group_id = signal_group.parse_group_address(channel.address)
        if not emoji or (group_id is not None and not target_author):
            return False
        if group_id is not None:
            # Recorded up front so a second message can't slip in a second one.
            self._group_reacted_at[(group_id, author)] = time.time()
        try:
            await self._signal.send_reaction(
                recipient=channel.address,
                target_author=author,
                target_timestamp=target_timestamp,
                emoji=emoji,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "send_reaction failed (ts=%d emoji=%s): %s",
                target_timestamp,
                emoji,
                exc,
            )
            return False
        return True
