"""Speaking Alice's outer loop.

Three producers feed one serial consumer:
- signal_client.receive(): user envelopes from Signal
- surface_watcher: files that thinking Alice drops into inner/surface/
- emergency_watcher: files that external monitors drop into inner/emergency/

The consumer processes one event at a time — Alice is a single mind juggling
messages and surfaced thoughts, not a parallel worker pool.

Context persistence (v3, see
cortex-memory/reference/design-unified-context-compaction.md):

- Layer 1: session_id is persisted to ``inner/state/session.json`` after
  every ResultMessage. On startup the daemon reads it back and passes
  ``resume=`` on the first turn, so the daemon wakes warm after a
  restart.
- Layer 2: if session.json is missing / corrupt, or the SDK session
  JSONL has been deleted, or resume= fails at runtime, the daemon falls
  back to a silent bootstrap turn that injects render_for_prompt of the
  recent turn_log. That turn's session_id becomes the active session.
- Compaction: after each turn, if effective context tokens (input +
  cache_read + cache_creation) exceed
  ``cfg.speaking["context_compaction_threshold"]``, a flag is set. The
  consumer runs a silent compaction turn before the next event, writes
  a 4-part summary to ``inner/state/context-summary.md``, rolls the
  session, and injects the summary + tail(5) turns on the next turn.

Outbox (v3):

- The daemon no longer auto-sends the final assistant text. Alice must
  call the ``send_message`` tool explicitly. A turn that closes without
  any send_message call logs a ``missed_reply`` event for auditing.
  Exception: a Signal turn that ran to a clean end, never tried to send
  and leaves no question or request unanswered logs ``silent_turn``, and
  the sender gets a 👍 (see ``silent_ack``).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
import os
import pathlib
import signal as _signal
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .transports.a2a import A2ATransport
    from .transports.discord import DiscordTransport
    from .transports.gmail import GmailTransport

from core import people as people_module
from core.config.auth import ensure_auth_env
from core.config.model_aliases import CLAUDE_BACKENDS, resolve_model
from core.kernel import KernelSpec, make_kernel
from core.note_fields import NoteFields
from claude_agent_sdk import HookMatcher
from . import _dispatch as _dispatch_module
from . import auto_fix as auto_fix_module
from . import calls as calls_module
from .call_answer import CallAnswer
from . import cron_hook as cron_hook_module
from . import factory as factory_module
from . import one_at_a_time as one_at_a_time_module
from . import only_informs as only_informs_module
from . import said as said_module
from . import session_fork as session_fork_module
from . import talk_session as talk_session_module
from . import signal_group as signal_group_module
from . import subject_agents as subject_agents_module
from . import home_box as home_box_module
from . import wall as wall_module
from .infra.signal_door import take_key as take_door_key
from . import signal_outbound as signal_outbound_module
from . import silent_ack as silent_ack_module
from . import stage_run_client as stage_run_client_module
from . import text_talk as text_talk_module
from . import tools as tools_module
from . import worker_markers as worker_markers_module
from . import worker_report as worker_report_module
from .domain import principals as principals_module
from .domain import session_state
from .domain.principals import AddressBook, PrincipalRecord
from .domain.turn_log import TurnLog, new_turn
from .infra import config as config_module
from .infra import own_commands
from .infra.config import Config
from .infra.events import EventLogger
from .infra.face_presence import FacePresence
from .infra.signal_rpc import SignalRPC as SignalClient
from .internal import (
    BackgroundTaskCompleteEvent,
    BackgroundTaskCompletionSource,
    CozyHemEventSubscriber,
    EmergencyEvent,
    EmergencyWatcher,
    IdleEvent,
    IdleFlushSource,
    SurfaceEvent,
    SurfaceWatcher,
)
from .pipeline import compaction as compaction_module
from .pipeline.dedup import DedupStore
from .pipeline.drafts import persist_reply_attachments
from .outbound_privacy import OutboundRefused, PrivacyGuard
from .pipeline.outbox import OutboxRouter
from .pipeline.quiet_hours import QuietQueue, is_quiet_hours
from .pipeline.quiet_queue_runner import QuietQueueRunner
from .tools.messaging import SELF_RECIPIENT, ResolvedRecipient
from .transports import (
    CLITransport,
    ChannelRef,
    SignalTransport,
    ViewerChatTransport,
    WSTransport,
)

# DiscordTransport is imported lazily below, only when the daemon is actually
# configured to use Discord. Module-top ``import discord`` in transports.discord
# would otherwise crash the daemon at import time when discord.py isn't
# installed (e.g. stale worker image after a Dockerfile bump).
# Per-transport event dataclasses live next to their transports
# (transport events: Plan 01 Phase 2; SurfaceEvent / EmergencyEvent:
# Phase 3). Daemon no longer touches them directly — the registry
# routes by ``type(event)``. These re-imports stay so existing
# external callers (tests, the viewer's narrative dump) keep their
# ``from alice_speaking.daemon import …Event`` paths working.
from .diagnostics import ContextProbe
from .internal.mid_turn_store import MidTurnStore, recover as recover_mid_turn
from .internal.inbound_journal import (
    InboundJournal,
    JournaledQueue,
    event_ts,
    original_ts as inbound_original_ts,
    recover as recover_inbound,
    write_cut_off_surface,
)
from .internal import activity as activity_module
from .internal import bg_inbox as bg_inbox_module
from .internal import bg_command as bg_command_module
from alice_forge import job_tasks as job_tasks_module
from alice_subject.settings import switched_on
from .internal import job_journal as job_journal_module
from .internal import open_jobs as open_jobs_module
from .internal import worker_state as worker_state_module
from .internal import chat_inject as chat_inject_module
from .internal import steerable_dispatch as dispatch_row_module
from kernels.pi.plan_errors import classify as classify_plan_error
from kernels.pi.steer import PiSteerInbox
from .transports.a2a import A2AEvent
from .transports.cli import CLIEvent
from .transports.discord import DiscordEvent
from .transports.gmail import GmailEvent
from .transports.signal import SignalEvent
from .transports.modern_mud import (
    DEFAULT_KEY_PATH as DEFAULT_MODERN_MUD_KEY_PATH,
    ModernMudTransport,
    load_key as load_modern_mud_key,
)
from .transports.viewer_chat import ViewerChatEvent
from . import context_rewind
from . import note_owner as note_owner_module
from . import private_notes as private_notes_module
from . import other_people as other_people_module
from . import soul as soul_module
from .transports.ws import resolve_token as resolve_ws_token

# Re-export for back-compat with callers that import the event dataclass
# from the daemon module (mirrors A2AEvent / CLIEvent / ViewerChatEvent).
from .transports.ws import WSEvent  # noqa: E402,F401
from .retrieval import CueQuery
from .retrieval import readers as readers_module
from .turn_runner import BUILTIN_TOOLS, TurnRunner


log = logging.getLogger("alice_speaking")

#: Stop-log twin of ``steerable_dispatch.DISPATCH_LOG`` (start rows);
#: module-level so tests can redirect it.
SUBAGENT_STOP_LOG = "/state/worker/alice-subagent-stop.jsonl"


# Public names re-exported from this module for back-compat. The
# event types live in their owning modules (transports/* and
# internal/*) — see the import block above. Listed here so the
# re-exports are intentional, not accidental.
__all__ = [
    "A2AEvent",
    "CLIEvent",
    "DiscordEvent",
    "EmergencyEvent",
    "GmailEvent",
    "IdleEvent",
    "SignalEvent",
    "SpeakingDaemon",
    "SurfaceEvent",
    "ViewerChatEvent",
]


def _a2a_outbound_tokens(
    by_principal: dict[str, str], address_book: "AddressBook"
) -> dict[str, str]:
    """Join per-peer outbound tokens (keyed by principal id, from
    ``a2a-peers.yaml``) with the address book's a2a URL for that
    principal, giving the ``url → token`` map the A2A client needs."""
    out: dict[str, str] = {}
    for principal_id, token in by_principal.items():
        record = address_book.lookup_by_id(principal_id)
        channel = record.channel_for("a2a") if record else None
        if channel is None or not channel.address:
            log.warning(
                "a2a: outbound token for %r but no a2a address in principals.yaml",
                principal_id,
            )
            continue
        out[channel.address] = token
    return out


def _more_context(blocks: list[str]) -> dict[str, Any]:
    """PostToolUse hook output that puts ``blocks`` before the model's next step."""
    if not blocks:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "\n\n".join(blocks),
        }
    }


def _conversation_only(daemon: Any) -> bool:
    """True during a group turn driven by someone who isn't the owner."""
    acl = getattr(daemon, "_current_group_acl", None)
    return acl is not None and not acl.actionable


def _knows_private(daemon: Any) -> bool:
    """True during a turn for somebody who is alone with her, on the phone (:mod:`.call_private`) or
    in a text conversation (:mod:`.text_talk`), and during one that is told what was said there, when
    somebody has come in since or the call is over."""
    calls = getattr(daemon, "_calls", None)
    return calls is not None and calls.wordless_turn is True


def _as_one_of_two(daemon: Any, tool_name: str, tool_input: Any) -> str:
    """Why this call may not go ahead while there are two of her, or ""."""
    forks = getattr(daemon, "forks", None)
    if forks is None or not forks.active:
        return ""
    if what := one_at_a_time_module.what_is_it(tool_name, tool_input):
        if busy := forks.lock.take(daemon._who, what):
            daemon.events.emit("session_fork_lock_refused", who=daemon._who, holder=forks.lock.holder, what=what)
            return busy
    if tool_name != "Bash" or not isinstance(tool_input, dict):
        return ""
    post = said_module.in_command(str(tool_input.get("command") or ""))
    if post is None:
        return ""
    thread, text = post
    to = forks.in_console(thread)
    try:
        _about_to_say(daemon, to, text)
    except OutboundRefused as exc:
        return exc.for_alice
    if daemon._fork is None:
        forks.main_told(to, "(something private)" if _knows_private(daemon) else text)
    return ""


def _from_a_fork(daemon: Any, what: str, to: str = "", text: str = "") -> Optional[OutboundRefused]:
    """Only the main session talks to people (:mod:`.only_informs`). In a fork: why ``what`` can't
    go out. What it wanted to say is kept for its record. Else ``None``."""
    fork = getattr(daemon, "_fork", None)
    if fork is None or fork.talks:
        return None
    daemon.events.emit("session_fork_not_sent", handle=fork.handle, what=what)
    if text.strip():
        daemon.forks.wants_to_tell(fork, to, text)
    return only_informs_module.OnlyInforms(what)


def _refuse_exit(daemon: Any, tool: str, given: Any) -> str:
    """In a fork: why this tool call may not go ahead, because it ends at a person. Else ``""``."""
    fork = getattr(daemon, "_fork", None)
    if fork is None or fork.talks or not (what := only_informs_module.exit_of(tool, given)):
        return ""
    to = text = ""
    if tool == "Bash" and isinstance(given, dict):
        thread, text = said_module.in_command(str(given.get("command") or "")) or (None, "")
        to = daemon.forks.in_console(thread) if text else ""
        text = text if text != said_module.UNREADABLE else ""
        text = text or f"({what}, by the command: {' '.join(str(given.get('command')).split())[:600]})"
    elif isinstance(given, dict):
        to, text = str(given.get("person") or ""), str(given.get("opening") or given.get("text") or "")
    refused = _from_a_fork(daemon, what, to, text)
    return refused.for_alice if refused is not None else ""


def _about_to_say(daemon: Any, to: str, text: str) -> Optional[said_module.Line]:
    """Every message of hers passes here first. Raises if the other one of her has told
    ``to`` something she has to know before; else notes hers and returns it."""
    forks = getattr(daemon, "forks", None)
    if forks is None:
        return None
    if forks.active and (lines := forks.said.hold(daemon._who, to, text)):
        audience = daemon._turn_audience
        # Alone with them now, not only told what was private: somebody may have come in since.
        alone = daemon._calls.private_turn is True
        in_company = daemon._current_group_acl is None and (
            audience.kind == "public" if audience is not None else bool(daemon._turn_voice) and not alone
        )
        daemon.events.emit("session_fork_held_back", who=daemon._who, lines=len(lines))
        if daemon._fork is not None:
            daemon._fork.unsent[to] = text
        raise OutboundRefused("the other one has said something", said_module.refusal(lines, quote=not in_company))
    if daemon._fork is not None:
        daemon._fork.unsent.pop(to, None)
    return forks.said.add(daemon._who, to, "(something private)" if _knows_private(daemon) else text)


def _soul_page_for_joined(daemon: Any, *events: Any) -> str:
    """``events`` bring other people into a turn that began alone with one
    person: the public soul page, to go before their message. Else ""."""
    began = getattr(daemon, "_turn_began_with", None)
    if not soul_module.brings_others(daemon, began, events):
        return ""
    daemon._turn_audience = soul_module.PUBLIC
    block = daemon.turn_runner.soul.others_joined()
    return f"{block}\n\n" if block else ""


def _with_unseen_group_context(daemon: Any, prompt: str) -> str:
    """Prepend Signal group chatter Alice hasn't seen (non-addressed
    member messages) so she knows what was said — on ANY channel's
    next live turn. One agent everywhere; nothing is forgotten."""
    transport = getattr(daemon, "signal_transport", None)
    take = getattr(transport, "take_unseen_group_context", None)
    if take is None:
        return prompt
    acl = getattr(daemon, "_current_group_acl", None)
    if acl is not None and acl.job_report:
        return prompt
    wall = getattr(daemon, "wall", None)
    if wall is not None and wall.on:
        with contextlib.suppress(Exception):
            take()          # it belongs to the group's own session
        return prompt
    personae = getattr(daemon, "_personae", None)
    try:
        preamble = take(
            exclude_group=acl.group_id if acl is not None else None,
            # One group's talk stays out of another group's guest turns.
            hold_others=_conversation_only(daemon),
            owner_name=getattr(getattr(personae, "user", None), "name", "") or "",
        )
    except Exception:  # noqa: BLE001 — context is best-effort
        log.exception("unseen group context failed")
        return prompt
    return preamble + prompt if preamble else prompt


class SpeakingDaemon:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        # Phase 3: AddressBook is the unified ACL + display-name + recipient
        # resolution surface. Loaded from principals.yaml when present;
        # synthesized from ALLOWED_SENDERS + the daemon's own uid as a
        # migration shim when it isn't.
        # Resolve personae once up front — both the address book's
        # CLI fallback (Phase L) and the tool descriptions (Phase I)
        # need it. The factory loader handles missing/malformed
        # personae files; reused here.
        self._personae = factory_module.build_personae(cfg)
        self.address_book: AddressBook = principals_module.load(
            yaml_path=cfg.principals_path,
            fallback_signal_senders=cfg.allowed_senders_fallback,
            fallback_cli_uid=os.getuid(),
            personae=self._personae,
        )
        self.address_book.people = people_module.at(cfg.mind_dir)
        self.address_book.people.on_difference = self._people_differ
        self._people_version = self.address_book.people.version
        # Signal is opt-in. Without SIGNAL_ACCOUNT in alice.env we skip the
        # transport entirely and let CLI / Discord (if configured) carry
        # conversation. The daemon still runs.
        self.signal: Optional[SignalClient] = (
            SignalClient(
                api=cfg.signal_api,
                account=cfg.signal_account,
                log_path=cfg.signal_log_path,
                offset_path=cfg.offset_path,
                note_to_self=cfg.signal_note_to_self,
            )
            if cfg.signal_account
            else None
        )
        if self.signal:
            self.signal.net_folder = cfg.mind_dir / "inner" / "status-server"
        # Inbound requests that haven't finished a turn yet (queued or
        # running). Leftovers at startup = cut off by a restart; see
        # :meth:`_recover_inbound_journal`.
        self._inbound_journal = InboundJournal(cfg.state_dir / "inbound-journal")
        self.signal_transport: Optional[SignalTransport] = None
        if self.signal:
            self.signal_transport = SignalTransport(
                signal_client=self.signal,
                inbound_journal=self._inbound_journal,
                group_store_dir=cfg.state_dir / "signal-groups",
                reaction_log_path=cfg.state_dir / "signal-reactions.json",
            )
            self.signal_transport._outbound_only = cfg.signal_outbound_only
        self.dedup = DedupStore(cfg.seen_path)
        self.turns = TurnLog(cfg.turn_log_path)
        self.events = EventLogger(cfg.event_log_path)
        self.face = FacePresence(
            quiet_hours_fn=lambda: is_quiet_hours(self.cfg.speaking),
        )
        self.quiet_queue = QuietQueue(
            cfg.mind_dir / "inner" / "state" / "quiet-queue.jsonl"
        )

        # State directory — used for session.json and context-summary.md.
        self._state_dir = cfg.mind_dir / "inner" / "state"
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._session_path = self._state_dir / "session.json"
        self._summary_path = self._state_dir / "context-summary.md"

        # Session identity (Layer 1): pre-populate from disk if
        # present, drop it if the underlying SDK JSONL is gone.
        # Stored on :class:`TurnRunner` (Phase 6c of plan 01); the
        # ``session_id`` property below delegates so handlers and
        # the compaction trigger can keep their existing
        # ``ctx.session_id`` access unchanged.
        # Plan-pi Phase C swapped the kernel cwd from cfg.work_dir to
        # the per-hemisphere rendered skills dir. The Claude Code SDK
        # stores session JSONL files per-cwd, so a session_id created
        # under the old cwd is invalid in the new one. Resolve the
        # ACTUAL kernel cwd here so the preflight checks the right
        # location.
        self._skills_cwd = cfg.state_dir / "alice-skills" / "speaking"
        # Harness decides where a resumable transcript lives (pi's
        # --session-dir vs Claude's per-cwd store); see
        # :meth:`_persisted_session_exists`.
        self._model_config = factory_module.build_model_config(cfg)
        initial_session_id: Optional[str] = None
        persisted = session_state.read(self._session_path)
        if persisted is not None:
            if self._persisted_session_exists(persisted.session_id):
                initial_session_id = persisted.session_id
                log.info(
                    "loaded persisted session %s (saved_at=%s)",
                    persisted.session_id,
                    persisted.saved_at,
                )
            else:
                log.warning(
                    "persisted session %s has no transcript on disk "
                    "(harness=%s); starting cold",
                    persisted.session_id,
                    self._model_config.speaking.harness,
                )
                session_state.clear(self._session_path)

        # MCP tools — build AFTER we know signal/session state because the
        # send_message sender closure needs self.signal plus the did-send
        # tracker below.
        # ``self._personae`` already resolved earlier — pass it into
        # the tool builder so descriptions reflect the agent's name.
        # Signal voice calls: who may call goes to the console now and on every
        # change of settings. The tools are only there when calls are on.
        self._calls = calls_module.Calls(
            folder=cfg.state_dir.parent / "calls",
            speaking=cfg.speaking,
            book=self.address_book,
            owner_id=signal_group_module.owner_principal_id(
                self.address_book, self._personae.user.name
            ),
            on_no_answer=lambda name: calls_module.drop_no_answer_surface(
                cfg.mind_dir / "inner" / "surface", name
            ),
            on_message=lambda: self._surface_watcher.wake(),
            on_no_line=self._write_instead_of_calling,
            chat_dir=lambda: self.turn_runner.chat_status_dir,
            turn_log=cfg.turn_log_path,
            surface_dir=cfg.mind_dir / "inner" / "surface",
        )
        self._calls.write_policy()
        # Text conversations with programs on this machine, in the same way.
        self._text_talks = text_talk_module.TextTalks(
            folder=cfg.state_dir.parent / "text",
            speaking=cfg.speaking,
            book=self.address_book,
            calls=self._calls,
            turn_log=cfg.turn_log_path,
            outbound=signal_outbound_module.DEFAULT_LOG_PATH,
        )
        self._text_talks.write_policy()
        # Decided once: the tools stay the same for as long as this process lives.
        self._calls_on = calls_module.enabled(cfg.speaking)
        self._audio_on = bool(calls_module.audio_for(cfg.speaking)[0])
        #: Whose turn it is, when they may not see the owner's things.
        self._turn_other: Optional[other_people_module.OtherPerson] = None
        self._others_locked = other_people_module.locked(cfg.speaking)
        #: The group a home admin wrote in, when the running turn came over the wall; and whether it has looked into something private.
        self._turn_group: Optional[tuple[str, str, str, str]] = None
        self._turn_looked = self._turn_looked_before = False
        #: Whose the running turn's notes are.
        self.noted = note_owner_module.NoteOwners()
        #: The agents that look after one subject each. Decided once, like the calls.
        self._subject_desk = (subject_agents_module.SubjectDesk(cfg.mind_dir, cfg.state_dir)
                              if switched_on(cfg.speaking) else None)
        #: Public Alice, and what keeps her apart. Off, it only says so.
        self.wall = wall_module.Wall(self)
        #: The closed room for the turns of a home admin who isn't the owner. Off, it only says so.
        self.home_box = home_box_module.HomeBox(self)
        #: Whose the running turn is, and the room it is in; and whose the last one was.
        self._turn_whose = self._last_whose = home_box_module.FREE
        self._turn_room: Any = None
        if self.signal is not None and self.signal_transport is not None:
            self.signal.wall = self.wall.refuses
            self.signal.door_key = take_door_key()
            self.signal_transport._inbox.divert = self.wall.takes
        self.mcp_servers, self.custom_tool_names, self.mcp_tool_defs = self._build_tools()

        # Compaction policy + state. Phase 6b of plan 01 replaced
        # the bare ``self._compaction_pending`` flag with a
        # CompactionTrigger that owns ``should_run(event)`` and the
        # actual run orchestration. Both consumers go through it.
        self.compaction = compaction_module.CompactionTrigger()
        # Per-turn did-send tracker. Set back to False at the start of each
        # call to _run_turn(); flipped to True by _send_message when Alice
        # explicitly sends. Used to flag missed_reply events.
        self._turn_did_send: bool = False
        # True while the current turn may see private vault notes (its
        # builder passed a ``cue_query``). Background jobs inherit it.
        self._turn_may_look_up: bool = False
        # The same for ``search_notes``, which also needs a known voice.
        self._turn_may_search: bool = False
        # Who reads or hears the current turn's reply (soul pages), as the
        # turn began and as it is now. Background jobs inherit the latter.
        self._turn_began_with: Optional[soul_module.Audience] = None
        self._turn_audience: Optional[soul_module.Audience] = None
        # Per-turn outbound text capture. Set to None at start of each turn;
        # _send_message records the most recent outbound text here so the
        # turn_log entry can attach it (Layer 2 bootstrap relies on this).
        self._turn_last_outbound: Optional[str] = None
        # Signal turns: the message a reaction goes on, as (chat, author,
        # timestamp), and the timestamp of the one Alice reacted to herself.
        self._react_target: Optional[tuple[ChannelRef, str, int]] = None
        self._turn_reacted_ts: Optional[int] = None
        # Signal turns: the person asked something and hasn't got a reaction
        # since. Ending the turn without a reply is then a missed reply.
        self._turn_unanswered_ask: bool = False
        # The phone of whoever wrote is ringing (``call_person``).
        self._turn_rang_them: bool = False
        # Current turn kind — set by _handle_signal/_handle_surface/
        # _handle_emergency/_handle_cli at entry, reset in finally.
        # _send_message uses this to decide whether to honor quiet hours:
        # signal + cli + emergency turns bypass (the user is waiting on
        # an answer); surface turns honor (Alice-initiated thoughts wait
        # for morning).
        self._current_turn_kind: Optional[str] = None
        # Status-chat sub-kind flag (slice-presence-aware-notifs).
        # ``_current_turn_kind == "surface"`` covers both status-chat
        # replies and every other surface turn; this flag narrows to
        # just the chat-tab surfaces so ``_send_message`` can suppress
        # the Signal ping when Jason has the status-site tab focused.
        # Set in ``handle_surface`` when ``_is_chat_surface(body)`` is
        # True, reset in ``finally``.
        self._current_turn_is_status_chat: bool = False
        # Reply channel for the current turn — set by handlers at entry,
        # cleared in finally. _send_message uses this when Alice picks
        # recipient='self' to dispatch back over the originating
        # transport. None outside of a turn or for surface/emergency
        # turns where there's no inbound channel.
        self._current_reply_channel: Optional[ChannelRef] = None
        # What the person of this turn wrote, for the privacy check: the turn
        # log only has it once the turn is over.
        self._turn_inbound: list[str] = []
        # Tool gate for an in-flight Signal GROUP turn (None otherwise).
        # Set/cleared by ``_dispatch.handle_signal``; enforced in
        # ``_pretooluse_hook`` (every tool) and ``_send_message``.
        self._current_group_acl: Optional[
            signal_group_module.GroupTurnACL
        ] = None
        # Display name for the principal whose turn we're inside. Used
        # by ``_emit_send_event`` so e.g. cli_send's sender_name reads
        # the principal's display name rather than the opaque conn_id
        # from the ChannelRef. None outside of an inbound conversational turn.
        self._current_principal_display_name: Optional[str] = None
        # Durable A2A inbox of the scoped peer whose request this turn is
        # triaging (set by ``_dispatch.handle_a2a``). STATUS replies sent
        # with recipient='self' are also delivered there, since scoped
        # peers read their inbox, not the request task's stream.
        self._current_a2a_peer_inbox: Optional[ChannelRef] = None
        self._peer_inbox_tasks: set[asyncio.Task] = set()
        # The bootstrap preamble lives on :class:`TurnRunner` —
        # constructed below, after the CLI transport gates so the
        # CLITraceHandler can wire to it.
        # One-shot consumer startup guard.
        self._consumer_started: bool = False
        # Background-task subagent registry. Each entry is an
        # asyncio.Task running an isolated kernel.run() for the
        # dispatched sub-agent. Populated by :meth:`_dispatch_subagent`
        # (called via the dispatch_background_task MCP tool); entries
        # remove themselves on completion. Drain cancels everything
        # still in-flight at shutdown.
        self._subagent_tasks: dict[str, asyncio.Task] = {}
        # Per-worker steering inbox (``mcp__alice__steer_worker``).
        # Keyed by bg handle; drained into the running sub-kernel at
        # each tool boundary. ``_subagent_meta`` holds the in-memory
        # facts ``list_workers`` reports; ``_bg_pi_steers`` maps a
        # handle to its pi steer inbox when the sub-kernel is PiKernel.
        self._bg_inbox = bg_inbox_module.BgInboxStore(
            cfg.state_dir / "bg-inbox"
        )
        try:
            self._bg_inbox.mark_foreign_running_lost()
        except Exception:  # noqa: BLE001 — housekeeping only
            log.exception("bg-inbox startup sweep failed")
        self._subagent_meta: dict[str, dict[str, Any]] = {}
        self._bg_pi_steers: dict[str, PiSteerInbox] = {}
        # ``inner/state/workers.json`` — running + recently finished bg
        # workers (metadata only) for the status site / console Activity
        # tab. Every method swallows its own errors.
        self._worker_state = worker_state_module.WorkerStateFile(
            cfg.mind_dir / "inner" / "state" / "workers.json"
        )
        self._worker_state.mark_running_cut_off()
        self._open_jobs = open_jobs_module.OpenJobs(cfg.state_dir / "open-jobs")
        self._close_job_tasks()
        # ``inner/state/activity.json``: the "what is Alice doing" line.
        # ``_activity_origin`` is set by handlers that know more about a
        # turn than its kind (surfaces, finished jobs); see ``_run_turn``.
        self._activity = activity_module.ActivityTracker(
            cfg.mind_dir / "inner" / "state" / activity_module.FILE_NAME,
            owner=self._personae.user.name,
            names=activity_module.people_names(cfg.mind_dir, self.address_book),
        )
        self._activity.start()
        self._activity_origin: Optional[activity_module.Origin] = None
        # Internal source for the synthetic completion event the
        # subagent waiter pushes onto self._queue. Constructed once
        # so the registry can route by event_type; no producer.
        self._background_task_source = BackgroundTaskCompletionSource()
        # Mid-turn context injection inbox. Keyed by canonical channel
        # key (``<transport>:<address>``). When a new inbound message
        # arrives while Alice is mid-turn FOR THAT SAME CHANNEL,
        # producers divert the message here instead of queueing it as
        # the next turn. The PostToolUse hook drains the per-channel
        # list at every tool boundary and injects the messages into
        # Alice's context as ``additionalContext`` so the next LLM
        # round sees them.
        #
        # Each entry is a tuple ``(text_for_context, original_event)``:
        # the text is what the hook surfaces; the event is what gets
        # pushed back onto the per-transport queue at turn-end if the
        # drain didn't run (e.g., a tool-less turn).
        #
        # Entries are ``(text, original_event, entry_id)``. ``entry_id``
        # keys the durable record in ``_mid_turn_store`` and the pi
        # steering receipt.
        self._mid_turn_inbox: dict[str, list[tuple[str, Any, str]]] = {}
        # Durable mirror of the inbox — survives a mid-turn restart;
        # leftovers become surfaces at startup (see mid_turn_store).
        self._mid_turn_store: Optional[MidTurnStore] = MidTurnStore(
            cfg.state_dir / "mid-turn-inbox"
        )
        # Pi turns: the open per-turn steering inbox, or None. Set by
        # ``_open_pi_steer`` (TurnRunner's pi_steer_factory).
        self._pi_steer: Optional[PiSteerInbox] = None
        # Queued CLI messages the sender took back (console "Edit" on a
        # queued bubble) while they sat on the dispatcher queue; the
        # consumer drops them instead of running a turn. Plus the event
        # the consumer has popped but not yet started (waiting on the
        # turn lock) — still undelivered, still retractable.
        self._retracted_events: list[Any] = []
        self._consumer_waiting: Any = None
        # Drain-stopper flag — flipped True by ``_send_message`` when
        # Alice replies on the inbound channel. Once she's emitted the
        # user-visible reply, further mid-turn injections would land
        # context the model can't act on ("here's a follow-up" after
        # the conversation already rolled). So once replied, producers
        # stop diverting and the hook stops injecting for this turn.
        # Reset to False on turn entry.
        self._current_turn_replied: bool = False
        # Whether the turn is spoken, and so perhaps heard by others (a voice
        # mode), and what a fork had done of its work (``Forks.hand_over``).
        self._turn_voice: Optional[str] = None
        self._turn_preface: str = ""
        self._emergency_bypass: bool = False
        # Live (non-silent) ``_run_turn`` calls in flight: the Send-now
        # chat injection window (see :meth:`inject_chat_message`).
        self._live_turns: int = 0

        # Session-close idle tracking (issue #373, design:
        # cortex-memory/research/2026-04-29-session-close-flush-design.md).
        # _last_inbound maps each conversational (transport, address)
        # to the timestamp of its most recent inbound; _idle_flushed
        # records which channels already fired an IdleEvent in the
        # current quiet window. Both touched by the per-transport
        # handlers in _dispatch.py and read by IdleFlushSource's
        # producer.
        self._last_inbound: dict[tuple[str, str], Any] = {}
        self._idle_flushed: set[tuple[str, str]] = set()

        # CLI transport — optional, falls back to no-op if disabled.
        # Constructed here so it shares the daemon's lifecycle and can
        # see _current_reply_channel via _send_message. ACL + display
        # name come from the address book.
        self.cli_transport: Optional[CLITransport] = (
            CLITransport(
                socket_path=cfg.cli_socket_path,
                is_allowed=lambda uid: self.address_book.is_allowed("cli", uid),
                principal_name_for=lambda uid: self.address_book.display_name_for(
                    "cli", uid
                ),
                acts_on_behalf_of_for=lambda uid: self.address_book.acts_on_behalf_of_for(
                    "cli", uid
                ),
            )
            if cfg.cli_enabled
            else None
        )

        # Discord transport — optional. Constructed only when a bot token
        # is configured; absent token = transport stays None and existing
        # deploys keep working unchanged. The import itself is lazy: the
        # transport module top-imports ``discord``, which would otherwise
        # crash the daemon at startup when the optional dep is missing.
        self.discord_transport: Optional["DiscordTransport"] = None
        if cfg.discord_bot_token:
            from .transports.discord import DiscordTransport

            self.discord_transport = DiscordTransport(token=cfg.discord_bot_token)

        self.gmail_transport: Optional["GmailTransport"] = None
        if cfg.gmail_address and cfg.gmail_app_password:
            from .transports.gmail import GmailTransport

            self.gmail_transport = GmailTransport(
                address=cfg.gmail_address,
                app_password=cfg.gmail_app_password,
                imap_host=cfg.gmail_imap_host,
                imap_port=cfg.gmail_imap_port,
                smtp_host=cfg.gmail_smtp_host,
                smtp_port=cfg.gmail_smtp_port,
                mailbox=cfg.gmail_mailbox,
                poll_seconds=cfg.gmail_poll_seconds,
            )

        # A2A transport — optional. Constructed only when explicitly
        # enabled in alice.env. Import is lazy so worker images that
        # don't ship a2a-sdk (e.g. minimal builds) start fine.
        self.a2a_transport: Optional["A2ATransport"] = None
        if cfg.a2a_enabled:
            from .transports.a2a import A2ATransport
            from .infra.a2a_content_filter import build_classifier

            self.a2a_transport = A2ATransport(
                port=cfg.a2a_port,
                host=cfg.a2a_host,
                principal_name=cfg.a2a_principal,
                external_url=cfg.a2a_external_url or None,
                # Symmetric peering (opt-in via ``a2a-peers.yaml`` +
                # env-sourced tokens). Empty maps leave the transport
                # in Phase-1 inbound-only behaviour for existing
                # deploys.
                peer_tokens=cfg.a2a_peers.token_map(),
                peer_display_names=cfg.a2a_peers.display_name_map(),
                identity_token=cfg.a2a_peers.identity_token,
                peer_scopes=cfg.a2a_peers.scope_map(),
                peer_rate_limits=cfg.a2a_peers.rate_limit_map(),
                require_peer_token=cfg.a2a_peers.require_peer_token,
                # Inbound content filter (NSFW / illegal → rejected before
                # Speaking). Local model only; None → fail closed.
                peer_content_filters=cfg.a2a_peers.content_filter_map(),
                content_classifier=build_classifier(
                    cfg.a2a_content_filter_model,
                    cfg.a2a_content_filter_endpoint,
                    api_key=os.environ.get("LITELLM_MASTER_KEY", ""),
                ),
                events=self.events,
                forward_ledger_path=cfg.state_dir / "a2a-forwards-accepted",
                outbound_tokens=_a2a_outbound_tokens(
                    cfg.a2a_peers.outbound_token_map(), self.address_book
                ),
            )

        # Viewer-chat transport — local HTTP loopback ingress that the
        # viewer's chat panel POSTs to and subscribes to via SSE.
        # Construction here mirrors the other transports; the daemon
        # owns the lifecycle and the registry picks it up below.
        self.viewer_chat_transport: Optional[ViewerChatTransport] = None
        if cfg.viewer_chat_enabled:
            self.viewer_chat_transport = ViewerChatTransport(
                host=cfg.viewer_chat_host,
                port=cfg.viewer_chat_port,
                principal_name=cfg.viewer_chat_principal,
                principal_display_name=cfg.viewer_chat_principal_display_name,
            )

        # Modern-mud transport — opt-in: built only when the shared key
        # file exists, a callback URL is configured, and someone is meant
        # to use it. WHO may use it (and as whom) comes only from the
        # address book: a ``modern-mud`` channel per principal, address =
        # game account id. ALICE_MODERN_MUD_ADMIN_IDS no longer grants
        # access; it still switches the listener on, so a deploy that has
        # it but no mapped account answers 403 instead of going dark.
        self.modern_mud_transport: Optional[ModernMudTransport] = None
        _mm_key = load_modern_mud_key(
            os.environ.get("ALICE_MODERN_MUD_KEY_FILE", DEFAULT_MODERN_MUD_KEY_PATH)
        )
        _mm_callback = os.environ.get("ALICE_MODERN_MUD_CALLBACK_URL", "").strip()
        _mm_admins = {
            a.strip()
            for a in os.environ.get("ALICE_MODERN_MUD_ADMIN_IDS", "").split(",")
            if a.strip()
        }
        _mm_accounts = {
            ch.address
            for record in self.address_book.all_principals()
            for ch in record.channels
            if ch.transport == ModernMudTransport.name
        }
        if _mm_key and _mm_callback and (_mm_admins or _mm_accounts):
            if _mm_admins - _mm_accounts:
                log.warning(
                    "modern-mud: accounts in ALICE_MODERN_MUD_ADMIN_IDS without "
                    "a modern-mud channel in principals.yaml will be refused: %s",
                    ", ".join(sorted(_mm_admins - _mm_accounts)),
                )
            self.modern_mud_transport = ModernMudTransport(
                key=_mm_key,
                principal_for=lambda account: self.address_book.allowed_by_native(
                    ModernMudTransport.name, account
                ),
                callback_url=_mm_callback,
                port=int(os.environ.get("ALICE_MODERN_MUD_PORT", "8182")),
            )

        # WS gateway transport — token-authenticated WebSocket front
        # for the CLI session protocol, so off-host clients (the iOS
        # app, browser tools) can hold a session without going through
        # docker exec. Opt-in: built only when the operator exported
        # the bearer-token env var. Resolves the token at construction
        # time so a stale env on reload doesn't accidentally start the
        # gateway with the wrong (or no) secret.
        self.ws_transport: Optional[WSTransport] = None
        if cfg.ws_gateway_enabled:
            ws_token = resolve_ws_token(cfg.ws_gateway_token_env)
            if ws_token:
                self.ws_transport = WSTransport(
                    host=cfg.ws_gateway_host,
                    port=cfg.ws_gateway_port,
                    token=ws_token,
                    path=cfg.ws_gateway_path,
                )
            else:
                log.warning(
                    "ws gateway enabled but %s is empty; skipping construction",
                    cfg.ws_gateway_token_env,
                )

        # Heterogeneous event queue: each producer pushes its own
        # event type, the registry routes by ``type(event)`` (Phase 3
        # of plan 01). No Union annotation — the closed set lives in
        # the registry, not here.
        self._queue: JournaledQueue = JournaledQueue(
            self._inbound_journal, maxsize=64
        )
        # Phase 3 / 5 of plan 01: dispatcher routes by event type
        # via a registry instead of an isinstance ladder. Signal is
        # intentionally omitted — its events flow through the
        # transport's own inbox (Phase 2a), never the main queue.
        # Watchers are constructed up here because the daemon also
        # reaches them directly for archive bookkeeping; the factory
        # registers them by reference.
        self._surface_watcher = SurfaceWatcher(cfg.mind_dir)
        self._emergency_watcher = EmergencyWatcher(cfg.mind_dir)
        # Session-close idle-flush watcher (issue #373). Owns its poll
        # loop; reads ``_last_inbound`` / ``_idle_flushed`` off the
        # daemon via ctx.
        self._idle_flush_source = IdleFlushSource()
        # CozyHem SSE subscriber — optional. Empty URL disables the
        # subscriber entirely (operator opted out, or there's no
        # CozyHem deployed on this network). Non-empty URL means
        # construct the subscriber; the producer reconnects on its
        # own if CozyHem itself is unreachable.
        self._cozyhem_subscriber: Optional[CozyHemEventSubscriber] = (
            CozyHemEventSubscriber(events_url=cfg.cozyhem_events_url)
            if cfg.cozyhem_events_url
            else None
        )
        # Plan 06 Phase 3: load model.yml so the daemon knows which
        # backend speaking will run on. Missing → subscription default
        # (today's behaviour). The auth env-mutation happens in
        # :meth:`run` once the daemon is actually about to dispatch
        # turns; here we only resolve the spec. (``self._model_config``
        # is resolved earlier, before the session.json preflight.)
        # Plan 04 Phase 7: install the mind-aware prompt loader as
        # the package-level singleton so every ``prompts.load(...)``
        # call site (compaction, transport build_prompt, surface /
        # emergency handlers) sees this mind's override path.
        # ``self._personae`` was resolved earlier (before tools_module.build).
        import prompts as _prompts

        _prompts.set_default_loader(
            factory_module.build_prompt_loader(cfg, self._personae)
        )
        # Plan 05 Phase 3: render the persona system-prompt fragment
        # once at startup; TurnRunner threads it into every kernel
        # call via KernelSpec.append_system_prompt.
        self._system_prompt = factory_module.build_system_prompt(self._personae)
        # Plan 07 P3 / plan-pi Phase C: render speaking-scope skills
        # to a per-hemisphere ephemeral dir (computed earlier as
        # self._skills_cwd so the session preflight uses the right
        # cwd). Kernel cwd swaps to this dir so the SDK auto-loader /
        # pi auto-discovery sees only in-scope, Jinja-rendered,
        # strict-YAML SKILL.md files.
        from skills.registry import SkillRegistry
        from skills.render import render_to_disk

        skill_registry = SkillRegistry.from_mind(cfg.mind_dir)
        render_to_disk(
            skill_registry,
            hemisphere="speaking",
            target_dir=self._skills_cwd,
            personae=self._personae,
            mind_dir=cfg.mind_dir,
        )
        self._registry = factory_module.build_registry(
            cfg,
            transports=(
                self.cli_transport,
                self.discord_transport,
                self.gmail_transport,
                self.a2a_transport,
                self.viewer_chat_transport,
                self.ws_transport,
                self.modern_mud_transport,
            ),
            surface_watcher=self._surface_watcher,
            emergency_watcher=self._emergency_watcher,
            background_task_source=self._background_task_source,
            cozyhem_subscriber=self._cozyhem_subscriber,
            idle_flush_source=self._idle_flush_source,
        )
        self._registry.register_internal(self._calls.minutes)
        self._registry.register_internal(self._text_talks)
        # Copies of the session for finished jobs and thoughts (off by default).
        self._fork: Optional[session_fork_module.Fork] = None
        self.forks = session_fork_module.Forks(self, cfg.state_dir / "session-forks")
        self._registry.register_internal(self.forks)
        self.talks = talk_session_module.Talks(self)
        # Reads what others will read before it goes out (outbound_privacy).
        self.privacy = PrivacyGuard(
            self,
            path=cfg.state_dir / "privacy-notices.json",
            send_notice=self._send_privacy_notice,
            surface_dir=cfg.mind_dir / "inner" / "surface",
        )
        # Phase 6a of plan 01: outbound dispatch + quiet-queue
        # routing + canonical send-event emission live in
        # :class:`OutboxRouter`. Daemon's ``_send_message`` becomes
        # a thin facade that resolves recipient → channel and
        # delegates here.
        self.outbox = OutboxRouter(
            transport_for=lambda name: {
                "signal": self.signal_transport,
                "cli": self.cli_transport,
                "discord": self.discord_transport,
                "gmail": self.gmail_transport,
                "a2a": self.a2a_transport,
                "viewer-chat": self.viewer_chat_transport,
                "ws": self.ws_transport,
                "modern-mud": self.modern_mud_transport,
            }.get(name),
            address_book=self.address_book,
            events=self.events,
            quiet_queue=self.quiet_queue,
            speaking_cfg=cfg.speaking,
            check=self.privacy.check,
            wall=self.wall.check,
        )
        self._registry.register_internal(self.wall)
        self._registry.register_internal(home_box_module.TheirTurns(self.home_box))
        self._queue.divert = self.wall.takes
        # Phase 2a of plan 01 introduced a second consumer (Signal's
        # per-transport batch loop runs alongside the main consumer).
        # Both must serialise on shared kernel state — _run_turn,
        # session_id, _current_turn_kind, etc. — so each turn-runner
        # acquires this lock around the pre-turn services + handler
        # body. Phase 6 replaces the lock with a TurnDispatcher that
        # owns the same invariant explicitly.
        self._turn_lock: asyncio.Lock = asyncio.Lock()
        # Two-stage shutdown:
        #   _drain (first SIGTERM) — stop accepting new events, finish
        #       in-flight turn, drain queued events, then exit cleanly
        #       so the blue/green deploy can hand the lease over without
        #       killing a turn mid-Claude-call.
        #   _stop (second SIGTERM) — force-stop, cancels everything
        #       immediately. Escape hatch for a hung drain.
        self._drain = asyncio.Event()
        self._stop = asyncio.Event()
        # Phase 6c of plan 01: quiet-hours queue watcher + drain
        # entry point live on QuietQueueRunner. Daemon's run loop
        # schedules ``runner.watch()`` and the startup path calls
        # ``runner.drain()``.
        self.quiet_queue_runner = QuietQueueRunner(
            speaking_cfg=cfg.speaking,
            quiet_queue=self.quiet_queue,
            events=self.events,
            dispatch_outbound=self._dispatch_outbound,
            stop_event=self._stop,
        )
        # Phase 6c of plan 01: kernel-call orchestration + session
        # identity + bootstrap preamble live on :class:`TurnRunner`.
        # Daemon proxies ``session_id`` and ``_run_turn`` /
        # ``_prime_bootstrap_preamble`` through to it so existing
        # callers (the handlers in ``_dispatch.py``, the compaction
        # trigger reaching via ``ctx``) keep working.
        self.turn_runner = self._build_turn_runner()
        self.turn_runner.session_id = initial_session_id
        # Before any producer starts: requests a previous process died
        # holding become interrupted turn-log entries (so the bootstrap
        # preamble shows them) + a notice on the next turn + one wake.
        self._recover_inbound_journal()
        # Chat rewind / edit / delete (context_rewind.py): per-turn
        # checkpoints + session forking. ``store`` is None on harnesses
        # with no rewindable transcript; the HTTP routes then 501.
        self.context_editor = context_rewind.ContextEditor(
            store=context_rewind.store_for_harness(
                self._model_config.speaking.harness, skills_cwd=self._skills_cwd
            ),
            state_dir=self._state_dir,
            session_path=self._session_path,
            turn_log_path=cfg.turn_log_path,
            summary_path=self._summary_path,
            state=context_rewind.EditorState(
                get_session_id=lambda: self.turn_runner.session_id,
                set_session_id=self._set_session_id_from_editor,
                is_busy=lambda: self._turn_lock.locked(),
            ),
        )
        if self.viewer_chat_transport is not None:
            self.viewer_chat_transport.set_context_handler(self._handle_context_request)
        # ContextProbe — read-only snapshot of the live context
        # composition for the CLI socket's ``{"type": "context"}``
        # request. All accessors are lambdas so the probe always
        # returns current state, never the value at construction
        # time.
        self.context_probe = ContextProbe(
            get_system_prompt=lambda: self.turn_runner.persona_prompt(),
            get_builtin_tools=lambda: list(BUILTIN_TOOLS),
            get_custom_tool_names=lambda: list(self.custom_tool_names),
            get_mcp_servers=lambda: dict(self.mcp_servers or {}),
            get_mcp_tool_defs=lambda: dict(self.mcp_tool_defs or {}),
            get_session_id=lambda: self.turn_runner.session_id,
            get_pending_preamble=lambda: self.turn_runner._pending_preamble,
            get_current_turn_kind=lambda: self._current_turn_kind,
            get_model=lambda: self.turn_runner._model
            or self.cfg.speaking.get("model"),
            get_backend=lambda: self._model_config.speaking.backend,
            get_mind_dir=lambda: str(self.cfg.mind_dir),
            get_skills_cwd=lambda: str(self._skills_cwd),
        )
        # Attach the probe to the CLI transport so its
        # ``{"type": "context"}`` RPC handler can answer requests.
        # The transport was built earlier (its lifecycle starts before
        # the probe's dependencies are wired); this is the post-hoc
        # bind.
        if self.cli_transport is not None:
            self.cli_transport.context_probe = self.context_probe
        # Same post-hoc bind for the WS gateway — it ships the same
        # ``{"type": "context"}`` RPC and expects a probe to answer.
        if self.ws_transport is not None:
            self.ws_transport.context_probe = self.context_probe
        self._config_path = cfg.mind_dir / "config" / "alice.config.json"
        self._config_mtime: float = (
            self._config_path.stat().st_mtime if self._config_path.is_file() else 0.0
        )

    # ------------------------------------------------------------------
    # What a turn needs. Built once for the live session, and anew for each
    # fork of it (:mod:`.session_fork`), whose ``self`` has a turn of its own.

    @property
    def _who(self) -> str:
        """Which of her this is: the live session, or the handle of a fork."""
        fork = getattr(self, "_fork", None)
        return fork.handle if fork is not None else one_at_a_time_module.MAIN

    def _build_tools(self) -> tuple[dict, list[str], dict]:
        return tools_module.build(
            self.cfg,
            address_book=self.address_book,
            sender=self._send_message,
            reactor=self._react,
            personae=self._personae,
            worker_steer=self._steer_worker,
            worker_lister=self._list_workers,
            note_principal=lambda: (
                self._current_principal_display_name
                if self._current_turn_kind == ModernMudTransport.name
                else None
            ),
            note_fields=lambda: self.noted.now(),
            private_note=self._private_note,
            current_acl=lambda: self._current_group_acl,
            reply_to=lambda: self._current_reply_channel,
            open_files=self._files_to_send,
            may_see_notes=self._may_see_notes,
            is_private=lambda: self._calls.wordless_turn,
            notes_found=lambda paths: self.privacy.notes_found(paths),
            sight=self._sight,
            held=lambda: self._box_on and not self._turn_whose.free,
            place_call=self._place_call if self._calls_on else None,
            hang_up=self._calls.hang_up if self._calls_on else None,
            learn_voice=self._calls.learn_voice if self._calls_on else None,
            conversation_audio=self._conversation_audio if self._audio_on else None,
            answer_in_chat=self._answer_in_chat if self._others_locked else None,
            refuses=self._refuse_for_other if self._others_locked else None,
            subject_agents=subject_agents_module.ForTurn(self._subject_desk, self) if self._subject_desk else None,
            wall=wall_module.ForTurn(self.wall, self) if self.wall.mode != wall_module.OFF else None,
        )

    def _private_note(self, given: dict[str, Any]) -> Optional[str]:
        """Why ``append_note`` may not write this (:func:`.private_notes.check`); not every harness has a gate before it."""
        return private_notes_module.check(self, "append_note", given) or None

    def _hooks(self) -> dict[str, list[HookMatcher]]:
        # Native Task interception via PreToolUse hook. The hook
        # fires before every Task/Agent call; we deny it (so the
        # SDK doesn't run the blocking built-in) and dispatch the
        # sub-agent into asyncio background work instead. The
        # deny reason becomes the model-visible tool result.
        # (PreToolUse rather than the SDK's can_use_tool callback,
        # which only fires when the CLI sends a permission request
        # — built-in tools in default mode never do — observed
        # empirically on the b06d2f1 deploy.)
        return {
            "PreToolUse": [
                # Matcher None == every tool: the hook gates ALL
                # tools for conversation-only group turns, then
                # intercepts Task/Agent as before.
                HookMatcher(
                    matcher=None,
                    hooks=[self._pretooluse_hook],
                ),
            ],
            # PostToolUse fires after every tool result. We use
            # it as the "next convenient point" for injecting
            # mid-turn inbound messages into Alice's context.
            # Matcher None == match every tool.
            "PostToolUse": [
                HookMatcher(
                    matcher=None,
                    hooks=[self._posttooluse_hook],
                ),
            ],
        }

    def _build_turn_runner(self, kind: type[TurnRunner] = TurnRunner, **changes: Any) -> TurnRunner:
        cfg = self.cfg
        settings: dict[str, Any] = dict(
            cfg=cfg,
            events=self.events,
            turns=self.turns,
            mcp_servers=self.mcp_servers,
            custom_tool_names=self.custom_tool_names,
            session_path=self._session_path,
            summary_path=self._summary_path,
            compaction=self.compaction,
            cli_transport=self.cli_transport,
            turn_did_send_getter=lambda: self._turn_did_send or self._answered_by_ringing(),
            may_stay_silent_getter=lambda: (
                self._current_turn_kind == "signal" and not self._turn_unanswered_ask
            ),
            current_reply_channel_getter=lambda: self._current_reply_channel,
            # Resolve transport name → instance for the lifecycle handler.
            # Same registry shape as the OutboxRouter above, evaluated
            # at call time so transports added later (or replaced during
            # a hot reload) are picked up.
            transport_for=lambda name: {
                "signal": self.signal_transport,
                "cli": self.cli_transport,
                "discord": self.discord_transport,
                "gmail": self.gmail_transport,
                "a2a": self.a2a_transport,
                "viewer-chat": self.viewer_chat_transport,
                "ws": self.ws_transport,
                "modern-mud": self.modern_mud_transport,
            }.get(name),
            system_prompt=self._system_prompt,
            # Plan 06 Phase 3: model.yml's speaking.model wins over
            # alice.config.json's speaking.model when set; back-compat
            # falls through to the legacy field when model.yml is
            # missing or omits speaking.model.
            model=factory_module.build_kernel_model(
                cfg.speaking, self._model_config.speaking
            ),
            # Plan-pi Phase B: thread the BackendSpec through so the
            # TurnRunner's per-turn make_kernel call picks the right
            # impl (AnthropicKernel for subscription/api/bedrock,
            # PiKernel for pi).
            backend=self._model_config.speaking,
            pi_send_message=lambda args: tools_module.messaging.send_message_from_args(
                args,
                address_book=self.address_book,
                sender=self._send_message,
                current_acl=lambda: self._current_group_acl,
                reply_to=lambda: self._current_reply_channel,
                open_files=self._files_to_send,
            ),
            # Plan-pi Phase C: kernel cwd swaps to the per-hemisphere
            # rendered skills dir; the agent retains read access to
            # the mind via add_dirs so skill bodies referencing
            # ~/alice-mind/... paths keep working.
            skills_cwd=self._skills_cwd,
            mind_dir=cfg.mind_dir,
            chat_status_dir=(
                pathlib.Path(os.environ["STATUS_DIR"])
                if os.environ.get("STATUS_DIR")
                else cfg.mind_dir / "inner" / "status"
            ),
            pi_steer_factory=self._open_pi_steer,
            # Pi watchdog / hard ceiling stopped a turn → short notice
            # on that turn's reply channel (see TurnRunner).
            turn_aborted_notifier=self._notify_turn_aborted,
            activity=self._activity,
            hooks=self._hooks(),
        )
        return kind(**{**settings, **changes})

    # ------------------------------------------------------------------
    # session_id / pending_preamble live on :class:`TurnRunner`
    # (Phase 6c of plan 01); proxy them so existing callers (the
    # handlers in ``_dispatch.py``, ``compaction.run()`` reaching
    # via ctx) keep working unchanged.

    @property
    def session_id(self) -> Optional[str]:
        return self.turn_runner.session_id

    @session_id.setter
    def session_id(self, value: Optional[str]) -> None:
        self.turn_runner.session_id = value

    @property
    def _pending_preamble(self) -> Optional[str]:
        return self.turn_runner._pending_preamble

    @_pending_preamble.setter
    def _pending_preamble(self, value: Optional[str]) -> None:
        self.turn_runner._pending_preamble = value

    async def _run_turn(
        self,
        prompt: str,
        *,
        turn_id: str,
        outbound_recipient: Optional[str],
        silent: bool = False,
        voice_mode: Optional[str] = None,
        cue_query: Optional[CueQuery] = None,
        audience: Optional[soul_module.Audience] = None,
        on_call: Optional[CallAnswer] = None,
        other: Optional[other_people_module.OtherPerson] = None,
        whose: Optional[home_box_module.Whose] = None,
    ) -> str:
        """Facade so handlers / tests can keep calling ``ctx._run_turn``.

        ``whose``: whose turn it is, for the closed room (:mod:`.home_box`). Left out
        while that is on, nothing but words is possible in the turn.

        ``other``: whose turn it is, when that is somebody who may not see
        the owner's things (see :mod:`.other_people`).

        ``voice_mode``: alice-console open-mic mode of this turn (lowers
        its thinking level; see ``turn_runner.thinking_for_voice_mode``).

        ``cue_query``: what to look up in the vault for this turn, or
        ``None`` for no lookup (see ``retrieval.cue_query``).

        ``audience``: who will read or hear the reply (see :mod:`.soul`);
        left out when soul pages are off.

        Resets the per-turn flags (``_turn_did_send`` /
        ``_turn_last_outbound``) before delegating because those
        live on the daemon — :meth:`_send_message` writes them, and
        :class:`TurnRunner` reads ``_turn_did_send`` via the
        injected getter to decide whether to emit ``missed_reply``.
        """
        self._turn_did_send = False
        self._turn_last_outbound = None
        self._turn_may_look_up = bool(cue_query)
        self._turn_may_search = bool(cue_query) and not cue_query.stranger
        self._turn_began_with = self._turn_audience = audience
        self._turn_voice = voice_mode
        self._turn_other = other
        box = getattr(self, "home_box", None)
        box_is = box.mode if box is not None else home_box_module.OFF
        self._turn_whose = home_box_module.FREE if box_is == home_box_module.OFF else whose or home_box_module.NOBODY_KNOWN
        self._turn_room = None
        held = box_is == home_box_module.ON and not self._turn_whose.free and not self._turn_whose.words_only
        self._turn_looked = getattr(self, "_turn_looked_before", False)
        if other is not None and other.held and self._others_locked:
            name = getattr(getattr(getattr(self, "_personae", None), "user", None), "name", "")
            prompt = other_people_module.notice(other, self.cfg.speaking, name, self.address_book.people) + prompt
        # A fork deals with one thing; what is new goes to the live session.
        forks = getattr(self, "forks", None) if getattr(self, "_fork", None) is None else None
        if forks is not None:
            forks.turn_begins()
        if not silent and getattr(self, "_fork", None) is None:
            prompt = _with_unseen_group_context(self, prompt)
        self._turn_reacted_ts = None
        self._turn_rang_them = False
        privacy = getattr(self, "privacy", None)
        if privacy is not None:
            privacy.new_turn()
            if not silent:
                prompt = privacy.take_news() + prompt
        wall = getattr(self, "wall", None)
        if wall is not None and not silent:
            prompt = wall.take_news() + prompt
        calls = getattr(self, "_calls", None)
        if calls is not None:
            calls.new_turn(turn_id)
            if held:
                calls.held_by(self._turn_whose.person)       # one answer to "whose turn is it", also for what asks elsewhere
        if forks is not None and not silent:
            brief, preface = forks.brief(voice=bool(voice_mode)), self._turn_preface
            self._turn_preface = ""
            prompt = f"{brief}\n\n{preface}{prompt}" if brief else preface + prompt
        owners = getattr(self, "noted", None)
        if owners is not None:
            owners.begin(turn_id)
        if held and owners is not None:
            owners.held_by(self._turn_whose.person)
        if cue_query:
            cue_query = dataclasses.replace(cue_query, sight=self._sight())
        private_notes_module.began(self)
        # A live (non-silent) kernel run is what a Send-now chat correction
        # may be injected into — any turn kind, incl. a background-task
        # completion with no channel; never compaction / idle flush.
        if not silent:
            self._live_turns = getattr(self, "_live_turns", 0) + 1
        editor = getattr(self, "context_editor", None)
        if editor is not None and not silent:
            try:
                editor.begin_turn(
                    turn_id=turn_id, kind=self._current_turn_kind or "", prompt=prompt
                )
            except Exception:  # noqa: BLE001 — bookkeeping must never break a turn
                log.exception("context checkpoint (begin) failed")
        activity = getattr(self, "_activity", None)
        if activity is not None:
            origin = getattr(self, "_activity_origin", None)
            activity.begin_turn(
                turn_id,
                origin
                or activity_module.origin_for(
                    self, silent=silent, voice_mode=voice_mode, prompt=prompt
                ),
            )
        went_through = False
        group = getattr(self, "_turn_group", None)      # one may join in the middle
        try:
            if held:
                self._turn_room = self.turn_runner.room = await box.begin(self, self._turn_whose, turn_id)
                prompt = self._turn_room.notice + prompt
            text = await self.turn_runner.run_turn(
                prompt,
                turn_id=turn_id,
                outbound_recipient=outbound_recipient,
                silent=silent,
                **({"voice_mode": voice_mode} if voice_mode else {}),
                **({"cue_query": cue_query} if cue_query else {}),
                **({"audience": audience} if audience else {}),
                **({"on_call": on_call} if on_call else {}),
            )
            # Broken off, or no answer from the model: nobody has dealt with what stood in it.
            went_through = getattr(self.turn_runner, "clean_end", True) is not False
            return text
        finally:
            if self._turn_room is not None:
                self._turn_room.over()
                self.turn_runner.room = self._turn_room = None
            # A call that comes too late belongs to nobody, not to the owner.
            self._last_whose, self._turn_whose = self._turn_whose, home_box_module.NOBODY_KNOWN if box_is == home_box_module.ON else home_box_module.FREE
            if forks is not None:
                forks.turn_over(went_through)
                forks.lock.release(one_at_a_time_module.MAIN)
            self._turn_may_look_up = self._turn_may_search = False
            self._turn_began_with = self._turn_audience = None
            self._turn_other = None
            self._turn_group = group
            self._turn_inbound = []
            if calls is not None:
                calls.end_turn()
            if owners is not None:
                owners.end()
            if activity is not None:
                activity.end_turn(turn_id)
            if not silent:
                self._live_turns = max(0, getattr(self, "_live_turns", 1) - 1)
            if editor is not None and not silent:
                try:
                    editor.end_turn()
                except Exception:  # noqa: BLE001
                    log.exception("context checkpoint (end) failed")

    def _may_see_notes(self) -> bool:
        """Whether everyone who will read this turn's reply may see private
        notes, or nobody will: a turn of her own. No turn, no permission; a group never has it."""
        calls = getattr(self, "_calls", None)
        return ((self._turn_may_search or not self._readers() and self._turn_other is None) and self._current_group_acl is None
                and not (calls is not None and calls.private_over))

    def _readers(self) -> tuple[str, ...]:
        """Who reads or hears the answer of the running turn (:mod:`.retrieval.readers`)."""
        owners, calls = getattr(self, "noted", None), getattr(self, "_calls", None)
        now = owners.readers if owners is not None else (readers_module.ANYBODY,)
        over = getattr(self, "_current_group_acl", None) is not None or calls is not None and calls.private_over
        return readers_module.with_reader(now, readers_module.ANYBODY) if over else now

    def _sight(self) -> readers_module.Sight:
        """What of the notes they may be shown."""
        name = getattr(getattr(getattr(self, "_personae", None), "user", None), "name", "")
        owner = signal_group_module.owner_principal_id(self.address_book, name) or readers_module.OWNER_WITHOUT_ID
        return readers_module.Sight(
            self._readers(), owner=owner, people=frozenset(p.id for p in self.address_book.all_principals()),
            ring=lambda person: readers_module.ring_of(person, speaking=self.cfg.speaking, book=self.address_book, owner=owner))

    def _refuse_for_other(
        self,
        tool: str,
        given: Any,
        cwd: Optional[str] = None,
        *,
        other: Optional[other_people_module.OtherPerson] = None,
    ) -> str:
        """Why this tool call may not go ahead in a turn, or a job, for somebody
        else (:mod:`.other_people`), or "". While that is switched off it is
        always "", and only the log says what it would have been."""
        other = other or getattr(self, "_turn_other", None)
        if other is None or not other.held:
            return ""
        try:
            activity = other_people_module.needed(
                tool, given, cwd=cwd, files=other.files, whom=other_people_module.recipient(self, other.person)
            )
            if not activity or other_people_module.may(other, activity, self.cfg.speaking, self.address_book.people):
                return ""
        except Exception:  # noqa: BLE001 — a broken rule is a closed one
            log.exception("the check for other people's turns failed")
            activity = other_people_module.UNKNOWN
        locked = getattr(self, "_others_locked", False)
        with contextlib.suppress(Exception):
            # No words, no path: who, and with which tool.
            self.events.emit(
                "other_person_tool", person=other.person, tool=tool, activity=activity, refused=locked
            )
        return other_people_module.refusal(activity) if locked else ""

    def _answer_in_chat(self, text: str) -> str:
        """``answer_in_chat``: into the console thread this turn came from."""
        other = getattr(self, "_turn_other", None)
        if refused := _from_a_fork(self, "a message in the chat", other.person if other is not None else "", text):
            return refused.for_alice
        if other is None or not other.thread:
            return "this turn didn't come from somebody else's console thread. Answer as you usually do there"
        from status_site.cli import post_in_thread

        try:
            post_in_thread(self.turn_runner.chat_status_dir, other.thread, text, reply=True)
        except OSError as exc:
            log.exception("answer_in_chat failed")
            return f"it couldn't be written ({type(exc).__name__})"
        return ""

    async def _place_call(self, person: str, opening: str, urgent: bool, read_page: str = "") -> tuple[bool, str]:
        """``call_person``: ring somebody, if this turn may."""
        if refused := _from_a_fork(self, "a call", person, opening):
            return False, refused.for_alice
        if self._current_group_acl is not None:
            ok, detail = False, calls_module.NOT_FROM_A_GROUP
        else:
            ok, detail = await self._calls.place(person, opening, urgent=urgent, read_page=read_page)
            if ok and self._current_turn_kind == "signal" and self._react_target is not None:
                writer = self.address_book.lookup_by_native("signal", self._react_target[1])
                if writer is not None and writer.id == self._calls.rung_last:
                    # That is her answer. A question read after it is still open.
                    self._turn_rang_them, self._turn_unanswered_ask = True, False
        self.events.emit("call_placed" if ok else "call_refused", person=person[:40], detail=detail)
        return ok, detail

    async def _conversation_audio(self, **req: Any) -> dict[str, Any]:
        if refused := _from_a_fork(self, "something played to them"):
            return {"ok": False, "error": refused.for_alice}
        if self._current_group_acl is not None:       # what they listen to is nobody else's business
            return {"ok": False, "error": "not_theirs"}
        return await self._calls.audio(**req)

    def _answered_by_ringing(self) -> bool:
        """Somebody wrote, and she calls them: no missed reply, and no 👍 needed."""
        return getattr(self, "_turn_rang_them", False) and not self._turn_unanswered_ask

    def _write_instead_of_calling(self, who: PrincipalRecord, text: str) -> None:
        """Their call didn't connect, nor did calling back. They are holding the
        phone right now, so this goes out at night too, and without a turn."""

        async def send() -> None:
            try:
                await self._dispatch_outbound(
                    ChannelRef("signal", calls_module.signal_ids(who)[0], durable=True),
                    text,
                    bypass_quiet=True,
                    cleared="fixed text",
                )
            except Exception:  # noqa: BLE001
                log.exception("couldn't tell %s that their call didn't connect", who.id)

        self._no_line_task = asyncio.create_task(send(), name="call-no-line")

    def _others_may_hear(self) -> None:
        """A message from a room with other people in it joined the running
        turn: no private notes for the rest of it, nor for jobs it starts."""
        self._turn_voice = self._turn_voice or "joined"
        self._turn_may_look_up = self._turn_may_search = False
        self.noted.readers = readers_module.with_reader(self.noted.readers, readers_module.ANYBODY)

    def _set_session_id_from_editor(self, sid: Optional[str]) -> None:
        self.turn_runner.session_id = sid
        if sid is None:
            # Fresh session next turn: re-prime Layer 2 from the (already
            # truncated) turn_log + summary.
            self.turn_runner.prime_bootstrap_preamble()

    async def _handle_context_request(self, payload: dict) -> tuple[int, dict]:
        """Viewer-chat ``/api/viewer-chat/context`` backend — see
        :func:`context_rewind.handle_request`. ``retract_queued`` is the
        console's "Edit" on a queued bubble (see :meth:`_retract_queued`)."""
        if isinstance(payload, dict) and payload.get("action") == "retract_queued":
            return self._retract_queued(payload)
        return await context_rewind.handle_request(
            self.context_editor, self._turn_lock, payload, emit=self.events.emit
        )

    def _prime_bootstrap_preamble(self) -> None:
        """Facade so :class:`CompactionTrigger.run` can reach the
        preamble primer through ctx."""
        self.turn_runner.prime_bootstrap_preamble()

    # ------------------------------------------------------------------
    # Lifecycle

    async def run(self) -> None:
        # Resolve auth from alice.env + os.environ. ensure_auth_env() sets
        # the right vars on os.environ so the Agent SDK's CLI subprocess
        # inherits either subscription (CLAUDE_CODE_OAUTH_TOKEN), api-mode
        # (ANTHROPIC_BASE_URL + ANTHROPIC_API_KEY), or bedrock-mode
        # (CLAUDE_CODE_USE_BEDROCK=1 + AWS_REGION) credentials.
        #
        # Plan 06 Phase 3: when model.yml declares the speaking backend
        # explicitly, pass that as ``mode_hint`` so the resolution is
        # config-driven rather than implicit-from-env. Minds without
        # model.yml fall through to the implicit logic (mode_hint=None).
        speaking_backend = self._model_config.speaking
        ensure_auth_env(
            mode_hint=speaking_backend.backend,
            aws_region=speaking_backend.region,
            aws_profile=speaking_backend.profile,
        )

        loop = asyncio.get_event_loop()

        # Force-stop hard budget: once the second signal fires we
        # guarantee the process exits within this many seconds, even
        # if asyncio cancellation is being swallowed somewhere (e.g.
        # an in-flight subagent's CLI subprocess that ignores
        # CancelledError, or a transport.stop() blocked in sync I/O).
        # Override via env for ops; floor at 1s.
        force_stop_budget_env = os.environ.get(
            "ALICE_SPEAKING_FORCE_STOP_BUDGET", ""
        ).strip()
        try:
            force_stop_budget = (
                float(force_stop_budget_env)
                if force_stop_budget_env
                else 8.0
            )
        except ValueError:
            log.warning(
                "ignoring non-numeric ALICE_SPEAKING_FORCE_STOP_BUDGET=%r",
                force_stop_budget_env,
            )
            force_stop_budget = 8.0
        force_stop_budget = max(1.0, force_stop_budget)

        def _hard_kill_after_budget() -> None:
            # Runs on a plain daemon thread so it survives even if
            # the event loop is wedged. If we get here the shutdown
            # sequence didn't finish in time — exit hard. Non-zero
            # because this is an abnormal exit; init/Docker will
            # restart the container.
            log.error(
                "force-stop budget (%.1fs) elapsed; calling os._exit(1)",
                force_stop_budget,
            )
            os._exit(1)

        def _on_signal() -> None:
            if not self._drain.is_set():
                log.info("signal received; entering drain mode")
                self._drain.set()
            else:
                log.warning(
                    "second signal received; force-stopping (hard kill in %.1fs)",
                    force_stop_budget,
                )
                self._stop.set()
                # Arm the wall-clock guard exactly once.
                if not getattr(self, "_hard_kill_armed", False):
                    self._hard_kill_armed = True
                    t = threading.Timer(
                        force_stop_budget, _hard_kill_after_budget
                    )
                    t.daemon = True
                    t.start()

        for sig in (_signal.SIGTERM, _signal.SIGINT):
            loop.add_signal_handler(sig, _on_signal)

        self.events.emit(
            "daemon_start",
            model=self.turn_runner._model or self.cfg.speaking.get("model"),
            backend=self._model_config.speaking.backend,
            session_id=self.session_id,
            compaction_threshold=self.cfg.speaking.get("context_compaction_threshold"),
            bootstrap_turns=self.cfg.speaking.get("context_bootstrap_turns"),
        )
        try:
            if self.signal is not None and self.signal_transport is not None:
                log.info("waiting for signal-cli at %s", self.cfg.signal_api)
                await self.signal.wait_ready()
                await self.signal_transport.start()
            else:
                log.info("signal disabled (no SIGNAL_ACCOUNT); skipping signal-cli")
            log.info("daemon ready; listening")
            self.events.emit("daemon_ready", signal_api=self.cfg.signal_api)
            self.face.set_idle()

            # Notices about stopped messages that hadn't got through yet.
            if self.signal_transport is not None:
                self.privacy.notices.start()

            # If quiet hours ended while we were down, drain the queue first.
            if not is_quiet_hours(self.cfg.speaking) and self.quiet_queue.size() > 0:
                await self.quiet_queue_runner.drain(reason="startup")

            # Prime the Layer 2 bootstrap preamble if we don't have a
            # session to resume. The consumer picks it up on the first turn.
            self._prime_bootstrap_preamble()

            # Phase 5 of plan 01: every event-producing source owns
            # its own producer task, including the surface and
            # emergency watchers. Daemon supervises them under
            # uniform start/cancel semantics; the only thing left
            # daemon-private is the quiet-hours queue watcher (a
            # cross-cutting concern, not an event source).
            # Follow-ups that were sitting in the mid-turn inbox when
            # the previous process died: re-queue them as surfaces.
            self._recover_mid_turn_inbox()
            # Work a fork was at when the previous process ended, and records.
            self.forks.recover()
            self.talks.look()
            self._recover_cut_off_jobs()

            ctx = _dispatch_module.DaemonContext(self)
            self._calls.listen()

            # Startup phase: best-effort one-shot tasks that prime
            # ``ctx`` with mind-state (surface backlog, fitness
            # registry, meso-cycle, cortex-index freshness). Each
            # source is fail-soft per-source, so a missing mind
            # file or a kernel-side OSError doesn't block boot.
            await factory_module.run_startup_phase(self._registry, ctx)

            producers: list[asyncio.Task] = [
                asyncio.create_task(
                    self.quiet_queue_runner.watch(), name="quiet-watch"
                ),
            ]
            if self._subject_desk is not None:
                producers.append(asyncio.create_task(self._subject_desk.watch(), name="subject-agents"))
            producers.append(asyncio.create_task(self.wall.watch(), name="public-alice"))
            producers.append(asyncio.create_task(self.home_box.watch(), name="home-box"))
            for source in self._registry.all_event_sources():
                # Transports that need a network-level handshake
                # (Discord, A2A) expose ``start()`` on the channel-
                # layer half of the Transport protocol. Internal
                # sources (SurfaceWatcher, EmergencyWatcher) don't.
                start = getattr(source, "start", None)
                if start is not None:
                    await start()
                task = source.producer(ctx)
                if task is not None:
                    producers.append(task)
            # Signal owns its own per-transport consumer loop
            # (Phase 2a) and is intentionally absent from the
            # registry; schedule it separately. Tracked apart from
            # ``producers`` so drain can stop just its inner _produce
            # while leaving _consume to finish the inbox.
            signal_run_task: Optional[asyncio.Task] = None
            if self.signal_transport is not None:
                signal_run_task = self.signal_transport.producer(ctx)
            consumer = asyncio.create_task(self._consumer(), name="consumer")
            drain_task = asyncio.create_task(self._drain.wait(), name="drain")
            stop_task = asyncio.create_task(self._stop.wait(), name="stop")

            watch_set: set[asyncio.Task] = {
                *producers,
                consumer,
                drain_task,
                stop_task,
            }
            if signal_run_task is not None:
                watch_set.add(signal_run_task)

            done, _ = await asyncio.wait(
                watch_set, return_when=asyncio.FIRST_COMPLETED
            )
            log.info("shutdown trigger: %s", [t.get_name() for t in done])

            if stop_task in done:
                # Force-stop path: SIGTERM with no preceding drain
                # (_drain not set first), or a second signal during
                # drain. Cancel everything now; in-flight turn dies
                # via CancelledError — but bound the await so a task
                # that swallows CancelledError can't wedge shutdown.
                # The wall-clock timer armed in _on_signal is the
                # last-resort backstop (os._exit after budget).
                log.warning("force-stop: cancelling all tasks")
                cancel_set: list[asyncio.Task] = [
                    *producers,
                    consumer,
                    drain_task,
                ]
                if signal_run_task is not None:
                    cancel_set.append(signal_run_task)
                # Subagent tasks (the most likely offender: their
                # claude CLI subprocess may not honor CancelledError
                # promptly). Cancel these too on force-stop.
                cancel_set.extend(
                    t for t in self._subagent_tasks.values() if not t.done()
                )
                cancel_set.extend(t for t in (self.forks.task, *(x.task for x in self.talks.live)) if t is not None)
                for task in cancel_set:
                    if not task.done():
                        task.cancel()
                # Bounded join: ``asyncio.wait(timeout=N)`` is
                # genuinely bounded -- it returns (done, pending)
                # without awaiting pending tasks. ``wait_for(gather(...))``
                # is NOT: if any child swallows CancelledError, the
                # inner ``_cancel_and_wait`` hangs indefinitely. The
                # wall-clock os._exit guard armed in _on_signal is
                # the absolute backstop either way.
                if cancel_set:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait(cancel_set, timeout=3.0)
                stragglers = [t for t in cancel_set if not t.done()]
                if stragglers:
                    log.warning(
                        "force-stop: %d task(s) did not honor cancel in 3s: %s",
                        len(stragglers),
                        [t.get_name() for t in stragglers],
                    )
            else:
                # Drain path. Triggered by SIGTERM (drain_task done)
                # or by an upstream task crashing — either way the
                # in-flight turn shouldn't pay the price. Stop
                # accepting new events; let consumers finish what's
                # already queued; then exit.
                log.info("drain: stopping producers (no new events accepted)")

                # Cancel non-Signal producers; events they've already
                # pushed to ``self._queue`` stay there and will be
                # processed by the main consumer below.
                for prod in producers:
                    if not prod.done():
                        prod.cancel()
                for prod in producers:
                    with contextlib.suppress(BaseException):
                        await prod

                # Signal: stop the inner _produce, let _consume finish
                # the inbox. Supervisor task is cancelled afterwards.
                if self.signal_transport is not None:
                    with contextlib.suppress(Exception):
                        await self.signal_transport.drain()

                # Background subagents: cancel everything still running.
                # Each task's finally block pushes a completion event
                # before exiting (now flagged is_error=True via the
                # CancelledError path), so any in-flight handles still
                # surface back as "didn't finish" rather than vanishing
                # from the registry. Await with suppression — the tasks
                # may raise CancelledError or propagate other transport
                # errors as they tear down.
                if self._subagent_tasks:
                    log.info(
                        "drain: cancelling %d in-flight subagent task(s)",
                        len(self._subagent_tasks),
                    )
                    subagent_snapshot = list(self._subagent_tasks.values())
                    for task in subagent_snapshot:
                        if not task.done():
                            task.cancel()
                    # Bounded await: ``asyncio.wait(timeout=N)`` returns
                    # (done, pending) without re-awaiting pending tasks.
                    # A subagent whose claude CLI subprocess swallows
                    # CancelledError stays in ``pending``; we log and
                    # move on rather than wedge.
                    if subagent_snapshot:
                        with contextlib.suppress(BaseException):
                            await asyncio.wait(
                                subagent_snapshot, timeout=3.0
                            )
                    stragglers = [
                        t for t in subagent_snapshot if not t.done()
                    ]
                    if stragglers:
                        log.warning(
                            "drain: %d subagent task(s) did not honor "
                            "cancel in 3s: %s",
                            len(stragglers),
                            [t.get_name() for t in stragglers],
                        )

                # A fork gets a moment. What isn't through goes on after the restart.
                await asyncio.gather(self.forks.drain(), self.talks.drain())
                await self.wall.public.close()

                log.info("drain: waiting for in-flight turn + queued events")
                drain_timeout_env = os.environ.get(
                    "ALICE_SPEAKING_DRAIN_TIMEOUT", ""
                ).strip()
                drain_timeout: Optional[float]
                try:
                    drain_timeout = (
                        float(drain_timeout_env) if drain_timeout_env else None
                    )
                except ValueError:
                    log.warning(
                        "ignoring non-numeric ALICE_SPEAKING_DRAIN_TIMEOUT=%r",
                        drain_timeout_env,
                    )
                    drain_timeout = None

                # _queue.join() blocks until every put() has a matching
                # task_done(). Consumer's task_done is in finally
                # (see _consumer below), so this implicitly waits for
                # the current turn to complete.
                drain_await = asyncio.create_task(
                    self._queue.join(), name="drain-await"
                )
                stop_during_drain = asyncio.create_task(
                    self._stop.wait(), name="stop-during-drain"
                )
                try:
                    if drain_timeout is not None:
                        done2, _ = await asyncio.wait(
                            {drain_await, stop_during_drain},
                            timeout=drain_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done2:
                            log.warning(
                                "drain timeout (%.1fs) exceeded", drain_timeout
                            )
                    else:
                        await asyncio.wait(
                            {drain_await, stop_during_drain},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    if stop_during_drain.done() and not drain_await.done():
                        log.warning("force-stop received mid-drain")
                finally:
                    for task in (drain_await, stop_during_drain):
                        if not task.done():
                            task.cancel()
                        with contextlib.suppress(BaseException):
                            await task

                log.info("drain complete; cancelling consumers")
                cancel_set = [consumer, drain_task]
                if signal_run_task is not None:
                    cancel_set.append(signal_run_task)
                for task in cancel_set:
                    if not task.done():
                        task.cancel()
                # Bounded await: ``asyncio.wait(timeout=N)`` is the
                # only genuinely bounded primitive when cancellation
                # may be swallowed. The wall-clock timer armed by a
                # subsequent SIGTERM is the absolute backstop.
                if cancel_set:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait(cancel_set, timeout=5.0)
                stragglers = [t for t in cancel_set if not t.done()]
                if stragglers:
                    log.warning(
                        "drain: %d consumer task(s) did not honor "
                        "cancel in 5s: %s",
                        len(stragglers),
                        [t.get_name() for t in stragglers],
                    )
        finally:
            self._calls.close()
            # Bounded transport teardown: any single stop() that
            # blocks in sync I/O could otherwise wedge shutdown
            # indefinitely. Per-call cap is small; the wall-clock
            # force-stop guard is the absolute backstop.
            async def _stop_with_timeout(name: str, coro_factory) -> None:
                try:
                    await asyncio.wait_for(coro_factory(), timeout=3.0)
                except asyncio.TimeoutError:
                    log.warning(
                        "shutdown: %s.stop() exceeded 3s timeout", name
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "shutdown: %s.stop() raised %s: %s",
                        name,
                        type(exc).__name__,
                        exc,
                    )

            if self.signal_transport is not None:
                await _stop_with_timeout(
                    "signal_transport", self.signal_transport.stop
                )
            if self.signal is not None:
                await _stop_with_timeout("signal", self.signal.aclose)
            if self.cli_transport is not None:
                await _stop_with_timeout(
                    "cli_transport", self.cli_transport.stop
                )
            if self.discord_transport is not None:
                await _stop_with_timeout(
                    "discord_transport", self.discord_transport.stop
                )
            if self.gmail_transport is not None:
                await _stop_with_timeout(
                    "gmail_transport", self.gmail_transport.stop
                )
            if self.a2a_transport is not None:
                await _stop_with_timeout(
                    "a2a_transport", self.a2a_transport.stop
                )
            if self.modern_mud_transport is not None:
                await _stop_with_timeout(
                    "modern_mud_transport", self.modern_mud_transport.stop
                )
            if self.viewer_chat_transport is not None:
                await _stop_with_timeout(
                    "viewer_chat_transport", self.viewer_chat_transport.stop
                )
            self._activity.stop()
            self.events.emit("shutdown")
            log.info("shutdown complete")

    # ------------------------------------------------------------------
    # Producers
    #
    # All event-producing sources own their producer task in Phase 5
    # of plan 01: transports under ``transports/*`` (Phase 2),
    # internal sources under ``internal/*`` (Phase 5). Daemon's
    # ``run()`` schedules them via ``self._registry``; nothing
    # event-source-specific lives here anymore.

    # ------------------------------------------------------------------
    # Consumer

    async def _consumer(self) -> None:
        # Signal events bypass this loop — Phase 2a of plan 01 routes
        # them through SignalTransport's own per-transport inbox.
        # Everything else (CLI, Discord, A2A, surfaces, emergencies)
        # reaches the dispatcher here, and Phase 3's registry routes
        # by ``type(event)`` instead of an isinstance ladder.
        ctx = _dispatch_module.DaemonContext(self)
        forks = getattr(self, "forks", None)
        while True:
            event = await self._queue.get()
            try:
                source = self._registry.lookup(type(event))
                if source is None:
                    log.warning("no handler for event type: %s", type(event).__name__)
                    # Retire its journal record too, or it is replayed as
                    # a "cut-off request" on every later restart.
                    self._queue.finish([event])
                    continue
                talks = getattr(self, "talks", None)
                if talks is not None and talks.hand_in(event):
                    self._queue.finish([event])
                    continue
                if forks is not None and forks.takes(event):
                    # It runs beside the session; nobody waits for it.
                    if not self._turn_lock.locked():
                        self._maybe_reload_config()
                    if forks.on:
                        forks.submit(event)
                        continue
                self._consumer_waiting = event
                async with self._turn_lock:
                    self._consumer_waiting = None
                    if self._take_retracted(event):
                        # Taken back by its sender before its turn began.
                        self._queue.finish([event])
                        continue
                    self.face.set_state("thinking")
                    try:
                        self._queue.begin([event])
                        await self._pre_turn(event)
                        self._turn_preface = forks.hand_over(event) if forks is not None else ""
                        await source.handle(ctx, event)
                        if forks is not None:
                            forks.handed_over(event)
                    finally:
                        self._turn_preface = ""
                        # Send-now chat corrections the turn never drained
                        # fall back to their own queued turn.
                        with contextlib.suppress(Exception):
                            self._flush_chat_injects()
                        self.face.set_idle()
                # Not reached on cancellation: a cut-off turn keeps its
                # journal record for the next process to recover.
                self._queue.finish([event])
            except Exception:
                log.exception("consumer error handling %s", type(event).__name__)
                self._queue.finish([event])
            finally:
                self._queue.task_done()

    async def _hand_in(self, event: Any) -> None:
        """Something that needs a turn. If it belongs to a conversation by voice that has a
        session of its own, it doesn't stand in the queue behind what the main session does."""
        if not self.talks.hand_in(event):
            await self._queue.put(event)

    async def _pre_turn(self, event: object) -> None:
        """Pre-turn services run before any handler.

        Both consumers (the dispatcher main loop and SignalTransport's
        per-transport batch loop) hold ``self._turn_lock`` and call
        this so the config reload + compaction policy can't race.
        Compaction runs BEFORE any inbound event so the token check
        from the previous turn has a chance to roll the session
        before we append more context. Phase 6b of plan 01 routes
        the policy through :class:`CompactionTrigger.should_run` —
        the deferral hook lives there.
        """
        self._maybe_reload_config()
        self._maybe_people_changed()
        if self.compaction.should_run(event):
            await self.compaction.run(_dispatch_module.DaemonContext(self))

    def _people_differ(self, place: str, old: Any, new: Any) -> None:
        """The people file is on ``compare`` and says something else than the lists. No words, no addresses."""
        def plain(x: Any) -> Any:
            return sorted(x) if isinstance(x, (set, frozenset)) else x

        events = getattr(self, "events", None)
        if events is not None:
            events.emit("people_differ", place=place, old=plain(old), by_record=plain(new))

    def _maybe_people_changed(self) -> None:
        """The console has a list of who may call, and one of who may write by program."""
        people = getattr(getattr(self, "address_book", None), "people", None)
        if people is None or people.version == getattr(self, "_people_version", None):
            return
        self._people_version = people.version
        if people.mode == people_module.ON and os.access(people.path, os.W_OK):
            log.error("people: the file is on and can be written from here. Mount its folder read-only (docs/components/people.md)")
        for told in (getattr(self, "_calls", None), getattr(self, "_text_talks", None)):
            if told is not None:
                told.write_policy()

    def _maybe_reload_config(self) -> None:
        """Reload alice.config.json if it has changed on disk.

        Hot-reload happens at event boundaries — each signal / surface /
        emergency turn begins with the freshest config. Alice's `write_config`
        tool therefore takes effect on her next turn, no daemon restart
        needed. Hot-reloadable: model, quiet_hours,
        working_context_token_budget, context_bootstrap_turns,
        context_compaction_threshold, signal.dispatch.forwards.
        """
        if not self._config_path.is_file():
            return
        try:
            mtime = self._config_path.stat().st_mtime
        except OSError:
            return
        if mtime == self._config_mtime:
            return
        try:
            new_cfg = config_module.load()
        except Exception:  # noqa: BLE001
            log.exception("config reload failed; keeping current cfg")
            return
        # Mutate cfg.speaking in place rather than rebinding self.cfg —
        # TurnRunner and other components hold the original Config by
        # reference (captured at startup), so a rebind would leave their
        # ``self._cfg.speaking`` pointing at the pre-reload dict and the
        # changed knobs (compaction threshold, etc.) would never reach
        # the per-turn read sites.
        old_speaking = dict(self.cfg.speaking)
        self.cfg.speaking.clear()
        self.cfg.speaking.update(new_cfg.speaking)
        # signal_dispatch is a frozen dataclass — can't mutate in
        # place. Reassigning the attribute on the shared Config
        # object is fine: every consumer reads it as
        # ``ctx.cfg.signal_dispatch`` on each inbound envelope
        # (see :meth:`SignalTransport._produce`), so swapping the
        # attribute lets the next envelope pick up the new ruleset
        # without any producer-side cache invalidation.
        old_dispatch = self.cfg.signal_dispatch
        self.cfg.signal_dispatch = new_cfg.signal_dispatch
        # Same swap semantics for the group allowlist (read per envelope).
        old_groups = self.cfg.signal_groups
        self.cfg.signal_groups = new_cfg.signal_groups
        self._config_mtime = mtime
        changes = {
            k: v for k, v in self.cfg.speaking.items() if old_speaking.get(k) != v
        }
        changed_keys = list(changes.keys())
        if old_dispatch != new_cfg.signal_dispatch:
            changed_keys.append("signal_dispatch")
        if old_groups != new_cfg.signal_groups:
            changed_keys.append("signal_groups")
        if "calls" in changes and getattr(self, "_calls", None) is not None:
            self._calls.write_policy()
        if "text_talk" in changes and getattr(self, "_text_talks", None) is not None:
            self._text_talks.write_policy()
        log.info(
            "config reloaded (changes: %s)", changed_keys or "none observed"
        )
        self.events.emit("config_reload", changes=changed_keys)

    # ------------------------------------------------------------------
    # Per-event handlers (CLI, Discord, A2A, Signal, Surface, Emergency)
    # all live in :mod:`alice_speaking._dispatch` (Phase 1 of plan 01)
    # and are reached via the source registry (Phase 3) or — for Signal
    # — its per-transport consumer loop (Phase 2a). Daemon-side delegate
    # methods retired with Phase 3.

    # Per-transport prompt assembly lives on each transport class
    # (Phase 6c of plan 01) — handlers in :mod:`_dispatch` reach
    # ``ctx.<name>_transport.build_prompt(...)``.

    # Quiet-hours queue watcher + manual drain live on
    # :class:`QuietQueueRunner` (Phase 6c of plan 01). Surface /
    # emergency archive live on the watcher classes
    # (``ctx._surface_watcher.archive_unresolved(...)`` /
    # ``ctx._emergency_watcher.archive(...)``).

    # ------------------------------------------------------------------
    # Mid-turn context injection — producer-side routing + drain helpers

    @staticmethod
    def _channel_key(channel: "ChannelRef") -> str:
        identity = channel.conversation_id or channel.address
        return f"{channel.transport}:{identity}"

    def divert_to_mid_turn(
        self, channel: "ChannelRef", text: str, original_event: Any
    ) -> bool:
        """Producer entry point. Returns True when the inbound is
        diverted into the mid-turn inbox; False when the caller should
        proceed with normal queueing (start a new turn after the
        current one finishes).

        Producers (Signal ``_produce``, CLI ``_produce``, Gmail) call
        this with the inbound's canonical channel + display text +
        the transport's original event object. The event is what we
        push back onto the per-transport queue at turn-end if the
        drain didn't deliver it (so a tool-less turn doesn't
        black-hole the message).

        Drains: Claude Code turns via the PostToolUse hook; pi turns
        via the per-turn steer inbox (pushed here, immediately). The
        message is also persisted so a restart can't lose it.
        """
        # No in-flight turn, no channel to inject into.
        if self._current_reply_channel is None:
            return False
        # Once Alice has replied on the channel, the conversation has
        # logically rolled — drained messages would be acting on a
        # finished thread. Queue as a new turn instead. Exception: a
        # live pi steer inbox means the turn is still working after an
        # early "on it" reply (e.g. waiting on a long tool) — steer the
        # follow-up in so it isn't stuck in silence behind the turn.
        # Undelivered steers still roll over via the turn-end flush.
        if self._current_turn_replied:
            steer = getattr(self, "_pi_steer", None)
            if steer is None or not steer.active:
                return False
        cur_key = self._channel_key(self._current_reply_channel)
        new_key = self._channel_key(channel)
        if cur_key != new_key:
            return False
        whose = None
        if (box := getattr(self, "home_box", None)) is not None and box.mode != home_box_module.OFF:
            whose = home_box_module.for_event(self, original_event)
            if not self._turn_whose.same(whose) and box.on:
                return False                 # one turn, one person: else it would do for one what only the other may
            box.sent_too(self._turn_room, whose)
        if isinstance(original_event, CLIEvent) and original_event.message.metadata.get(
            "voice_mode"
        ):
            self._others_may_hear()
        if getattr(self, "_current_group_acl", None) is None:
            self._turn_other = other_people_module.joined(
                getattr(self, "_turn_other", None), other_people_module.for_event(self, original_event)
            )
        self._turn_inbound = [*getattr(self, "_turn_inbound", ()), text or ""]
        entry_id = uuid.uuid4().hex[:12]
        self._mid_turn_inbox.setdefault(cur_key, []).append(
            (text, original_event, entry_id)
        )
        store = getattr(self, "_mid_turn_store", None)
        if store is not None:
            store.add(
                entry_id,
                {
                    "channel": cur_key,
                    "transport": channel.transport,
                    "principal": self._current_principal_display_name or "",
                    "text": text or "",
                    "ts": time.time(),
                    # Original receive time — what the recovered surface
                    # shows, and what the recovery age filter checks.
                    "msg_ts": event_ts(original_event),
                    "delivered": False,
                    **({"whose": home_box_module.to_json(whose)} if whose is not None else {}),
                },
            )
        steered = self._push_pi_steer(entry_id, text, event=original_event)
        self.events.emit(
            "mid_turn_inbound_diverted",
            channel=cur_key,
            text_chars=len(text or ""),
            pending=len(self._mid_turn_inbox[cur_key]),
            entry_id=entry_id,
            transport="pi-steer" if steered else "inbox",
        )
        self._ack_mid_turn_queued(original_event)
        return True

    async def _notify_turn_aborted(self, text: str, *, owner_only: bool = False) -> None:
        """TurnRunner's ``turn_aborted_notifier``: reply on the running
        turn's own channel through the normal send path (quiet hours,
        did-send and turn-log bookkeeping stay consistent).

        ``owner_only``: about the owner's account, so not for a group."""
        if owner_only and getattr(self, "_current_group_acl", None) is not None:
            return
        await self._send_message(SELF_RECIPIENT, text)

    def _ack_mid_turn_queued(self, event: Any) -> None:
        """Tell a CLI sender (a second ``alice-client`` connection) right
        away that its message is queued for the running turn, so chat UIs
        show "delivered, queued" instead of nothing. Never raises."""
        cli = getattr(self, "cli_transport", None)
        cur = self._current_reply_channel
        if cli is None or not isinstance(event, CLIEvent):
            return
        origin = event.message.origin
        if cur is not None and cur.address == origin.address:
            return  # same connection as the running turn
        signal_queued = getattr(cli, "signal_queued", None)
        if signal_queued is None:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(
                signal_queued(origin), name="cli-queued-ack"
            )

    def _format_mid_turn_block(self, texts: list[str]) -> str:
        """The user-visible block both drains inject (hook + pi steer)."""
        principal = self._current_principal_display_name or "the user"
        if len(texts) == 1:
            header = (
                f"--- {principal} sent a follow-up message while you "
                "were working on this turn ---"
            )
        else:
            header = (
                f"--- {principal} sent {len(texts)} follow-up messages "
                "while you were working on this turn ---"
            )
        body_lines = [f"{principal}: {text}" for text in texts]
        return "\n".join([header, *body_lines])

    # -- pi steering -----------------------------------------------------

    def _push_pi_steer(
        self,
        entry_id: str,
        text: str,
        block: Optional[str] = None,
        *,
        event: Any,
    ) -> bool:
        steer = getattr(self, "_pi_steer", None)
        if steer is None or not steer.active or not text:
            return False
        return steer.push(
            entry_id,
            _soul_page_for_joined(self, event)
            + (block or self._format_mid_turn_block([text])),
        )

    def _open_pi_steer(self, turn_id: str) -> PiSteerInbox:
        """TurnRunner's ``pi_steer_factory``: open this turn's steer
        inbox, make it the drain target, and hand it anything that was
        diverted between turn entry and kernel launch."""
        if self._pi_steer is not None:
            self._pi_steer.close()
        inbox = PiSteerInbox(
            self.cfg.state_dir / "pi-steer" / turn_id,
            on_delivered=self._on_pi_steer_delivered,
            on_close=self._on_pi_steer_closed,
        ).open()
        self._pi_steer = inbox
        if self._current_reply_channel is not None and not self._current_turn_replied:
            key = self._channel_key(self._current_reply_channel)
            for text, evt, entry_id in self._mid_turn_inbox.get(key, []):
                inbox.push(
                    entry_id,
                    _soul_page_for_joined(self, evt)
                    + self._format_mid_turn_block([text]),
                )
        # Send-now chat corrections injected before the kernel launched.
        for text, evt, entry_id in self._mid_turn_inbox.get(
            chat_inject_module.INJECT_KEY, []
        ):
            inbox.push(
                entry_id,
                _soul_page_for_joined(self, evt)
                + chat_inject_module.format_block([text]),
            )
        return inbox

    def _on_pi_steer_closed(self, inbox: PiSteerInbox) -> None:
        if self._pi_steer is inbox:
            self._pi_steer = None

    def _on_pi_steer_delivered(self, entry_id: str) -> None:
        """Pi confirmed (user ``message_end``) that a steered message
        reached the model. Pop it so the turn-end flush doesn't replay
        it as a new turn; tell the sender it landed."""
        for key, pending in list(self._mid_turn_inbox.items()):
            for idx, (_text, event, eid) in enumerate(pending):
                if eid != entry_id:
                    continue
                del pending[idx]
                if not pending:
                    self._mid_turn_inbox.pop(key, None)
                self._mid_turn_delivered(key, [(_text, event, eid)], "pi-steer")
                return

    # -- retract a queued CLI message ----------------------------------

    def _retract_queued(self, payload: dict) -> tuple[int, dict]:
        """Take back a CLI message that is queued but not yet delivered.

        ``payload["text"]`` is the exact prompt the sender's
        ``alice-client`` sent. Looks in, in order: the mid-turn inbox
        (diverted into the running turn; for pi, its steer file must
        still be unclaimed), then the dispatcher queue / the event the
        consumer holds while waiting for the turn lock (rolled over
        into its own turn). 200 = Alice will never see it, and the
        sender's client gets ``retracted`` + ``done``. 409 = already
        delivered (or unknown): the caller falls back to rewind/edit.
        Runs on the event loop, so it can't interleave with a drain.
        """
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return 400, {"error": "text required"}
        want = text.strip()
        delivered = (409, {"error": "already delivered", "delivered": True})
        for key, pending in list(self._mid_turn_inbox.items()):
            for idx, (t, event, eid) in enumerate(pending):
                if not isinstance(event, CLIEvent) or (t or "").strip() != want:
                    continue
                steer = self._pi_steer
                if steer is not None and steer.has_pending(eid) and not steer.retract(eid):
                    return delivered  # pi's extension already claimed it
                del pending[idx]
                if not pending:
                    self._mid_turn_inbox.pop(key, None)
                store = getattr(self, "_mid_turn_store", None)
                if store is not None:
                    store.remove([eid])
                self._finish_retracted(event, "mid-turn")
                return 200, {"ok": True, "retracted": True, "where": "mid-turn"}
        candidates = list(getattr(self._queue, "_queue", ()))
        waiting = getattr(self, "_consumer_waiting", None)
        if waiting is not None:
            candidates.append(waiting)
        for event in candidates:
            if (
                isinstance(event, CLIEvent)
                and (event.message.text or "").strip() == want
                and not any(e is event for e in self._retracted_events)
            ):
                self._retracted_events.append(event)
                self._finish_retracted(event, "queue")
                return 200, {"ok": True, "retracted": True, "where": "queue"}
        return delivered

    def _take_retracted(self, event: Any) -> bool:
        retracted = getattr(self, "_retracted_events", None) or []
        for i, e in enumerate(retracted):
            if e is event:
                del retracted[i]
                return True
        return False

    def _finish_retracted(self, event: Any, where: str) -> None:
        self.events.emit(
            "mid_turn_inbound_retracted",
            where=where,
            text_chars=len(getattr(event.message, "text", "") or ""),
        )
        cli = getattr(self, "cli_transport", None)
        signal = getattr(cli, "signal_retracted", None)
        if signal is None:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(
                signal(event.message.origin), name="cli-retracted-ack"
            )

    def _mid_turn_delivered(
        self, key: str, entries: list[tuple[str, Any, str]], transport: str
    ) -> None:
        """Shared post-delivery bookkeeping for both drains."""
        note_owner_module.joined(self, (event for _text, event, _eid in entries))
        if (wall := getattr(self, "wall", None)) is not None:
            for _text, event, _eid in entries:
                wall.joined(self, event)
        store = getattr(self, "_mid_turn_store", None)
        for text, event, eid in entries:
            if isinstance(event, chat_inject_module.ChatInject):
                self._chat_inject_delivered(event, eid, text)
        if store is not None:
            for _text, _evt, eid in entries:
                # Keep the record until the turn ends: if the process
                # dies mid-turn the follow-up is still unanswered.
                store.mark(eid, delivered=True)
        self.events.emit(
            "mid_turn_drained",
            channel=key,
            count=len(entries),
            transport=transport,
            entry_ids=[eid for _t, _e, eid in entries],
        )
        # Echo: release the sender's client with a "delivered" ack
        # (CLI: the second alice-client connection is waiting).
        cli = getattr(self, "cli_transport", None)
        cur = self._current_reply_channel
        for _text, event, _eid in entries:
            if (
                cli is not None
                and isinstance(event, CLIEvent)
                # Same connection as the running turn: its ``done``
                # belongs to that turn — don't close it early.
                and not (cur is not None and cur.address == event.message.origin.address)
            ):
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        cli.signal_steered(event.message.origin),
                        name="cli-steered-ack",
                    )
        # Signal: the stitch ack (⏳) becomes 👀 now that Alice has read
        # it — a new reaction from us replaces our old one on that message.
        sig = getattr(self, "signal_transport", None)
        for _text, event, _eid in entries:
            if sig is None or not isinstance(event, SignalEvent):
                continue
            env = event.envelope
            channel = ChannelRef(transport="signal", address=env.source, durable=True)
            target = getattr(self, "_react_target", None)
            if target is not None and target[0] == channel:
                # She has read a newer message: reactions go on that one.
                self._react_target = (channel, env.source, env.timestamp)
                if silent_ack_module.asks(env.body):
                    self._turn_unanswered_ask = True
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(
                    sig.set_message_state(channel, env.timestamp, "received"),
                    name="sig-steered-ack",
                )

    # -- Chat-tab "Send now" (see internal/chat_inject.py) -------------

    def inject_chat_message(self, inj: "chat_inject_module.ChatInject") -> str:
        """Jason tapped Send now on a queued Chat-tab message: put it into
        the running turn through the mid-turn inbox (same drains as a
        Signal follow-up), framed as a correction.

        Returns ``"injected"``, or ``"next-turn"`` when there is no turn to
        inject into (none in flight, a no-conversation turn, the window is
        closed because she already replied) — the surface stays queued and
        runs as its own turn, as if Send now was never tapped — or
        ``"gone"`` when its own turn already claimed it (or Edit did).
        Runs on the event loop, so it can't interleave with a drain.
        """
        kind = getattr(self, "_current_turn_kind", None)
        reason = None
        if getattr(self, "_live_turns", 0) <= 0:
            reason = "no-turn"
        elif kind in chat_inject_module.NO_INJECT_TURN_KINDS:
            reason = f"turn-kind:{kind}"
        elif _knows_private(self):
            # What she writes in such a turn isn't put in the console.
            reason = "private-call"
        elif _conversation_only(self):
            # Someone else's group turn: what the owner typed in private
            # must not land in it.
            reason = "group-turn"
        elif getattr(self, "_others_locked", False) and getattr(getattr(self, "_turn_other", None), "held", False):
            # In somebody else's turn what the owner asks for would be refused.
            reason = "other-person"
        elif getattr(getattr(self, "_turn_whose", None), "free", True) is False and self.home_box.on:
            # What the owner types never joins a turn that isn't his.
            reason = "other-person"
        elif self._current_turn_replied:
            # Same window rule as ``divert_to_mid_turn``.
            steer = getattr(self, "_pi_steer", None)
            if steer is None or not steer.active:
                reason = "replied"
        if reason is not None:
            self.events.emit(
                "chat_inject_fallback", message_at=inj.message_at, reason=reason
            )
            return "next-turn"
        surface_dir = inj.surface.parent
        try:
            from status_site import chat_claim

            won = chat_claim.claim(surface_dir, inj.message_at, chat_claim.DELIVERED)
        except Exception:  # noqa: BLE001
            log.debug("inject: claim failed", exc_info=True)
            won = False
        if not won:
            # Its own turn already started, or Edit took it back.
            self.events.emit("chat_inject_gone", message_at=inj.message_at)
            return "gone"
        if chat_inject_module.others_may_hear(inj):
            self._others_may_hear()
        key = chat_inject_module.INJECT_KEY
        entry_id = uuid.uuid4().hex[:12]
        self._mid_turn_inbox.setdefault(key, []).append((inj.text, inj, entry_id))
        steered = self._push_pi_steer(
            entry_id, inj.text, chat_inject_module.format_block([inj.text]), event=inj
        )
        self.events.emit(
            "mid_turn_inbound_diverted",
            channel=key,
            text_chars=len(inj.text),
            pending=len(self._mid_turn_inbox[key]),
            entry_id=entry_id,
            transport="pi-steer" if steered else "inbox",
            urgent=True,
            turn_kind=kind,
        )
        return "injected"

    def _chat_inject_delivered(
        self, inj: "chat_inject_module.ChatInject", entry_id: str, text: str
    ) -> None:
        """A Send-now message reached the model: retire its surface, clear
        the bubble's Queued tag, and keep a durable record until the turn
        ends (a crash before she answers recovers it as a surface)."""
        chat_inject_module.archive_delivered(inj)
        runner = getattr(self, "turn_runner", None)
        mark = getattr(runner, "mark_chat_read", None)
        if mark is not None:
            with contextlib.suppress(Exception):
                mark(inj.message_at)
        store = getattr(self, "_mid_turn_store", None)
        if store is not None:
            store.add(
                entry_id,
                {
                    "channel": chat_inject_module.INJECT_KEY,
                    "transport": "status-chat",
                    "principal": "Jason",
                    "text": text or "",
                    "ts": time.time(),
                    "delivered": True,
                },
            )
        self.events.emit(
            "chat_inject_delivered", message_at=inj.message_at, entry_id=entry_id
        )

    def _flush_chat_injects(self) -> None:
        """Turn-end (called by both consumers, under the turn lock, before
        the next turn can start). Send-now messages the turn never drained
        fall back to their own queued surface turn; delivered records are
        retired (the turn that saw them completed)."""
        key = chat_inject_module.INJECT_KEY
        pending = self._mid_turn_inbox.pop(key, [])
        steer = getattr(self, "_pi_steer", None)
        late: list[tuple[str, Any, str]] = []
        for text, event, eid in pending:
            if (
                steer is not None
                and steer.has_pending(eid)
                and not steer.retract(eid)
            ):
                late.append((text, event, eid))  # pi claimed it: delivered
                continue
            if isinstance(event, chat_inject_module.ChatInject):
                chat_inject_module.release_claim(event.surface.parent, event.message_at)
        if late:
            self._mid_turn_delivered(key, late, "pi-steer")
        store = getattr(self, "_mid_turn_store", None)
        if store is not None:
            store.remove(
                r["id"] for r in store.load_all()
                if r.get("channel") == key and r.get("id")
            )
        fallback = len(pending) - len(late)
        if fallback:
            self.events.emit(
                "chat_inject_fallback", count=fallback, reason="turn-ended"
            )

    def _flush_mid_turn_inbox(self, channel: "ChannelRef") -> None:
        """Called at turn-end. Any messages still in the mid-turn inbox
        for this channel didn't get drained (tool-less Claude turn, or
        pi finished before its last steering check) — push them back
        into normal circulation so they become the next turn's prompt.

        Also retires this channel's durable records: the turn ended, so
        delivered ones were seen by a completed turn and undelivered
        ones are back on their queue (which journals them itself).

        The original transport events are stashed in the inbox tuples
        for exactly this purpose; each transport knows how to handle
        its own event type via the registry.
        """
        key = self._channel_key(channel)
        pending = self._mid_turn_inbox.pop(key, [])
        store = getattr(self, "_mid_turn_store", None)
        if store is not None:
            store.remove(
                r["id"] for r in store.load_all()
                if r.get("channel") == key and r.get("id")
            )
        if not pending:
            return
        # Signal has its own queue and consumer; the dispatcher has no
        # handler for its events and would throw them away.
        signal_events: list[SignalEvent] = []
        for entry in pending:
            event = entry[1]
            if isinstance(event, SignalEvent):
                signal_events.append(event)
                continue
            try:
                self._queue.put_nowait(event)
            except asyncio.QueueFull:
                log.warning(
                    "mid_turn flush: queue full; dropping message on %s",
                    key,
                )
        if signal_events:
            self.signal_transport.requeue(signal_events)
        self.events.emit(
            "mid_turn_inbox_flushed",
            channel=key,
            message_count=len(pending),
        )

    def _persisted_session_exists(self, session_id: str) -> bool:
        """Does ``session.json``'s id still have a transcript to resume?

        Each harness has its own store, and brings over a session from
        another one's on the next turn (:mod:`kernels.session_import`).
        """
        harness = self._model_config.speaking.harness
        from kernels.session_import import can_resume

        if harness == "pi-mono":
            from kernels.pi.kernel import pi_session_exists

            return pi_session_exists(session_id) or can_resume(
                "pi", session_id, self._skills_cwd
            )
        return session_state.sdk_session_exists(
            self._skills_cwd, session_id
        ) or can_resume("claude-code", session_id, self._skills_cwd)

    def _recover_inbound_journal(self) -> None:
        """Startup: journal leftovers are requests the previous process
        was running or still had queued when it died. Never blocks boot."""
        try:
            if (wall := getattr(self, "wall", None)) is not None:
                wall.clean_journal(self._inbound_journal)
            if (box := getattr(self, "home_box", None)) is not None:
                box.take_from_journal(self._inbound_journal)
            recovered = recover_inbound(
                self._inbound_journal,
                self._append_interrupted_turn,
                emit=self.events.emit,
            )
        except Exception:  # noqa: BLE001
            log.exception("inbound journal recovery failed")
            return
        if not recovered:
            return
        log.info("recovered %d cut-off request(s) from the inbound journal", len(recovered))
        # Overflow records (over the per-restart cap) are summarised in
        # the surface only — not re-logged, not pushed into the prompt.
        self.turn_runner.note_interrupted(
            [r for r in recovered if not r.get("overflow")]
        )
        try:
            write_cut_off_surface(self._surface_watcher.surface_dir, recovered)
        except Exception:  # noqa: BLE001
            log.exception("could not write cut-off-requests surface")

    def _append_interrupted_turn(self, record: dict, reason: str) -> None:
        turn = new_turn(
            sender_number=str(record.get("sender_number") or ""),
            sender_name=str(record.get("sender_name") or ""),
            inbound=str(record.get("text") or ""),
            interrupted=reason,
        )
        ts = inbound_original_ts(record)
        if ts:
            turn.ts = ts
        self.turns.append(turn)

    def _recover_mid_turn_inbox(self) -> None:
        """Startup: leftover durable records mean the previous process
        died mid-turn. Re-queue each as a surface (durable, handled by
        the normal surface turn path)."""
        # Per-turn pi steer dirs from a crashed process are dead weight;
        # their messages live in the durable store, not there.
        import shutil

        shutil.rmtree(self.cfg.state_dir / "pi-steer", ignore_errors=True)
        store = self._mid_turn_store
        if store is None:
            return
        if (box := getattr(self, "home_box", None)) is not None:
            box.take_from_mid_turn(store)
        try:
            n = recover_mid_turn(
                store,
                self._surface_watcher.surface_dir,
                emit=self.events.emit,
            )
        except Exception:  # noqa: BLE001 — never block boot
            log.exception("mid-turn inbox recovery failed")
            return
        if n:
            log.info("recovered %d mid-turn message(s) as surfaces", n)

    # ------------------------------------------------------------------
    # Native Task interception via PreToolUse hook
    #
    # The SDK's ``can_use_tool`` permission callback only fires when
    # the CLI actually sends a permission request, which doesn't
    # happen for built-in tools like Task in the default permission
    # mode. PreToolUse hooks fire on every tool call regardless,
    # which is what we need to intercept Task before it blocks the
    # parent turn for minutes on a synchronous sub-agent run.

    async def _pretooluse_hook(
        self,
        input_data: dict[str, Any],
        tool_use_id: Optional[str],
        context: Any,
    ) -> dict[str, Any]:
        """PreToolUse hook callback — intercepts Task/Agent and
        background Bash.

        Hook input shape (per :class:`PreToolUseHookInput` in the SDK):
        ``{"hook_event_name": "PreToolUse", "tool_name": str,
        "tool_input": dict, "tool_use_id": str, "agent_id": str?}``.

        Return value is a SyncHookJSONOutput dict. We use
        ``hookSpecificOutput.permissionDecision="deny"`` with a
        ``permissionDecisionReason`` that becomes the model-visible
        tool result. Any other tool returns an empty dict (pass-through).
        """
        tool_name = input_data.get("tool_name") or ""
        # Group-chat ACL gate (procedural, not prompt-only): a group turn
        # driven by anyone but the owner may only call send_message.
        # Checked BEFORE Task interception so a denied Agent call never
        # dispatches a background worker as a side effect.
        acl = getattr(self, "_current_group_acl", None)
        if acl is not None and not acl.tool_allowed(
            tool_name, input_data.get("tool_input")
        ):
            acl.denied.append(tool_name)
            with contextlib.suppress(Exception):
                self.events.emit(
                    "signal_group_tool_denied",
                    tool_name=tool_name,
                    group_id=acl.group_id,
                    sender_name=acl.sender_name,
                )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": acl.deny_reason(tool_name),
                }
            }
        refusal = _refuse_exit(self, tool_name, input_data.get("tool_input"))
        wall = getattr(self, "wall", None)
        if not refusal and wall is not None:
            refusal = wall.refuse_tool(tool_name, input_data.get("tool_input"), cwd=input_data.get("cwd"), daemon=self)
        if not refusal:
            refusal = soul_module.refuse_edit(
                self, tool_name, input_data.get("tool_input"), input_data.get("cwd")
            )
        if not refusal:
            refusal = note_owner_module.refuse_widening(
                self, tool_name, input_data.get("tool_input"), input_data.get("cwd")
            )
        tool_input, cwd = input_data.get("tool_input"), input_data.get("cwd")
        if not refusal:
            refusal = other_people_module.refuse_people_file(self, tool_name, tool_input, cwd)
        if not refusal:
            refusal = private_notes_module.check(self, tool_name, tool_input, cwd)
        # What was said in private may be noted, but not put where others see it.
        where = {"cwd": cwd, "mind": getattr(getattr(self, "cfg", None), "mind_dir", "")}
        if not refusal and private_notes_module.knows(self):
            refusal = self._calls.private.refuse(tool_name, tool_input, **where)
        forks = getattr(self, "forks", None)
        if not refusal and getattr(forks, "told_private", False) is True:
            refusal = self._calls.private.refuse_copy(
                tool_name, tool_input, notes=getattr(forks, "told_unnoted", False) is True, **where)
        if not refusal and getattr(self, "_text_talks", None) is not None:
            refusal = self._text_talks.refuse(tool_name, tool_input, **where)
        if not refusal and getattr(self, "_turn_other", None) is not None:
            refusal = self._refuse_for_other(
                tool_name, input_data.get("tool_input"), input_data.get("cwd")
            )
        if refusal:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": refusal,
                }
            }
        privacy = getattr(self, "privacy", None)
        if tool_name == "Bash" and privacy is not None:
            refusal = privacy.refuse_shell((input_data.get("tool_input") or {}).get("command"))
            if refusal:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": refusal,
                    }
                }
        refusal = _as_one_of_two(self, tool_name, input_data.get("tool_input"))
        if refusal:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": refusal,
                }
            }
        if (whose := getattr(self, "_turn_whose", None)) is not None and not whose.free:
            answer = await self._in_their_turn(whose, tool_name, input_data.get("tool_input"))
            if answer is not None:
                return answer
        if tool_name == "Bash" and not input_data.get("agent_id"):
            bash_input = input_data.get("tool_input") or {}
            if bash_input.get("run_in_background") and bash_input.get("command"):
                return await self._take_over_background_bash(
                    bash_input, input_data.get("cwd")
                )
        # Pass through anything that isn't Task. Empty dict = no
        # decision = SDK proceeds normally.
        if tool_name not in ("Task", "Agent"):
            return {}

        # Defensive: never intercept inside a sub-agent context.
        # Sub-agents only get BUILTIN_TOOLS (no Task) so this can't
        # happen today, but the guard keeps us safe if that changes.
        if input_data.get("agent_id"):
            return {}

        tool_input = input_data.get("tool_input") or {}
        # One line: it goes into the headers of notes.
        description = " ".join((tool_input.get("description") or "").split()) or "background task"
        prompt = (tool_input.get("prompt") or "").strip()
        if not prompt:
            log.warning(
                "Task interception: empty prompt; passing through to SDK"
            )
            return {}

        try:
            handle = await self._dispatch_subagent(
                description,
                prompt,
                tool_use_id=tool_use_id or input_data.get("tool_use_id"),
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("Task interception: dispatch failed")
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"Task interception failed to dispatch a "
                        f"background sub-agent: {type(exc).__name__}: "
                        f"{exc}. Try again or do the work inline."
                    ),
                }
            }

        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Task intercepted — sub-agent dispatched as "
                    f"{handle} ({description!r}). It runs in the "
                    f"background; your parent turn is NOT blocked. "
                    f"You'll receive a fresh inbound turn with the "
                    f"result on the originating channel when it "
                    f"finishes. To correct or redirect it mid-flight, "
                    f"call mcp__alice__steer_worker(handle={handle!r}, "
                    f"message=...) — don't kill and redispatch. Wrap up "
                    f"briefly and end this turn — don't wait."
                ),
            }
        }

    async def _in_their_turn(self, whose: home_box_module.Whose, tool: str, given: Any) -> Optional[dict[str, Any]]:
        """A tool call in a turn that isn't the owner's. ``None``: it goes on as in any turn."""
        box, room = self.home_box, self._turn_room
        if room is not None:
            return await room.judge(tool, given)
        if box.on:
            box.told("tool", whose, tool=tool)
            return home_box_module.said("Not done: only words are wanted in this turn.")
        box.compare(whose, tool, given, self)
        return None

    async def _files_to_send(self, paths: list[str]) -> list[str]:
        """What she attaches in a turn that isn't the owner's has to be in the closed room."""
        whose = getattr(self, "_turn_whose", None)
        if whose is None or whose.free or not self._box_on:
            return paths
        if self._turn_room is None:
            raise PermissionError("no file can be sent from this turn")
        return await self.home_box.out_of(self._turn_room, paths)

    async def _room_for_job(self, handle: str, noted: Any) -> Any:
        """A job may do what the turn may that began it, in a room of its own. ``None``: it was begun in one of the owner's, or in nobody's."""
        whose = getattr(self, "_turn_whose", None)
        if whose is None or whose.free or not self.home_box.on:
            return None
        room = await self.home_box.begin(self, whose, handle, job=True, noted=noted)
        if room.turn is None:
            room.over()
            raise RuntimeError("the closed room for it can't be built on this machine at the moment")
        return room

    @property
    def _marked(self) -> dict[str, str]:
        """The environment of what this turn starts: a fork's says that it is one."""
        fork = getattr(self, "_fork", None)
        return {only_informs_module.FORK_ENV: fork.handle} if fork is not None and not fork.talks else {}

    async def _job_of_a_fork_gate(
        self, input_data: dict[str, Any], _tool_use_id: Optional[str], _context: Any
    ) -> dict[str, Any]:
        """PreToolUse hook of a job that a fork started: it reaches nobody either. Its result comes back to her."""
        what = only_informs_module.exit_of(input_data.get("tool_name") or "", input_data.get("tool_input"))
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"Not sent: {what} would reach a person, and only the main session talks to "
                "people. Put what they should hear into your report.",
            }
        } if what else {}

    async def _take_over_background_bash(
        self, tool_input: dict[str, Any], cwd: Optional[str]
    ) -> dict[str, Any]:
        """Run a ``Bash(run_in_background=true)`` command in the daemon so
        it outlives this turn; its end arrives as a turn of its own. See
        :mod:`.internal.bg_command`. Returns the hook output whose reason
        is what the model sees as the tool result."""
        handle = f"bg-{uuid.uuid4().hex[:12]}"
        description = " ".join((tool_input.get("description") or "").split()) or (
            "background command"
        )
        channel = self._current_reply_channel
        may_look_up = getattr(self, "_turn_may_look_up", False)
        may_search = getattr(self, "_turn_may_search", False)
        audience = getattr(self, "_turn_audience", None)
        private, unnoted = private_notes_module.knows(self), private_notes_module.unnoted(self)
        if private:
            # Its end is a turn of its own, when the call may long be careful or over.
            description, may_look_up, may_search = self._calls.private_job, False, False
            audience = soul_module.PUBLIC if audience is not None else None
        asked_by = getattr(getattr(self, "_calls", None), "asker", None)
        noted = note_owner_module.now(self)
        readers = readers_module.with_reader(self._readers(), readers_module.ANYBODY) if private else self._readers()
        principal = self._current_principal_display_name or "?"
        other = getattr(self, "_turn_other", None)
        whose, room = getattr(self, "_turn_whose", None), None
        try:
            room = await self._room_for_job(handle, noted)
            running = await bg_command_module.BackgroundCommand.start(
                tool_input["command"],
                log_path=self.cfg.state_dir / "bg-commands" / f"{handle}.log" if room is None else room.place.out / f"{handle}.log",
                cwd=cwd,
                **({"shell": room.turn.shell} if room is not None else {}),
                timeout=bg_command_module.timeout_seconds(tool_input.get("timeout")),
                **({"env": self._marked} if self._marked else {}),
            )
        except Exception as exc:  # noqa: BLE001
            if room is not None:
                room.over()
            log.exception("background command failed to start")
            reason = (
                f"The daemon could not start this background command: "
                f"{type(exc).__name__}: {exc}. This is an error, not a "
                f"decision by a person."
            )
        else:
            started = time.monotonic()
            self._subagent_meta[handle] = {
                "handle": handle,
                "description": description,
                "principal": principal,
                "started_at": time.time(),
                "steerable": False,
                "by": self._who,
                "whose": whose,
            }
            forks = getattr(self, "forks", None)
            if forks is not None and one_at_a_time_module.what_is_it("Bash", tool_input):
                forks.lock.pass_on(self._who, handle)
            self.events.emit(
                "background_command_start",
                handle=handle,
                pid=running.pid,
                timeout_s=running.timeout,
            )

            ended = BackgroundTaskCompleteEvent(
                handle=handle,
                description=description,
                result_text="",
                is_error=True,
                channel=channel,
                principal_name=principal,
                kind="command",
                may_look_up=may_look_up,
                may_search=may_search,
                asked_by=asked_by,
                audience=audience,
                other=other,
                noted=noted,
                unnoted=unnoted,
                readers=readers,
                from_group=getattr(self, "_turn_group", None),
                looked=getattr(self, "_turn_looked", False),
                whose=whose if self._box_on else None,
            )
            self._open_jobs.began(ended, None if private else tool_input["command"],
                                  output="" if private else str(running.log_path))

            async def _wait() -> None:
                is_error, summary, cut_off = True, "Stopped because the daemon shut down.", False
                try:
                    is_error, summary = await running.wait()
                except asyncio.CancelledError:
                    cut_off = True
                    raise
                finally:
                    if room is not None:
                        room.over()
                    self._subagent_tasks.pop(handle, None)
                    stopped = (self._subagent_meta.pop(handle, None) or {}).get("stopped")
                    if cut_off and stopped:           # by whom it is for, not by the end of the daemon
                        cut_off, summary = False, "Stopped, as they asked."
                    if forks is not None:
                        forks.lock.release(handle)
                    self.events.emit(
                        "background_command_complete",
                        handle=handle,
                        is_error=is_error,
                        cut_off=cut_off,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                    if not cut_off:               # else she hears of it after the restart
                        self._queue.put_nowait(
                            dataclasses.replace(
                                ended,
                                result_text=(
                                    f"{summary} Full output: {running.log_path}\n\n"
                                    f"{running.output_tail()}"
                                ),
                                is_error=is_error,
                            )
                        )
                        self._open_jobs.over([handle])

            self._subagent_tasks[handle] = asyncio.create_task(
                _wait(), name=f"bg-command-{handle}"
            )
            reason = (
                f"The command WAS started, as {handle}; the daemon runs it "
                f"in the background instead of the Bash tool, so this is not "
                f"a failure and nobody declined it. Do not run it again. You "
                f"get a fresh turn with its exit code and output when it "
                f"ends, or when it is stopped after "
                f"{running.timeout / 60:g} minutes. Output so far: "
                f"{running.log_path}. To stop it early: "
                f"{f'kill -- -{running.pid}' if room is None else f'hatch stop-job {handle}'}. End this turn normally; don't wait."
            )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    async def _posttooluse_hook(
        self,
        input_data: dict[str, Any],
        tool_use_id: Optional[str],
        context: Any,
    ) -> dict[str, Any]:
        """Drain the mid-turn inbox for the current channel and inject
        pending user messages as ``additionalContext`` for the next
        LLM round.

        Fires after every tool result. Most of the time the inbox is
        empty and we return ``{}`` (no-op). When there's pending
        inbound (a same-channel message arrived while Alice was
        working), the next round of the model sees a synthesised user
        block describing what showed up.

        Also piggy-backs on every call to mirror CronCreate /
        CronDelete / ScheduleWakeup outcomes into the on-disk schedule
        state so the status-site's Schedules panel sees them (#815).
        The mirror is defensive — exceptions are swallowed inside
        :func:`cron_hook.record_cron_tool_outcome` so a broken sidecar
        can't regress the mid-turn drain or Task interception.

        Stops draining once Alice has replied on the channel for this
        turn (``_current_turn_replied`` set by ``_send_message``).
        Drained-but-too-late messages would land in context that the
        model can't act on; better to let them queue as the next turn
        from the user's POV. (Alice's design call.)
        """
        note_owner_module.stamp_written(self, input_data)
        # Cron sidecar mirror — fire regardless of channel / reply
        # state. Even a wakeup fired from an idle self-tick should
        # update active-crons.json.
        cron_tool_name = input_data.get("tool_name") or ""
        if cron_tool_name in cron_hook_module.CRON_TOOL_NAMES:
            cron_hook_module.record_cron_tool_outcome(
                tool_name=cron_tool_name,
                tool_input=input_data.get("tool_input") or {},
                tool_response=input_data.get("tool_response"),
            )

        blocks: list[str] = []
        forks = getattr(self, "forks", None) if getattr(self, "_fork", None) is None else None
        if forks is not None and self._live_turns > 0:
            # A record, or that a fork has told the same person something.
            if brief := forks.brief(voice=bool(self._turn_voice)):
                blocks.append(brief)
        if self._current_turn_replied:
            return _more_context(blocks)
        # Send-now chat corrections (any in-flight turn, channel or not).
        inject_key = chat_inject_module.INJECT_KEY
        injected = self._mid_turn_inbox.pop(inject_key, [])
        if injected:
            if getattr(self, "_calls", None) is not None:
                self._calls.typed_joined()
            block = _soul_page_for_joined(
                self, *(evt for _text, evt, _eid in injected)
            ) + chat_inject_module.format_block(
                [text for text, _evt, _eid in injected]
            )
            blocks.append(block)
            self.events.emit(
                "mid_turn_context_injected",
                channel=inject_key,
                message_count=len(injected),
                chars=len(block),
            )
            self._mid_turn_delivered(inject_key, injected, "claude-posttooluse")
        if self._current_reply_channel is not None:
            key = self._channel_key(self._current_reply_channel)
            pending = self._mid_turn_inbox.pop(key, [])
            if pending:
                block = _soul_page_for_joined(
                    self, *(evt for _text, evt, _eid in pending)
                ) + self._format_mid_turn_block(
                    [text for text, _evt, _eid in pending]
                )
                blocks.append(block)
                self.events.emit(
                    "mid_turn_context_injected",
                    channel=key,
                    message_count=len(pending),
                    chars=len(block),
                )
                self._mid_turn_delivered(key, pending, "claude-posttooluse")
        return _more_context(blocks)

    # ------------------------------------------------------------------
    # Background-task dispatch (used by _intercept_task above)

    def _worker_model(self) -> Optional[str]:
        """Model for in-process background workers.

        ``speaking.worker_model`` in alice.config.json (an exact id or a
        ``<family>-latest`` alias) when speaking runs on a Claude backend;
        otherwise the speaking model, as before.
        """
        speaking_model = self.turn_runner._model or self.cfg.speaking.get("model")
        wanted = (self.cfg.speaking.get("worker_model") or "").strip()
        if not wanted:
            return speaking_model
        try:
            backend = self._model_config.speaking.backend
        except Exception:  # noqa: BLE001
            return speaking_model
        if backend not in CLAUDE_BACKENDS:
            # Elsewhere a worker model needs its provider spelled out
            # (``openai/gpt-6-luna``); a Claude name left over from
            # another setup would only fail there.
            return wanted if "/" in wanted else speaking_model
        return resolve_model(wanted, backend, where="worker")

    def _close_job_tasks(self) -> None:
        """Close the automatically registered tasks of jobs that are over,
        however they ended (:mod:`alice_forge.job_tasks`). Never raises."""
        worker_state = getattr(self, "_worker_state", None)
        mind_dir = getattr(self.cfg, "mind_dir", None)
        if worker_state is None or mind_dir is None:
            return
        try:
            job_tasks_module.close_ended(
                mind_dir / "inner" / "tasks",
                worker_state.read()["workers"],
                start_log=dispatch_row_module.DISPATCH_LOG,
                stop_log=pathlib.Path(SUBAGENT_STOP_LOG),
            )
        except Exception:  # noqa: BLE001 — bookkeeping only
            log.exception("closing the tasks of ended jobs failed")

    async def _dispatch_subagent(
        self,
        description: str,
        instructions: str,
        *,
        tool_use_id: Optional[str] = None,
    ) -> str:
        """Spawn a sub-agent in an asyncio background task and return
        its handle immediately.

        The sub-agent runs as stock Claude — :data:`BUILTIN_TOOLS` only,
        no MCP servers, no Alice persona, no resume of her session.
        That deliberately walls it off: it can't recursively dispatch,
        can't talk to Signal, can't read her notes (except via Bash /
        Read on shared filesystem). It does the job and reports back.

        The originating reply channel + principal display name are
        captured here so the eventual completion event routes back
        to whoever Alice was talking to when she dispatched. By the
        time the sub-agent finishes, ``_current_reply_channel`` will
        almost certainly point somewhere else (a different turn, or
        nothing at all).

        Returns the ``bg-<short-uuid>`` handle. Same handle appears on
        the :class:`BackgroundTaskCompleteEvent` later, letting Alice
        correlate "this finish → that earlier promise."
        """
        handle = f"bg-{uuid.uuid4().hex[:12]}"
        channel = self._current_reply_channel
        may_look_up = getattr(self, "_turn_may_look_up", False)
        may_search = getattr(self, "_turn_may_search", False)
        audience = getattr(self, "_turn_audience", None)
        private, unnoted = private_notes_module.knows(self), private_notes_module.unnoted(self)
        if private:
            # Its end is a turn of its own, when the call may long be careful or over.
            description, may_look_up, may_search = self._calls.private_job, False, False
            audience = soul_module.PUBLIC if audience is not None else None
        asked_by = getattr(getattr(self, "_calls", None), "asker", None)
        noted = note_owner_module.now(self)
        readers = readers_module.with_reader(self._readers(), readers_module.ANYBODY) if private else self._readers()
        principal = self._current_principal_display_name or "?"
        other = getattr(self, "_turn_other", None)
        started = time.monotonic()
        self.events.emit(
            "background_task_dispatch_request",
            handle=handle,
            description=description,
            principal_name=principal,
            channel_transport=(channel.transport if channel else None),
            channel_address=(channel.address if channel else None),
            instruction_chars=len(instructions),
        )

        # Auto-fix race-window suppression: when the subagent prompt
        # matches the auto-fix worker template, write a
        # ``type: dispatched-in-flight`` gh-state record BEFORE the
        # worker spawns so Thinking's dispatcher scan doesn't surface
        # a duplicate ``attempt-issue-fix`` before the worker pushes a
        # branch. Non-auto-fix dispatches are a no-op. See
        # cortex-memory/research/2026-05-19-dispatched-inflight-speaking-wiring.md
        # and PR #262 (write path).
        whose = getattr(self, "_turn_whose", None)
        room = await self._room_for_job(handle, noted)
        # Texts of that shape set things in motion that are the owner's.
        instructions_of_his = instructions if room is None else ""
        auto_fix_module.record_auto_fix_inflight(instructions_of_his, handle)

        # Issue #789 PR 1: persistent worker-dispatch marker so the
        # memory worker's derive pass can materialise a row in
        # ``workers`` even if the daemon restarts before the sub-agent
        # finishes. Best-effort; a failed write is logged, not raised.
        # ``started_at`` is omitted — the helper fills a UTC now.
        try:
            worker_markers_module.write_dispatch_marker(
                getattr(self.cfg, "mind_dir", None),
                bg_id=handle,
                description=description,
                noted=NoteFields() if private else noted,
            )
        except Exception:  # noqa: BLE001 — never block dispatch on this
            log.exception("worker dispatch marker write failed for %s", handle)
        # Issue #375: also record an SM v2 task entry so the
        # ``inner/tasks/`` state machine has producers wired to real
        # workflows. The intake call cascades draft → selected →
        # building; the completion handler in _dispatch transitions
        # building → done (PR URL) or building → blocked (error).
        auto_fix_task_id = auto_fix_module.record_auto_fix_task_intake(
            instructions_of_his, handle, title=description
        )

        # Design §7.4 / PR #2 punchlist item 8 — write a dispatch-log
        # row at spawn time so the status-site's ``running_now`` source
        # (which joins SM tasks against the start/stop log pair) sees
        # this sub-agent in flight. The in-process ``sub_kernel.run``
        # path bypasses Claude Code's PreToolUse Agent hook (that hook
        # fires on tool calls inside a session, not on the daemon's own
        # SDK invocations), so the row is invisible unless we write it
        # here.
        #
        # Steering: every in-process worker gets a per-handle inbox
        # (:mod:`.internal.bg_inbox`). Speaking posts to it with
        # ``mcp__alice__steer_worker``; the sub-kernel drains it at each
        # tool boundary. The row is ``steerable: true`` with
        # ``steer_kind: "inbox"`` and NO ``session_name`` — readers that
        # key Remote-Control steering on ``session_name`` (status-site
        # /api/steer box, orphan reaper's ``claude agents`` probe) leave
        # it alone. If the inbox can't be opened the worker still runs,
        # just unsteerable.
        steerable = True
        bg_inbox = getattr(self, "_bg_inbox", None)
        try:
            if bg_inbox is None:
                raise RuntimeError("no bg inbox store")
            bg_inbox.open(
                handle,
                description=description,
                principal=principal,
                backend=str(
                    getattr(self.turn_runner._backend, "harness", "")
                    or getattr(self.turn_runner._backend, "backend", "")
                ),
            )
        except Exception:  # noqa: BLE001 — never block dispatch on steering
            log.exception("bg-inbox open failed for %s; unsteerable", handle)
            steerable = False
        if private and tool_use_id:
            private_notes_module.hide_task(self, tool_use_id, description)
        started_wall = time.time()
        subagent_meta = getattr(self, "_subagent_meta", None)
        if subagent_meta is not None:
            subagent_meta[handle] = {
                "handle": handle,
                "description": description,
                "principal": principal,
                "started_at": started_wall,
                "steerable": steerable,
                "by": self._who,
                "other": other.person if other is not None else None,
                "whose": whose,
            }
        worker_state = getattr(self, "_worker_state", None)
        if worker_state is not None:
            worker_state.start(handle, description, started_at=started_wall)
        activity = getattr(self, "_activity", None)
        if activity is not None:
            activity.job_start(handle, description, started_at=started_wall)
        try:
            dispatch_row_module._append_dispatch_row(
                {
                    "ts": time.time(),
                    # The daemon's bg-handle doubles as the primary key
                    # here; readers tolerate missing tool_call_id.
                    "tool_call_id": handle,
                    "task_id": auto_fix_task_id,
                    "session_id": "",
                    "subagent_type": "claude",
                    "description": description,
                    "title": description,
                    "tags": [],
                    "steerable": steerable,
                    "steer_kind": (
                        bg_inbox_module.STEER_KIND if steerable else None
                    ),
                    "session_name": None,
                    "handle": handle,
                    # Ties this job to the task the PreToolUse hook
                    # registers for the same call (alice_forge.job_tasks).
                    "tool_use_id": tool_use_id,
                }
            )
        except Exception:  # noqa: BLE001 — never block dispatch on telemetry
            log.exception(
                "dispatch-log write failed for %s; row omitted", handle
            )

        # Slice-timeline daemon wire-up: emit the started-at stage-run
        # POST so the WoY expanded card's dots advance from grey to
        # running orange. Soft-fail — if the status site is down, we
        # log and keep dispatching. See PR #890 for the write edge and
        # :mod:`alice_speaking.stage_run_client` for the client. Not
        # every dispatch ties to a WoY item: when ``infer_item_slug``
        # returns ``None``, we skip emission entirely (not a bug — the
        # feature is item-scoped and most generic Agent calls aren't).
        stage = stage_run_client_module.infer_stage(description, instructions)
        item_slug = stage_run_client_module.infer_item_slug(
            description, instructions, task_id=auto_fix_task_id
        ) if room is None else None
        started_at_iso = ""
        if item_slug:
            started_at_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            try:
                stage_run_client_module.post_stage_run(
                    item_slug=item_slug,
                    stage=stage,
                    status="running",
                    task_id=handle,
                    started_at=started_at_iso,
                    summary=description[:200],
                )
            except Exception:  # noqa: BLE001 — soft-fail invariant
                log.exception(
                    "stage_run started-at POST crashed for %s (%s/%s)",
                    handle,
                    item_slug,
                    stage,
                )

        # Prepend the structured-report preamble so the sub-agent
        # knows exactly what shape it owes back (self-directed-agents
        # test-to-completion contract, items 1 + 2 + 4). The wrap is
        # idempotent so a caller that already added it (tests,
        # replayed instructions) doesn't double it.
        wrapped_instructions = worker_report_module.wrap_instructions(
            instructions
        )
        marked = self._marked

        journal: list = []
        if worker_state is not None:
            journal.append(
                job_journal_module.JobJournal(
                    handle,
                    worker_state,
                    readable=(
                        functools.partial(activity.journal_line, handle)
                        if activity is not None and not private else None
                    ),
                )
            )

        ended = BackgroundTaskCompleteEvent(
            handle=handle,
            description=description,
            result_text="",
            is_error=True,
            channel=channel,
            principal_name=principal,
            item_slug=item_slug,
            stage=stage,
            started_at=started_at_iso,
            may_look_up=may_look_up,
            may_search=may_search,
            asked_by=asked_by,
            audience=audience,
            other=other,
            noted=noted,
            unnoted=unnoted,
            readers=readers,
            from_group=getattr(self, "_turn_group", None),
            looked=getattr(self, "_turn_looked", False),
            whose=whose if self._box_on else None,
        )
        open_jobs = getattr(self, "_open_jobs", None)
        if open_jobs is not None:
            open_jobs.began(ended, None if private else instructions)

        async def _run_subagent() -> None:
            result_text = ""
            is_error = False
            cancelled = False
            heartbeat_task: Optional[asyncio.Task] = None
            try:
                # Build a fresh kernel — same backend as Alice (so
                # auth env is shared) but with no resume, no MCP,
                # and no persona system prompt.
                sub_kernel = (room.kernel if room is not None else make_kernel)(
                    self.turn_runner._backend,
                    self.events,
                    correlation_id=handle,
                    silent=True,
                    short_cap=4000,
                )
                # Steering injection. PiKernel has no Python hook
                # surface — it gets a per-handle PiSteerInbox that the
                # steer-inbox.js extension drains between LLM calls;
                # steer_worker forwards posts into it. Every other
                # kernel gets a PostToolUse hook that drains the
                # handle's inbox into ``additionalContext``.
                sub_hooks: Optional[dict] = None
                if steerable:
                    if hasattr(sub_kernel, "attach_steer"):
                        sub_kernel.attach_steer(self._open_bg_pi_steer(handle))
                    else:
                        sub_hooks = {
                            "PreToolUse": [HookMatcher(matcher=None, hooks=[self._job_gate(handle)])],
                            "PostToolUse": [
                                HookMatcher(
                                    matcher=None,
                                    hooks=[self._make_bg_steer_hook(handle, noted)],
                                )
                            ]
                        }
                    heartbeat_task = asyncio.create_task(
                        self._bg_heartbeat_loop(handle),
                        name=f"bg-heartbeat-{handle}",
                    )
                if other is not None and (self._others_locked or not hasattr(sub_kernel, "attach_steer")):
                    # A job may do no more than the turn that started it. (On pi a
                    # hook needs the tool bridge: not just for the log.)
                    sub_hooks = {
                        **(sub_hooks or {}),
                        "PreToolUse": [*(sub_hooks or {}).get("PreToolUse", ()),
                                       HookMatcher(matcher=None, hooks=[self._make_other_gate(other)])],
                    }
                if marked:
                    sub_hooks = {
                        **(sub_hooks or {}),
                        "PreToolUse": [*(sub_hooks or {}).get("PreToolUse", ()),
                                       HookMatcher(matcher=None, hooks=[self._job_of_a_fork_gate])],
                    }
                if room is not None:
                    sub_hooks = {
                        **(sub_hooks or {}),
                        "PreToolUse": [*(sub_hooks or {}).get("PreToolUse", ()),
                                       HookMatcher(matcher=None, hooks=[room.job_hook])],
                    }
                if unnoted:
                    sub_hooks = {
                        **(sub_hooks or {}),
                        "PreToolUse": [*(sub_hooks or {}).get("PreToolUse", ()),
                                       HookMatcher(matcher=None, hooks=[private_notes_module.job_gate(self)])],
                    }
                wall = getattr(self, "wall", None)
                if wall is not None and wall.mode != wall_module.OFF and (not steerable or hasattr(sub_kernel, "attach_steer")):
                    # No job reaches anybody outside, on no harness (on Claude Code it has this gate already).
                    sub_hooks = {
                        **(sub_hooks or {}),
                        "PreToolUse": [*(sub_hooks or {}).get("PreToolUse", ()),
                                       HookMatcher(matcher=None, hooks=[self._job_gate(handle)])],
                    }
                sub_spec = KernelSpec(
                    model=self._worker_model(),
                    allowed_tools=list(BUILTIN_TOOLS),
                    mcp_servers={},
                    cwd=self.turn_runner._skills_cwd or self.cfg.work_dir,
                    add_dirs=(
                        [self.turn_runner._mind_dir]
                        if self.turn_runner._mind_dir is not None
                        else None
                    ),
                    resume=None,
                    thinking="medium",
                    append_system_prompt=None,
                    hooks=sub_hooks,
                    **({"env": marked} if marked else {}),
                )
                result = await sub_kernel.run(
                    (room.notice if room is not None else "") + wrapped_instructions, sub_spec, handlers=journal
                )
                result_text = (result.text or "").strip()
                is_error = bool(result.is_error or result.error)
                on_pi = getattr(self.turn_runner._backend, "harness", "") == "pi-mono"
                problem = classify_plan_error(result.error) if is_error and on_pi else None
                if problem is not None:
                    result_text = f"{result_text}\n\n{problem.message()}".strip()
            except asyncio.CancelledError:
                # Drain or shutdown cancelled us — propagate.
                cancelled = True
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception(
                    "background subagent %s crashed", handle
                )
                result_text = (
                    f"Sub-agent crashed: {type(exc).__name__}: {exc}"
                )
                is_error = True
            finally:
                if room is not None:
                    room.over()
                if cancelled and (self._subagent_meta.get(handle) or {}).get("stopped"):
                    # By whom it is for, not by the end of the daemon.
                    cancelled, is_error, result_text = False, True, "Stopped, as they asked."
                self._subagent_tasks.pop(handle, None)
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                if activity is not None:
                    activity.job_end(handle)
                undelivered = self._close_bg_steering(handle) if steerable else []
                if worker_state is not None:
                    worker_state.finish(
                        handle,
                        outcome=(
                            worker_state_module.OUTCOME_CUT_OFF if cancelled
                            else worker_state_module.OUTCOME_FAILED if is_error
                            else worker_state_module.OUTCOME_DONE
                        ),
                        result_text=result_text,
                        description=description,
                        started_at=started_wall,
                    )
                if undelivered:
                    # Posted after the worker's last tool boundary — it
                    # never saw them. Tell Speaking up front (prepended
                    # so the trailing REQUIRED-REPORT block stays last).
                    result_text = (
                        f"[steering] {len(undelivered)} steer message(s) "
                        f"arrived after this worker's last tool call and "
                        f"were NOT delivered: "
                        + " | ".join(
                            str(m.get("text") or "")[:300] for m in undelivered
                        )
                        + "\n\n"
                        + (result_text or "")
                    )
                # Design §1.2 / PR #2 — write a stop-log row so the
                # status-site's ``running_now`` sees this subagent close
                # out. Writing it here (not in a hook) because the SDK
                # sub-kernel path doesn't fire Claude Code's
                # SubagentStop hook — that hook fires on Agent tool
                # calls inside a session, not on the daemon's own
                # kernel invocations.
                try:
                    import fcntl as _fcntl
                    import pathlib as _pathlib

                    _stop_log = _pathlib.Path(SUBAGENT_STOP_LOG)
                    _stop_log.parent.mkdir(parents=True, exist_ok=True)
                    with _stop_log.open("a", encoding="utf-8") as f:
                        _fcntl.flock(f.fileno(), _fcntl.LOCK_EX)
                        try:
                            import json as _json

                            f.write(
                                _json.dumps(
                                    {
                                        "ts": time.time(),
                                        "event": "subagent_stop",
                                        "tool_call_id": handle,
                                        "task_id": auto_fix_task_id,
                                        "session_id": "",
                                        "duration_ms": int(
                                            (time.monotonic() - started) * 1000
                                        ),
                                        "exit_status": (
                                            "cut_off" if cancelled else "error" if is_error else "ok"
                                        ),
                                        "reaped_reason": None,
                                        "handle": handle,
                                    }
                                )
                                + "\n"
                            )
                        finally:
                            _fcntl.flock(f.fileno(), _fcntl.LOCK_UN)
                except Exception:  # noqa: BLE001 — never block completion
                    log.exception(
                        "stop-log write failed for %s; row omitted", handle
                    )

                self._close_job_tasks()

                # Push completion event onto the dispatcher queue. Only the
                # end of the daemon cancels a worker: then its file stays,
                # and she hears of it after the restart (``_open_jobs``).
                try:
                    if not cancelled:
                        self._queue.put_nowait(
                            dataclasses.replace(ended, result_text=result_text, is_error=is_error, looked=ended.looked or self._job_looked(handle))
                        )
                        if open_jobs is not None:
                            open_jobs.over([handle])
                except asyncio.QueueFull:
                    log.warning(
                        "queue full pushing completion for %s; "
                        "result lost",
                        handle,
                    )
                self.events.emit(
                    "background_task_dispatch_complete",
                    handle=handle,
                    description=description,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    is_error=is_error,
                    cut_off=cancelled,
                    result_chars=len(result_text or ""),
                )

        task = asyncio.create_task(
            _run_subagent(), name=f"bg-subagent-{handle}"
        )
        self._subagent_tasks[handle] = task
        return handle

    # ------------------------------------------------------------------
    # Background-worker steering (mcp__alice__steer_worker / list_workers)

    def _job_gate(self, handle: str) -> Any:
        return functools.update_wrapper(functools.partial(self._job_pretooluse_hook, handle=handle), self._job_pretooluse_hook)

    async def _job_pretooluse_hook(self, input_data: dict[str, Any], _tool_use_id: Optional[str], _context: Any, *, handle: str = "") -> dict[str, Any]:
        """A job may not move a note further out either, nor change who may do what, nor reach anybody outside."""
        wall = getattr(self, "wall", None)
        why = (wall.refuse_tool(input_data.get("tool_name") or "", input_data.get("tool_input"), cwd=input_data.get("cwd"), job=True,
                               handle=handle) if wall is not None else ""
               ) or note_owner_module.refuse_widening(
            self, input_data.get("tool_name") or "", input_data.get("tool_input"), input_data.get("cwd")
        ) or other_people_module.refuse_people_file(
            self, input_data.get("tool_name") or "", input_data.get("tool_input"), input_data.get("cwd")
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why,
            }
        } if why else {}

    def _make_bg_steer_hook(self, handle: str, noted: Any = note_owner_module.NOBODY_KNOWS):
        """PostToolUse hook for one sub-kernel: drain ``handle``'s inbox
        and inject it as ``additionalContext`` for the next LLM round.
        Mirrors :meth:`_posttooluse_hook`'s Jason-follow-up drain.
        A note the job writes as a file is stamped with ``noted``."""

        async def _hook(
            input_data: dict[str, Any],
            tool_use_id: Optional[str],
            context: Any,
        ) -> dict[str, Any]:
            note_owner_module.stamp_written(self, input_data, noted)
            store = self._bg_inbox
            store.heartbeat(handle)
            pending = store.drain(handle)
            if not pending:
                return {}
            principal = str(
                (self._subagent_meta.get(handle) or {}).get("principal") or ""
            )
            block = bg_inbox_module.format_steer_block(
                [str(m.get("text") or "") for m in pending], principal=principal
            )
            self.events.emit(
                "bg_steer_injected",
                handle=handle,
                message_count=len(pending),
                chars=len(block),
                transport="claude-posttooluse",
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": block,
                }
            }

        return _hook

    def _make_other_gate(self, other: other_people_module.OtherPerson):
        """PreToolUse hook of a job that was started in somebody else's turn."""

        async def _hook(
            input_data: dict[str, Any], tool_use_id: Optional[str], context: Any
        ) -> dict[str, Any]:
            refusal = self._refuse_for_other(
                input_data.get("tool_name") or "",
                input_data.get("tool_input"),
                input_data.get("cwd"),
                other=other,
            )
            if not refusal:
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": refusal,
                }
            }

        return _hook

    @property
    def _box_on(self) -> bool:
        box = getattr(self, "home_box", None)
        return box is not None and box.on

    def _theirs(self, handle: str) -> bool:
        """May this turn know of that job? In a turn for somebody else only
        the ones they started, once that is switched on. The same in the closed room:
        what is said to a job of the owner's would be done with his rights."""
        whose = getattr(self, "_turn_whose", None)
        if whose is not None and not whose.free and self._box_on:
            theirs = (self._subagent_meta.get(handle) or {}).get("whose")
            return isinstance(theirs, home_box_module.Whose) and not theirs.free and bool(whose.person) and theirs.person == whose.person
        other = getattr(self, "_turn_other", None)
        if other is None or not other.held or not getattr(self, "_others_locked", False):
            return True
        return (self._subagent_meta.get(handle) or {}).get("other") == other.person

    def _open_bg_pi_steer(self, handle: str) -> PiSteerInbox:
        """Per-worker pi steer inbox (pi sub-kernels only)."""

        def _delivered(entry_id: str) -> None:
            self.events.emit(
                "bg_steer_injected",
                handle=handle,
                message_count=1,
                entry_id=entry_id,
                transport="pi-steer",
            )

        inbox = PiSteerInbox(
            self.cfg.state_dir / "pi-steer" / handle, on_delivered=_delivered
        ).open()
        self._bg_pi_steers[handle] = inbox
        return inbox

    def _forward_bg_pi_steer(self, handle: str) -> None:
        """Move anything queued in the bg inbox into the worker's pi steer
        inbox (the JS extension picks it up between LLM calls)."""
        inbox = self._bg_pi_steers.get(handle)
        if inbox is None or not inbox.active:
            return
        principal = str(
            (self._subagent_meta.get(handle) or {}).get("principal") or ""
        )
        for msg in self._bg_inbox.drain(handle):
            text = bg_inbox_module.format_steer_block(
                [str(msg.get("text") or "")], principal=principal
            )
            if not inbox.push(str(msg.get("id") or uuid.uuid4().hex[:12]), text):
                log.warning("pi steer push failed for %s", handle)

    async def _bg_heartbeat_loop(self, handle: str, interval: float = 60.0) -> None:
        """Keep the inbox heartbeat fresh while the worker runs, so the
        orphan reaper can tell a live long-running worker from one whose
        daemon died. Tool calls also touch it; this covers long Bash."""
        while True:
            await asyncio.sleep(interval)
            self._bg_inbox.heartbeat(handle)

    def _close_bg_steering(self, handle: str) -> list[dict]:
        """Finish ``handle``'s inbox; return messages it never saw."""
        undelivered: list[dict] = []
        pi_inbox = self._bg_pi_steers.pop(handle, None)
        if pi_inbox is not None:
            pushed_texts = dict(pi_inbox._pending)  # id → text
            for entry_id in pi_inbox.close():
                undelivered.append({"id": entry_id, "text": pushed_texts.get(entry_id, "")})
        try:
            undelivered.extend(self._bg_inbox.close(handle))
        except Exception:  # noqa: BLE001 — never block completion
            log.exception("bg-inbox close failed for %s", handle)
        self._subagent_meta.pop(handle, None)
        if undelivered:
            self.events.emit(
                "bg_steer_undelivered", handle=handle, message_count=len(undelivered)
            )
        return undelivered

    async def _steer_worker(self, handle: str, message: str) -> dict[str, Any]:
        """Backing for ``mcp__alice__steer_worker``. Returns ``{ok, ...}``
        or ``{ok: False, error}``."""
        handle = (handle or "").strip()
        if not (message or "").strip():
            return {"ok": False, "error": "empty message"}
        task = self._subagent_tasks.get(handle)
        fork = self.forks.running if getattr(self, "forks", None) is not None else None
        if not self._theirs(handle) or (fork is None or fork.handle != handle) and (task is None or task.done()):
            status = None
            try:
                status = self._bg_inbox.status(handle) if self._theirs(handle) else None
            except ValueError:
                status = None
            if status:
                return {
                    "ok": False,
                    "error": f"worker {handle} already finished (status: "
                    f"{'finished' if status == 'running' else status}); "
                    "it can no longer be steered — dispatch a new worker "
                    "if more work is needed",
                }
            return {
                "ok": False,
                "error": f"unknown worker handle {handle!r} — call "
                "list_workers for running handles",
            }
        meta = self._subagent_meta.get(handle) or {}
        if not meta.get("steerable", False):
            return {
                "ok": False,
                "error": f"worker {handle} has no steering inbox (inbox "
                "open failed at dispatch); kill + redispatch is the only option",
            }
        res = self._bg_inbox.post(handle, message, sender="speaking")
        if not res.get("ok"):
            return res
        if handle in self._bg_pi_steers:
            self._forward_bg_pi_steer(handle)
        worker_state = getattr(self, "_worker_state", None)
        if worker_state is not None:
            worker_state.steer(handle)
        if (open_jobs := getattr(self, "_open_jobs", None)) is not None:
            open_jobs.told(handle, message)
        self.events.emit(
            "bg_steer_posted",
            handle=handle,
            message_id=res.get("id"),
            chars=len(message),
        )
        return {
            "ok": True,
            "handle": handle,
            "message_id": res.get("id"),
            "note": "queued; the worker sees it after its next tool call",
        }

    def _recover_cut_off_jobs(self) -> None:
        """Startup: jobs that ended with the last daemon. Their books are closed, and she is told."""
        try:
            jobs = self._open_jobs.left()
            for job in jobs:
                self._close_books_of(job)
            said = {str(w["handle"]): str((w.get("progress") or [{}])[-1].get("text") or "")
                    for w in self._worker_state.read()["workers"]}
            for event in self._open_jobs.news(jobs, said):
                self._queue.put_nowait(event)
            if jobs:
                self.events.emit("background_jobs_cut_off", handles=[j.event.handle for j in jobs])
        except Exception:  # noqa: BLE001 — never keeps her from starting
            log.exception("jobs that the restart cut off can't be told")

    def _close_books_of(self, job: open_jobs_module.Job) -> None:
        """What the turn with a result does for a job that has one."""
        event, why = job.event, "a restart cut it off"
        if event.kind == "command":
            return
        try:
            auto_fix_module.record_auto_fix_task_complete(event.handle, why, is_error=True)
            worker_markers_module.write_done_marker(
                self.cfg.mind_dir, bg_id=event.handle, outcome="cut_off", error=why,
                noted=NoteFields() if job.brief is None else event.noted,
            )
            if event.item_slug and event.stage:
                stage_run_client_module.post_stage_run(
                    item_slug=event.item_slug, stage=event.stage, status="failed", task_id=event.handle,
                    started_at=event.started_at, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), summary=why,
                )
        except Exception:  # noqa: BLE001
            log.exception("closing the books of %s failed", event.handle)

    def _list_workers(self) -> list[dict[str, Any]]:
        """Backing for ``mcp__alice__list_workers``: running bg workers."""
        now = time.time()
        out: list[dict[str, Any]] = []
        running = [h for h, task in list(self._subagent_tasks.items()) if not task.done()]
        fork = self.forks.running if getattr(self, "forks", None) is not None else None
        if fork is not None and fork.handle != self._who:
            running.append(fork.handle)
        for handle in filter(self._theirs, running):
            meta = self._subagent_meta.get(handle) or {}
            started = float(meta.get("started_at") or now)
            out.append(
                {
                    "handle": handle,
                    "description": meta.get("description", ""),
                    "age_seconds": int(now - started),
                    "steerable": bool(meta.get("steerable", False)),
                    "pending_steers": self._bg_inbox.pending_count(handle),
                }
            )
        out.sort(key=lambda r: -r["age_seconds"])
        return out

    # ------------------------------------------------------------------
    # send_message router (closure given to tools.messaging)

    async def _send_message(
        self,
        recipient: ResolvedRecipient,
        text: str,
        attachments: Optional[list[str]] = None,
    ) -> str:
        """Dispatch send_message to the right transport and track did-send.
        Returns a remark for Alice, usually ``""``.

        Two recipient modes:

        - ``recipient == SELF_RECIPIENT`` — Alice asked to reply on the
          inbound channel. We use ``self._current_reply_channel`` directly
          and dispatch via the transport that owns it.
        - a :class:`ChannelRef` — an explicit channel resolved by the
          messaging tool (via the address book or a raw E.164 number).
          Routed through the transport identified by ``channel.transport``.

        Quiet-hours policy (signal + discord): replies to inbound turns
        and emergencies bypass the queue — the user is waiting on an
        answer. Surface-triggered sends (Alice's own thoughts) honor
        quiet hours and route through :class:`QuietQueue`. Attachments
        always bypass — the queue stores text-only payloads and dropping
        attachments there would silently ditch media.

        CLI sends never queue: the user is at a terminal waiting; quiet
        hours don't apply.
        """
        if getattr(self, "_fork", None) is not None:
            to = self._current_reply_channel if recipient == SELF_RECIPIENT else recipient
            if refused := _from_a_fork(self, "a message", self.forks.who(to) if isinstance(to, ChannelRef) else "",
                                       text + "".join(f"\n(with the file {a})" for a in attachments or [])):
                raise refused
        calls = getattr(self, "_calls", None)
        if calls is not None and calls.minutes.writing is not None:
            await calls.minutes.send(self, recipient, text, attachments)
            return ""
        if recipient == SELF_RECIPIENT:
            channel = self._current_reply_channel
            if channel is None:
                raise RuntimeError(
                    "send_message(recipient='self') has no inbound channel "
                    "to reply on (only valid during a signal/cli/discord/gmail/"
                    "emergency turn)"
                )
        else:
            assert isinstance(recipient, ChannelRef)
            channel = recipient

        # Group-chat ACL: a conversation-only group turn may only post to
        # its own group (never a member's DM, never anyone else).
        acl = getattr(self, "_current_group_acl", None)
        if acl is not None and not acl.recipient_allowed(
            is_self=recipient == SELF_RECIPIENT,
            transport=channel.transport,
            address=channel.address,
        ):
            with contextlib.suppress(Exception):
                self.events.emit(
                    "signal_group_send_denied",
                    group_id=acl.group_id,
                    recipient=f"{channel.transport}:{channel.address}",
                )
            raise PermissionError(
                "group-chat turn from a conversation-only member: send_message may "
                "only reply to this group (recipient='self')"
            )
        if acl is not None and not acl.send_allowed(attachments):
            raise PermissionError(signal_group_module.ATTACHMENT_REFUSAL)

        forks = getattr(self, "forks", None)
        line = _about_to_say(self, forks.who(channel), text) if forks is not None else None
        try:
            remark = await SpeakingDaemon._deliver(self, recipient, channel, text, attachments)
        except BaseException:
            if line is not None:
                forks.said.drop(line)
            raise
        if line is not None and getattr(self, "_fork", None) is None:
            forks.main_told(line.to, line.text)
        return remark

    async def _deliver(
        self,
        recipient: ResolvedRecipient,
        channel: ChannelRef,
        text: str,
        attachments: Optional[list[str]],
    ) -> str:
        """The rest of :meth:`_send_message`, once she may write there."""
        # CLI deliverability is now decided at write time inside
        # CLITransport.send: if the address book's CLI channel (uid)
        # has any live connection, the send broadcasts to all of them;
        # otherwise the transport logs and drops. The previous
        # pre-flight `durable=False` reject was too aggressive — it
        # blocked surface- and emergency-driven sends to "owner" even
        # when a TUI session was actively connected and addressable.

        emergency = getattr(self, "_emergency_bypass", False)
        # Bypass triggers: emergency-flavored turn, or we're inside an
        # inbound conversational turn whose user is waiting, or we'd have
        # to drop attachments to queue. CLI + viewer-chat are
        # always-bypass (operator is at a UI waiting).
        bypass_quiet = (
            channel.transport in ("cli", "a2a", "viewer-chat", "modern-mud")
            or emergency
            or self._current_turn_kind
            in ("signal", "discord", "gmail", "cli", "a2a", "viewer-chat", "modern-mud", text_talk_module.KIND)
            or bool(attachments)
        )
        # To somebody who has just hung up: they are awake, and it is nowhere else.
        calls = getattr(self, "_calls", None)
        after_call = calls.after_call(channel.transport, channel.address) if calls is not None else None
        bypass_quiet = bypass_quiet or (after_call is not None and after_call.awake)

        # Presence-aware suppression (slice-presence-aware-notifs).
        # Status-chat surfaces drop an in-app chat message regardless
        # of what happens here; the Signal ping is the redundant arm
        # when Jason is sitting on the status-site tab. Only suppress
        # when: current turn is a status-chat surface AND outbound is
        # Signal AND the browser tab heartbeated within its window.
        # Emergency / non-status-chat / non-signal are never
        # suppressed. The presence check fails open — any error means
        # "send normally." See docs/designs/slice-presence-aware-notifs.md.
        if (
            not emergency
            and after_call is None
            and channel.transport == "signal"
            and self._current_turn_is_status_chat
        ):
            # Lazy import keeps the module-load graph small; the
            # presence module is stdlib-only.
            from .infra import presence as _presence_mod

            # The presence module uses stdlib ``urllib.request`` under
            # the hood (one blocking syscall with a 1 s cap). Run it
            # on the default thread executor so a hung status-site
            # container can't stall the whole event loop — the daemon
            # would otherwise freeze every other turn + watcher for
            # up to ``DEFAULT_TIMEOUT_S`` per status-chat reply
            # (review finding #1, max-effort pass).
            reading = await asyncio.to_thread(_presence_mod.check_focused)
            if reading.focused:
                self.events.emit(
                    "signal_suppressed_presence",
                    recipient=channel.address,
                    text_len=len(text),
                    focused_within_s=reading.focused_within_s,
                )
                log.info(
                    "suppressed-signal-ping: status-chat reply, "
                    "status-site tab focused %.1fs ago",
                    reading.focused_within_s or 0.0,
                )
                # Treat as a successful user reply — the chat tab
                # already shows Alice's text. Skip the Signal RPC but
                # still flip the did-send / replied flags so the turn
                # doesn't fire a ``missed_reply`` event.
                self._turn_last_outbound = text
                self._turn_did_send = True
                self._current_turn_replied = True
                return ""
            if reading.error:
                # Fail-open path. Emit so we can see if presence is
                # flaky in production.
                self.events.emit(
                    "signal_suppress_check_failed",
                    recipient=channel.address,
                    reason=reading.error,
                )

        # Live drafts (CLI/WS only): tell the streaming client this text
        # is the final form of the draft it's been rendering. Sent
        # before the usual chunks; a no-op for every other channel.
        # Attachments ride that ``reply`` event (CLI/WS have no other
        # file path — the outbox drops them for those transports).
        await _finalize_draft(self, channel, text, attachments)
        async with self.face.speaking():
            remark = await self._dispatch_outbound(
                channel,
                text,
                attachments,
                emergency=emergency,
                bypass_quiet=bypass_quiet,
            )
        if after_call is not None:
            after_call.sent = True
        self._turn_last_outbound = text
        self._turn_did_send = True
        # Drain-stopper for mid-turn injection. Once the user-visible
        # reply has landed, further mid-turn injections would surface
        # context the model can't act on (conversation has rolled).
        # Producers stop diverting and the PostToolUse hook stops
        # draining once this flips. Reset to False on turn entry.
        self._current_turn_replied = True

        peer_inbox = getattr(self, "_current_a2a_peer_inbox", None)
        if (
            recipient == SELF_RECIPIENT
            and channel.transport == "a2a"
            and peer_inbox is not None
            and text.lstrip().startswith("STATUS ")
        ):
            self._deliver_status_to_peer_inbox(peer_inbox, text)
        return remark or ""

    async def _react(self, emoji: str) -> None:
        """The ``react`` tool: react to the Signal message this turn is
        answering. There is no recipient to choose, so a group member's
        turn can't reach outside its group."""
        if refused := _from_a_fork(self, "a reaction"):
            raise refused
        target = self._react_target
        if target is None or self.signal_transport is None:
            raise RuntimeError("react only works while answering a Signal message")
        channel, author, timestamp = target
        if not timestamp:
            raise RuntimeError("this turn was started by a reaction; there is no message to react to")
        # Set even if the send fails: she chose this emoji over a 👍.
        self._turn_reacted_ts = timestamp
        ok = await self.signal_transport.react(
            channel, timestamp, emoji, target_author=author
        )
        self.events.emit("signal_react", channel=channel.address, emoji=emoji, ok=ok)
        if not ok:
            raise RuntimeError("Signal didn't accept the reaction")
        self._turn_unanswered_ask = False

    def _deliver_status_to_peer_inbox(self, inbox: ChannelRef, text: str) -> None:
        """Also deliver a STATUS reply to a scoped peer's A2A inbox.

        Scoped peers (bazzite-alice) read their inbox, never the request
        task's stream, so a task-only STATUS looks like silence to them.
        Runs in the background: the client POST waits for the peer's own
        turn, which may itself be waiting on this request task to close.
        """

        async def _run() -> None:
            try:
                await self._dispatch_outbound(
                    inbox, text, bypass_quiet=True, cleared="the same reply was just checked"
                )
                self.events.emit(
                    "a2a_status_to_peer_inbox", recipient=inbox.address, text_len=len(text)
                )
            except Exception as exc:  # noqa: BLE001 — never crash the daemon
                log.exception("a2a STATUS delivery to %s failed", inbox.address)
                self.events.emit(
                    "a2a_status_to_peer_inbox",
                    recipient=inbox.address,
                    text_len=len(text),
                    error=f"{type(exc).__name__}: {exc}",
                )

        task = asyncio.create_task(_run(), name="a2a-status-peer-inbox")
        tasks = getattr(self, "_peer_inbox_tasks", None)
        if tasks is not None:
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    # ------------------------------------------------------------------
    # Unified outbound dispatch — Phase 6a of plan 01 lifted the
    # routing + quiet-queue + send-event code into
    # :class:`OutboxRouter`. Daemon-side helpers are thin facades
    # that pass the daemon's per-turn principal-display-name through.

    async def _dispatch_outbound(
        self,
        channel: ChannelRef,
        text: str,
        attachments: Optional[list[str]] = None,
        *,
        turn_id: Optional[str] = None,
        emergency: bool = False,
        bypass_quiet: bool = False,
        cleared: Optional[str] = None,
    ) -> str:
        return await self.outbox.dispatch(
            channel,
            text,
            attachments,
            turn_id=turn_id,
            emergency=emergency,
            bypass_quiet=bypass_quiet,
            principal_display_name=self._current_principal_display_name,
            cleared=cleared,
        )

    def _job_looked(self, handle: str) -> bool:
        """Has this job, which is over, looked into something private?"""
        jobs = getattr(getattr(self, "wall", None), "jobs_that_looked", set())
        looked = handle in jobs
        jobs.discard(handle)
        return looked

    async def _send_privacy_notice(self, text: str) -> list[int]:
        """To the owner's own Signal chat, whatever the hour. Plain code only:
        it isn't checked, and nothing of it is logged."""
        owner_id = signal_group_module.owner_principal_id(
            self.address_book, self._personae.user.name
        )
        owner = self.address_book.lookup_by_id(owner_id) if owner_id else None
        channel = owner.channel_for("signal") if owner is not None else None
        if channel is None or self.signal_transport is None:
            raise RuntimeError("nobody to send the privacy notice to on Signal")
        # Whoever was speaking when it was stopped: this one is for the owner.
        with wall_module.speaking_as(wall_module.ADMIN):
            return await self.signal_transport.send_notice(channel.address, text)

    def _sender_name_for(self, recipient: str) -> str:
        return self.address_book.display_name_for("signal", recipient)

    # ------------------------------------------------------------------
    # Kernel invocation + bootstrap preamble + compaction execution
    # all live in their own modules now (Phase 6c of plan 01):
    #
    #   - ``_run_turn`` / ``_compose_prompt`` / ``_build_spec`` /
    #     ``_build_handlers`` → :class:`TurnRunner`
    #     (see ``self.turn_runner``).
    #   - ``_prime_bootstrap_preamble`` → :meth:`TurnRunner.prime_bootstrap_preamble`
    #     (the daemon facade above delegates).
    #   - Compaction execution → :class:`CompactionTrigger.run`
    #     (see ``self.compaction``).


async def _finalize_draft(
    daemon: Any,
    channel: ChannelRef,
    text: str,
    attachments: Optional[list[str]] = None,
) -> None:
    """Emit the live-draft ``reply`` event iff ``channel`` is the current
    turn's draft channel (CLI/WS only). Never raises — drafts must never
    block or alter a send.

    ``attachments`` (staged paths from ``send_message``) are copied to
    ``<outbox>/chat/`` first — the staged copies are deleted as soon as
    the send returns, before a client could read them."""
    try:
        runner = getattr(daemon, "turn_runner", None)
        streamer = getattr(runner, "draft_streamer", None)
        if streamer is None or streamer.closed:
            return
        sc = streamer.channel
        if sc.transport != channel.transport or sc.address != channel.address:
            return
        described = None
        if attachments:
            described = await asyncio.to_thread(
                persist_reply_attachments,
                list(attachments),
                tools_module.messaging.DEFAULT_OUTBOX_DIR / "chat",
            )
        await streamer.finalize(text, attachments=described)
    except Exception:  # noqa: BLE001
        log.exception("draft finalize failed")


async def _amain() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = config_module.load()
    # Hemisphere enable gate (model.yml speaking.enabled). Default True;
    # operators flip it via the alice-console Config tab. When False,
    # log one line and exit cleanly — s6-overlay will interpret this
    # as a self-chosen stop and respect it until the next restart.
    # Resolved via :mod:`core.config.model`, which handles the missing-
    # file and missing-field defaults consistently with the frontend's
    # "missing == true" contract.
    if _speaking_disabled(cfg):
        log.info(
            "speaking disabled via model.yml (speaking.enabled: false); "
            "exiting 0 — flip the toggle in alice-console Config tab and "
            "restart alice-speaking to re-enable."
        )
        return
    log.info("speaking alice starting (model=%s)", cfg.speaking.get("model"))
    daemon = SpeakingDaemon(cfg)
    await daemon.run()


def _speaking_disabled(cfg: Config) -> bool:
    """Return True iff model.yml's ``speaking.enabled`` is explicitly false.

    Resolved through :mod:`core.config.model` so a bare ``enabled:
    false`` in model.yml is honored even when the rest of the file is
    empty. Any read/parse error logs a warning and falls through to
    "enabled" — a misconfigured file shouldn't silently take speaking
    offline.
    """
    try:
        from core.config.model import load as load_model_config

        mind_dir = pathlib.Path(cfg.mind_dir)
        spec = load_model_config(mind_dir).speaking
        return spec.enabled is False
    except Exception as exc:  # pragma: no cover — defensive
        log.warning(
            "could not evaluate model.yml speaking.enabled; assuming "
            "enabled=True (%s)",
            exc,
        )
        return False


def main() -> None:
    own_commands.add_to_path()
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
