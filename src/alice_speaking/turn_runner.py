"""Per-turn orchestration: SDK invocation + bootstrap preamble + retry.

Plan 01 Phase 6c finishing pass extracts the kernel-call machinery
out of ``SpeakingDaemon`` so the daemon's body reads as lifecycle
orchestration only.

What this owns:

- Session identity (``session_id``) — Layer 1 of the context
  persistence design. The daemon proxies ``session_id`` through to
  this runner so callers like :class:`CompactionTrigger.run`
  (reaching via ``ctx``) write through transparently.
- One-shot bootstrap preamble (``_pending_preamble``) — Layer 2.
  Primed by :meth:`prime_bootstrap_preamble` when no warm session
  is available; consumed by :meth:`compose_prompt` on the next
  turn and cleared.
- The ``run_turn`` method itself: build kernel spec + handlers,
  call :class:`AnthropicKernel`, recover from a Layer-1 resume failure
  by clearing ``session_id`` + priming Layer 2 + retrying once.

What it borrows (callables, not mutated):

- ``turn_did_send_getter`` — read whether the in-flight turn has
  called ``send_message`` yet (the daemon's ``_send_message``
  flips that flag from False to True). Used to emit
  ``missed_reply`` / ``silent_turn`` events.
- ``current_reply_channel_getter`` — the per-turn reply channel
  the handlers set on entry. Threaded into
  :class:`CLITraceHandler` so the CLI trace events fire on the
  right connection.

What it doesn't touch:

- ``_turn_last_outbound`` / ``_current_*`` per-turn state stays on
  the daemon — set by handlers in ``_dispatch`` and read by
  ``_send_message``. Phase 6c keeps that boundary intact rather
  than threading getters/setters everywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import subprocess
from typing import Any, Awaitable, Callable, Optional

from core import send_log
from core.config.model import BackendSpec
from core.kernel import KernelResult, KernelSpec, NullHandler, SystemEvent, ThinkingLevel, TurnSummary, make_kernel
from core.sdk_compat import (
    looks_like_missing_session as _looks_like_missing_session,
)
from core.turn_failure import reason_of
from kernels.pi.kernel import pi_session_to_resume
from kernels.pi.plan_errors import classify as classify_plan_error

from .domain import session_state
from .domain.turn_log import TurnLog, describe_interruption
from .call_answer import CallAnswer
from .call_private import Quiet
from .infra.config import Config
from .infra.events import EventLogger
from .internal.activity import ActivityTracker
from .pipeline import compaction as compaction_module
from .pipeline.handlers import (
    CLITraceHandler,
    CompactionArmer,
    SessionHandler,
    TurnLifecycleHandler,
)
from .pipeline.drafts import TRACE_TRANSPORTS, DraftStreamer, draft_channel_for
from .retrieval import CueContext, CueQuery, build_cue_context
from .retrieval.note_search import index_path
from status_site.chat_status import (
    ChatStatusWriter,
    begin_thread_turn,
    end_thread_turn,
    forget_open_turns,
)
from status_site.chat_trace import ChatTraceWriter
from .silent_ack import reply_was_attempted
from .soul import Audience, SoulPrompter
from .transports import ChannelRef

#: Pseudo-transport of the status-chat trace sidecar streamer.
STATUS_TRACE_TRANSPORT = "status-chat-trace"
# Set in Speaking's own kernel env (never a worker's); status_site.cli
# reads it to decide reply vs status. Keep in sync with
# ``status_site.cli.SPEAKING_TURN_ENV``.
SPEAKING_TURN_ENV = "ALICE_SPEAKING_TURN"


def status_chat_trace_enabled(cfg: Any) -> bool:
    """``speaking.status_chat_trace`` in alice.config.json — strictly
    ``true``, default off. Status-chat surfaces are the owner's Chat tab;
    enable it only on a deployment whose console belongs to the owner."""
    try:
        return cfg.speaking.get("status_chat_trace") is True
    except Exception:  # noqa: BLE001
        return False


log = logging.getLogger(__name__)


# Same as the design doc: 5 verbatim turns bridge the gap between
# the compaction-summary cutoff and "now".
SUMMARY_TAIL_TURNS = 5


# Hard ceiling on a single speaking turn (one full agent loop, all its
# internal tool calls, until the SDK ResultMessage). The whole turn runs
# under the daemon's single ``_turn_lock`` — so if the embedded SDK stream
# wedges (e.g. a crashed ``claude`` CLI subprocess: "Stream closed at
# sendRequest"), an unbounded turn holds that lock forever and every
# subsequent client on every transport hangs with no reply. A finite cap
# turns that silent outage into a bounded timeout the kernel reports
# cleanly (is_error result + "timeout" event), releasing the lock.
# Generous: real Opus reasoning + multi-tool conversational turns run a
# few minutes; 20 min is far above any legitimate single turn yet short
# enough to self-heal. Override per-deployment with
# ``speaking.turn_max_seconds`` in alice.config.json (0 = unbounded, the
# old behaviour).
DEFAULT_TURN_MAX_SECONDS = 1200

# Pi (local-model) speaking turns: a generous hard ceiling — a local
# Qwen turn that views/edits images legitimately runs well past 20 min —
# paired with an inactivity watchdog that catches the real failure mode
# (a wedged tool or backend: no pi event at all). Dec 18 2026: one
# blocking manga-ui ComfyUI call held Bazzite Alice's turn for 1.5h+
# while every later message queued behind it. Config (alice.config.json
# ``speaking``): ``turn_max_seconds``, ``turn_stall_seconds``,
# ``turn_tool_stall_seconds`` (0 disables the respective guard).
DEFAULT_PI_TURN_MAX_SECONDS = 3600
DEFAULT_PI_TURN_STALL_SECONDS = 600
# Longer than the MCP bridge's own per-call budget (600 s,
# ``ALICE_PI_MCP_CALL_TIMEOUT_MS``) so a slow MCP call fails with its
# own error first and the model can react; tool progress resets it.
DEFAULT_PI_TURN_TOOL_STALL_SECONDS = 720

#: On a call: how long an interrupted turn may take to end by itself.
INTERRUPT_TIMEOUT_S = 2.0

#: Default thinking level for every user-facing Speaking turn.
DEFAULT_TURN_THINKING: ThinkingLevel = "medium"


def thinking_for_voice_mode(voice_mode: Optional[str]) -> ThinkingLevel:
    """Thinking level for one turn, from the console's open-mic voice mode.

    ``voice_mode`` is the structured per-turn field alice-console sends
    with a turn from one of <alice-chat>'s hands-free modes. Those modes
    are spoken back-and-forth, so time-to-first-word matters more than
    deliberation:

    * ``"conversation"`` / ``"table"`` / ``"call"`` (a Signal call) → ``"off"``
      (no extended thinking)
    * ``"text"`` (a text conversation, :mod:`.text_talk`) → ``"off"`` too: somebody waits
    * ``"fireside"`` → ``"low"``

    Anything else — ``None`` (typed chat, push-to-talk, Signal, every
    other transport) or an unknown value — keeps
    :data:`DEFAULT_TURN_THINKING`. Hard-coded on purpose: no config knob.
    """
    if voice_mode in ("conversation", "table", "call", "text"):
        return "off"
    if voice_mode == "fireside":
        return "low"
    return DEFAULT_TURN_THINKING


#: Appended to the persona prompt. The Claude CLI words every rejection
#: it makes on its own (e.g. a tool call in flight while a timed-out turn
#: is being shut down) as if a person had declined, and those results stay
#: in the resumed transcript.
AUTOMATIC_REJECTION_NOTE = (
    "Nobody approves or declines your tool calls: this session runs without "
    "a permission prompt. If a tool result says \"The user doesn't want to "
    "take this action right now\" (or similar), the harness produced it "
    "automatically, usually because a turn was being shut down. It is not a "
    "decision by a person. Carry on with the current request, and retry the "
    "call if you still need it."
)


#: Sent to the user when the watchdog / hard ceiling stops a turn.
TURN_STALLED_NOTICE = (
    "Sorry, I got stuck ({detail}) and stopped that turn so I can keep "
    "answering. Ask again (or ask for a smaller step) and I'll pick it back up."
)


# MCP bridge watchdog — Component 1 (Component 2 = send_message idempotency
# guard, shipped in PR #513). The in-process MCP server <-> claude CLI
# subprocess bridge drops intermittently after long healthy stretches; the
# kernel surfaces this as either:
#
# 1. A legacy "Stream closed" error in ``result.error`` or as an exception
#    raised from ``kernel.run`` (the original 2026-04 .. 2026-06 shape).
# 2. A per-tool ``is_error=True`` result with content
#    ``"The tool call was interrupted before a result was received."``
#    on individual MCP tool calls, while ``kernel.run`` itself returns
#    normally with the overall turn marked successful (the shape the
#    Claude Agent SDK has been emitting since ~2026-11; see
#    ``cortex-memory/research/2026-04-26-mcp-transport-flake.md`` update
#    for 2026-11-20, which documented the shape change and the vanished
#    auto-recovery).
#
# For shape (1) we fire the sentinel inline at the exception/result-error
# site (unchanged from PR #523). For shape (2) we install a dedicated
# kernel handler (:class:`BridgeInterruptHandler`) that observes
# ``on_tool_result`` and sets a per-turn flag; :meth:`TurnRunner.run_turn`
# fires the sentinel post-hoc after the kernel returns, so the recycle
# happens at a safe turn boundary rather than mid-stream.
#
# The reload-requested sentinel is the proven recovery path (s6
# alice-reload-watcher picks it up and recycles the speaking process); we
# write it directly via the filesystem rather than via the MCP tool because
# the bridge is precisely what's broken at the moment of detection.
_WATCHDOG_SENTINEL_PATH = pathlib.Path("/state/worker/reload-requested")
# Substrings that identify a dead MCP bridge in a stringified error /
# tool-result-content. ``_WATCHDOG_BRIDGE_DOWN_MARKER`` is kept as an
# alias for the legacy marker so callers / tests that reach into it
# keep working.
_WATCHDOG_BRIDGE_DOWN_MARKERS: tuple[str, ...] = (
    # Legacy pre-2026-11 shape (PR #523 original marker).
    "Stream closed",
    # Modern (2026-11+) per-tool-result shape from the Claude Agent SDK.
    # Match on the stable prefix — the suffix text ("It may or may not
    # have completed on the server …") has drifted across SDK versions.
    "tool call was interrupted before a result was received",
)
_WATCHDOG_BRIDGE_DOWN_MARKER = _WATCHDOG_BRIDGE_DOWN_MARKERS[0]


def _is_bridge_down_text(text: object) -> bool:
    """True iff ``text`` (stringified) contains any bridge-down marker.

    Defensive against non-string content (tool-result content can arrive
    as a list of blocks, a dict, or ``None`` depending on the kernel /
    SDK version). ``str()`` coerces; any coercion failure falls back
    to ``repr`` and keeps scanning.
    """
    if text is None:
        return False
    try:
        haystack = text if isinstance(text, str) else str(text)
    except Exception:  # noqa: BLE001 — never raise from the watchdog
        try:
            haystack = repr(text)
        except Exception:  # noqa: BLE001
            return False
    return any(marker in haystack for marker in _WATCHDOG_BRIDGE_DOWN_MARKERS)


def _write_watchdog_sentinel(reason: str) -> None:
    """Drop a hot-reload sentinel so alice-reload-watcher recycles us.

    Bypasses the MCP tool path because the MCP bridge is what's broken
    when this fires. Best-effort: any error is swallowed so the watchdog
    cannot itself raise into the turn loop.
    """
    try:
        head = subprocess.check_output(
            ["git", "-C", "/home/alice/alice", "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
    except Exception:  # noqa: BLE001 — never block the turn loop
        head = "unknown"
    payload = {"type": "hot", "git_head": head, "reason": reason}
    try:
        _WATCHDOG_SENTINEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        _WATCHDOG_SENTINEL_PATH.write_text(json.dumps(payload))
    except Exception as exc:  # noqa: BLE001 — never block the turn loop
        log.warning("watchdog: sentinel write failed (%s)", exc)



# Builtin Anthropic tools the kernel always allows. MCP-supplied
# tools (Alice's send_message, resolve_surface, etc.) get appended
# at spec-build time.
BUILTIN_TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch"]
SEARCH_NOTES_TOOL = "mcp__alice__search_notes"


# Pre-turn hygiene visibility (Option A per thinking's 2026-07-22
# pre-turn-branch-checkout design + Speaking's 2026-08-06 hold-and-route
# hygiene recommendation). We log Speaking's own git state at the start
# of every turn so drift (stash pile-up, branch that never lands,
# untracked cruft) is observable. This is deliberately NON-destructive:
# no reset, no branch switch, no stash — the destructive B-variant is
# deferred pending Jason review after we've watched drift metrics land
# for a few days.
#
# ``parents[2]`` resolves this module's file
# (``src/alice_speaking/turn_runner.py``) to the alice-runtime repo
# root. If Speaking is ever pip-installed elsewhere the resolution
# still yields *some* path; the subprocess calls fail gracefully
# (rule: never raise from _log_pre_turn_hygiene).
REPO_PATH = pathlib.Path(__file__).resolve().parents[2]
_HYGIENE_STASH_WARN_THRESHOLD = 20
_HYGIENE_UNPUSHED_BRANCH_WARN_THRESHOLD = 5


class TurnRunner:
    """Owns session identity + bootstrap preamble + the kernel call.

    Constructed once in :class:`SpeakingDaemon.__init__`. The daemon
    proxies ``session_id`` through to this object so handlers and
    the compaction trigger keep their existing ``ctx.session_id``
    access unchanged.
    """

    def __init__(
        self,
        *,
        cfg: Config,
        events: EventLogger,
        turns: TurnLog,
        mcp_servers: dict,
        custom_tool_names: list[str],
        session_path: Any,
        summary_path: Any,
        compaction: compaction_module.CompactionTrigger,
        cli_transport: Any = None,
        # Borrowed callables — see module docstring.
        turn_did_send_getter: Callable[[], bool],
        may_stay_silent_getter: Callable[[], bool] = lambda: False,
        current_reply_channel_getter: Callable[[], Optional[ChannelRef]],
        # Resolve a transport name (e.g. "cli", "viewer-chat") to its
        # live transport instance. Used by the lifecycle handler so it
        # can push events to whichever streaming transport carried the
        # active turn. Optional — when ``None`` the lifecycle handler
        # is skipped.
        transport_for: Optional[Callable[[str], Any]] = None,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        backend: Optional[BackendSpec] = None,
        pi_send_message: Optional[Callable[[dict], Awaitable[dict]]] = None,
        skills_cwd: Optional[pathlib.Path] = None,
        mind_dir: Optional[pathlib.Path] = None,
        hooks: Optional[dict] = None,
        chat_status_dir: Optional[pathlib.Path] = None,
        pi_steer_factory: Optional[Callable[[str], Any]] = None,
        turn_aborted_notifier: Optional[Callable[[str], Awaitable[Any]]] = None,
        activity: Optional[ActivityTracker] = None,
    ) -> None:
        self._cfg = cfg
        # Live status line: every turn's tool calls move its text.
        self._activity = activity
        # Sends a short notice on the current turn's reply channel when
        # the pi watchdog / hard ceiling stopped the turn. Daemon
        # supplied (``_send_message(SELF_RECIPIENT, text)``).
        self._turn_aborted_notifier = turn_aborted_notifier
        # turn_id → opened :class:`kernels.pi.steer.PiSteerInbox`. Daemon
        # supplied; registers the inbox as the mid-turn drain target.
        self._pi_steer_factory = pi_steer_factory
        self._events = events
        self._turns = turns
        self._mcp_servers = mcp_servers
        self._custom_tool_names = custom_tool_names
        self._session_path = session_path
        self._summary_path = summary_path
        self._compaction = compaction
        self._cli_transport = cli_transport
        self._turn_did_send_getter = turn_did_send_getter
        self._may_stay_silent_getter = may_stay_silent_getter
        # True when the last turn sent nothing on purpose: it ran to a clean
        # end, never tried to send, and may stay silent (a Signal turn that
        # leaves no question unanswered; ``_dispatch.handle_signal`` then
        # answers with a 👍).
        self.last_silence_deliberate: bool = False
        self._current_reply_channel_getter = current_reply_channel_getter
        self._transport_for = transport_for
        # Live reply drafts (CLI/WS turns only). Set per turn by
        # :meth:`_begin_drafts`; the daemon's ``_send_message`` calls
        # ``draft_streamer.finalize`` and the CLI/WS dispatchers close
        # it once the turn (incl. the final-text fallback) is over.
        self.draft_streamer: Optional[DraftStreamer] = None
        # Set by ``handle_cli`` for the duration of one turn when the CLI
        # client asked for a thinking/tool trace (owner console opt-in).
        # Honoured only on TRACE_TRANSPORTS; see pipeline/drafts.py.
        self.trace_requested = False
        # Plan 05 Phase 3: persona system-prompt fragment, rendered
        # once by the daemon factory and threaded into every kernel
        # call via KernelSpec.append_system_prompt. None keeps today's
        # behaviour (no system prompt injected).
        self._system_prompt = system_prompt
        # Soul pages (``speaking.soul_pages``, off by default).
        self.soul = SoulPrompter(cfg, mind_dir or cfg.mind_dir)
        # Plan 06 Phase 3: model picked by the daemon factory from
        # mind/config/model.yml (or alice.config.json fallback).
        # ``None`` falls back to cfg.speaking["model"] inside
        # ``_build_spec`` for callers that haven't migrated yet.
        self._model = model
        # Plan-pi Phase B: backend spec used to construct the
        # kernel via the factory. ``None`` resolves from
        # mind/config/model.yml so callers do not silently pin the
        # harness/backend to subscription.
        if backend is None:
            from core.config.model import load as load_model_config

            backend = load_model_config(mind_dir or cfg.mind_dir).speaking
        self._backend = backend
        self._pi_send_message = pi_send_message
        # Plan-pi Phase C: kernel cwd points at the rendered skills
        # dir so the SDK auto-loader / pi discovery sees the
        # filtered, strict-YAML, Jinja-rendered SKILL.md files.
        # ``None`` falls back to cfg.work_dir (legacy single-skills
        # behavior).
        self._skills_cwd = skills_cwd
        # ``add_dirs`` keeps the mind reachable for skill bodies
        # that reference absolute paths or that the agent may need
        # to read for general operation.
        self._mind_dir = mind_dir
        # PreToolUse / PostToolUse / etc. hooks. alice_speaking uses
        # a PreToolUse matcher on ``Task|Agent`` to intercept the
        # SDK's built-in sub-agent tool and detach work into asyncio
        # background tasks instead of blocking the parent turn.
        self._hooks = hooks
        # Chat-tab working-status (#656). ``chat_status_dir`` is where
        # ``.chat-status.jsonl`` lives; ``chat_status`` is set by
        # :meth:`begin_chat_status` only for the duration of a
        # chat-origin turn, so other turns never write status rows.
        self._chat_status_dir = chat_status_dir
        if chat_status_dir is not None:
            forget_open_turns(chat_status_dir)
        self.chat_status: Optional[ChatStatusWriter] = None
        # Owner thinking/tool trace for status-chat turns (the console's
        # statussite mode has no CLI socket to stream it on): set by
        # :meth:`begin_chat_status` only when ``speaking.status_chat_trace``
        # is on; :meth:`_begin_drafts` then drives a trace-mode
        # DraftStreamer into the ``.chat-trace.jsonl`` sidecar.
        self.chat_trace: Optional[ChatTraceWriter] = None
        self.session_id: Optional[str] = None
        # ``(session id, its last entry)`` after the last turn. Claude Code
        # writes its file a moment later. ``None``: the file has to tell.
        self.last_entry: Optional[tuple[str, str]] = None
        self._pending_preamble: Optional[str] = None
        # Cut-off requests the NEXT real turn should be told about (one
        # shot): turns the stall watchdog / ceiling stopped, and inbound
        # requests a restart killed or left queued (recovered from the
        # inbound journal at startup). See :meth:`note_interrupted`.
        self._pending_interruptions: list[dict[str, Any]] = []
        # ``"stalled"`` / ``"timeout"`` when the last real turn was cut
        # off by the pi watchdog / hard ceiling, else ``None``. Read by
        # ``_dispatch`` to tag the turn-log entry.
        self.last_interrupted: Optional[str] = None
        #: Did the last turn come to its own end?
        self.clean_end = True
        #: Why it didn't, if it ended without an exception (:mod:`core.turn_failure`), and whether something
        #: had been sent in it by then.
        self.failure: Optional[str] = None
        self.failed_after_reply = False
        # Most recent cue-runner packet (verbatim text injected at the
        # top of the turn's prompt). Reset to ``None`` at the start of
        # each non-silent turn and set after :meth:`_build_cue_packet`
        # returns a non-empty packet. ``_dispatch`` reads this to attach
        # the vault context to the turn_log entry. Stays ``None`` for
        # silent turns and for turns the cue runner skipped.
        self.last_vault_context: Optional[str] = None
        # Structured form of the same retrieval: one dict per candidate
        # that made the final top-N cut, with ``slug`` / ``title`` /
        # ``score`` / ``matched_lines`` / ``why_relevant``. ``_dispatch``
        # persists this alongside ``last_vault_context`` so the per-turn
        # log captures *what* was retrieved, not just the rendered text.
        self.last_vault_candidates: Optional[list[dict]] = None
        # Structured tool calls the kernel made during the most recent
        # turn. Populated by :class:`ToolCaptureHandler` (installed in
        # :meth:`_build_handlers`) which records every ``on_tool_use``
        # callback the kernel fans out — including the MCP
        # ``send_message`` tool on the subscription backend. ``_dispatch``
        # reads this off the runner (mirroring ``last_vault_*``) to
        # persist structured tool calls in the per-turn log, and the
        # correctness-eval harness reads it to tell a real tool call from
        # a reply that merely *claims* one. ``_tool_capture`` is the live
        # accumulator the handler appends to; its identity is stable
        # (we ``.clear()`` rather than reassign) so handlers rebuilt on a
        # session-resume retry keep writing to the same list.
        self._tool_capture: list[dict] = []
        self.last_tool_calls: Optional[list[dict]] = None
        # Per-turn flag set by :class:`BridgeInterruptHandler` when any
        # MCP tool call in the turn comes back with an ``is_error=True``
        # tool-result whose content contains a bridge-down marker (today
        # that's "The tool call was interrupted before a result was
        # received"). ``run_turn`` reads this at the end of the kernel
        # loop and fires the reload sentinel if set — recycle happens at
        # a safe turn boundary, not mid-stream. Identity stable across
        # resumes (cleared, not reassigned) so a re-handler-built retry
        # keeps writing to the same flag container.
        self._bridge_interrupt: list[str] = []
        # The running turn's answer on the phone, else ``None``.
        self._on_call: Optional[CallAnswer] = None

    @property
    def _private(self) -> bool:
        """The turn is for somebody alone with her, on the phone or in a text conversation, or is
        about what was said there: no words of it in logs or status."""
        return getattr(getattr(self, "_on_call", None), "wordless", False)

    @property
    def chat_status_dir(self) -> Optional[pathlib.Path]:
        """Where the status site keeps its chat logs and sidecars."""
        return self._chat_status_dir

    # ------------------------------------------------------------------
    # Chat-tab working-status (#656)

    def begin_chat_status(self, turn_id: str, message_at: str = "") -> None:
        if self._chat_status_dir is None:
            return
        self.chat_status = ChatStatusWriter(self._chat_status_dir, turn_id)
        self.chat_status.turn_start()
        self.chat_trace = None
        if status_chat_trace_enabled(getattr(self, "_cfg", None)):
            self.chat_trace = ChatTraceWriter(self._chat_status_dir, turn_id, message_at)
            self.chat_trace.begin()

    def mark_chat_queued(self, message_at: str) -> None:
        """A Chat-tab message arrived while a turn is running: its bubble
        shows "Queued" until the turn that loads it writes ``read``."""
        if self._chat_status_dir is None or not message_at:
            return
        ChatStatusWriter(self._chat_status_dir, "queued").queued(message_at)

    def mark_chat_read(self, message_at: str) -> None:
        """A queued Chat-tab message reached the running turn mid-turn
        (Send now): its bubble stops reading "Queued"."""
        if self._chat_status_dir is None or not message_at:
            return
        ChatStatusWriter(self._chat_status_dir, "injected").read(message_at)

    def begin_thread_turn(self, thread: str, message_at: str, *, by_voice: bool = False) -> None:
        """Somebody else's console thread: note which message this answers."""
        if self._chat_status_dir is not None and message_at:
            begin_thread_turn(self._chat_status_dir, thread, message_at, by_voice=by_voice)

    def end_thread_turn(self, thread: str) -> None:
        if self._chat_status_dir is not None:
            end_thread_turn(self._chat_status_dir, thread)

    def end_chat_status(self, error: Optional[str] = None) -> None:
        if self.chat_status is not None:
            self.chat_status.turn_end(error)
            self.chat_status = None
        if getattr(self, "chat_trace", None) is not None:
            self.chat_trace.end(error)
            self.chat_trace = None

    # ------------------------------------------------------------------
    # Bootstrap preamble (Layer 2)

    def prime_bootstrap_preamble(self) -> None:
        """When we have no warm session, prime the next turn with a
        turn_log-derived preamble (+ compaction summary if present).

        Three cases this covers:

        - Daemon start with no ``session.json`` — bootstrap from
          turn_log.
        - ``session.json`` pointed at a stale SDK session — same
          bootstrap.
        - Just rolled the session after compaction — inject summary
          + tail. (The caller also clears ``session_id`` before
          priming.)

        Empty preamble means "first boot, no turn history" — start
        fresh, no preamble.
        """
        if self.session_id is not None:
            return
        summary = compaction_module.read_summary_if_any(self._summary_path)
        if summary:
            tail = self._turns.tail(SUMMARY_TAIL_TURNS)
            self._pending_preamble = compaction_module.build_summary_preamble(
                summary, tail
            )
            self._events.emit(
                "context_bootstrap",
                source="summary",
                tail_len=len(tail),
            )
            log.info("primed bootstrap preamble from context summary")
            return

        bootstrap_turns = int(self._cfg.speaking.get("context_bootstrap_turns", 20))
        tail = self._turns.tail(bootstrap_turns)
        preamble = compaction_module.build_bootstrap_preamble(tail)
        if preamble:
            self._pending_preamble = preamble
            self._events.emit(
                "context_bootstrap",
                source="turn_log",
                tail_len=len(tail),
            )
            log.info("primed bootstrap preamble from turn_log (%d turns)", len(tail))

    def compose_prompt(self, prompt: str) -> str:
        """Prepend the one-shot bootstrap preamble if one is pending."""
        if not self._pending_preamble:
            return prompt
        composed = f"{self._pending_preamble}\n\n{prompt}"
        self._pending_preamble = None
        return composed

    def _with_soul_page(
        self, prompt: str, audience: Optional[Audience], *, silent: bool
    ) -> str:
        """``prompt`` after the audience's soul page, when that isn't already
        the one in force in this session."""
        block = self.soul.begin(audience, session_id=self.session_id, silent=silent)
        if not block:
            return prompt
        # Names the page only, so a log reader can check who got which.
        self._events.emit("soul_page", page=block.split("]", 1)[0].lstrip("["))
        return f"{block}\n\n{prompt}"

    # ------------------------------------------------------------------
    # Cut-off requests

    def note_interrupted(self, records: list[dict[str, Any]]) -> None:
        """Queue cut-off requests for the next real turn's prompt.

        Each record: ``sender_name``, ``text``, ``reason`` (a
        :attr:`Turn.interrupted` value), optional ``ts``.
        """
        self._pending_interruptions.extend(r for r in records if r.get("text"))

    def _take_interruption_notice(self) -> str:
        if not self._pending_interruptions:
            return ""
        records, self._pending_interruptions = self._pending_interruptions, []
        lines = [
            "[Cut-off requests] These requests were cut off before you "
            "finished them:"
        ]
        for r in records:
            text = " ".join(str(r.get("text") or "").split())
            if len(text) > 600:
                text = text[:599].rstrip() + "…"
            who = r.get("sender_name") or "someone"
            lines.append(
                f"- from {who} ({describe_interruption(r.get('reason'))}) — "
                f"this request was cut off: {text}"
            )
        lines.append(
            "Pick them back up if they are still unanswered; skip any you "
            "have already handled."
        )
        self._events.emit("interruption_notice", count=len(records))
        return "\n".join(lines)

    def _append_to_preamble(self, block: str) -> None:
        if block:
            self._pending_preamble = (
                f"{self._pending_preamble}\n\n{block}"
                if self._pending_preamble
                else block
            )

    # ------------------------------------------------------------------
    # Pi session resume

    async def _prepare_pi_session(self, *, silent: bool) -> None:
        """Resume the real pi session when it is on disk; otherwise
        start fresh with the turn_log preamble.

        An id from another harness (the model was switched) is copied
        first, and the conversation goes on under the copy's id.

        Pi persists every turn's transcript under ``--session-dir`` and
        ``resume=<id>`` replays it (see :mod:`kernels.pi.kernel`), so a
        live session needs no preamble — rebuilding one every turn just
        duplicated history. When the id is missing (cold start,
        compaction roll) or stale (transcript purged), drop it and fall
        back to the bootstrap preamble. A rejected id (pi exits with "No
        session found") is caught by the Layer 1 retry in
        :meth:`run_turn`.
        """
        sid = self.session_id
        found = sid and await pi_session_to_resume(
            sid,
            cwd=self._skills_cwd or self._cfg.work_dir,
            model=self._backend.model,
            emit=self._events.emit,
        )
        if found:
            if found != sid:
                sid = self.session_id = found
                with contextlib.suppress(OSError):
                    session_state.write(self._session_path, sid)
            if not silent:
                # A preamble primed at daemon start is redundant now.
                self._pending_preamble = None
                self._events.emit("pi_session_resume", session_id=sid)
            return
        if sid:
            self._events.emit("pi_session_stale", session_id=sid)
            log.warning("pi session %s has no transcript on disk; starting fresh", sid)
            self.session_id = None
            session_state.clear(self._session_path)
        if not silent:
            self._prime_pi_mono_preamble()

    def _prime_pi_mono_preamble(self) -> None:
        """Build the preamble from the turn_log tail for a pi-mono turn
        that starts a FRESH pi session (no resumable transcript — see
        :meth:`_prepare_pi_session`). Pi falls back to ``--no-session``
        when its session dir is unwritable, in which case every turn is
        fresh and this runs every turn.

        Policy (mirrors :meth:`prime_bootstrap_preamble` but without the
        ``session_id is None`` early return):

        * If a compaction summary exists, use summary + tail (same as
          the post-compaction bootstrap path).
        * Otherwise use the turn_log tail alone.
        * Empty turn_log → no preamble (first turn of a fresh deploy).

        Tail length is governed by ``speaking.pi_mono_preamble_turns``
        (default 10, hot-reloadable). Stays out of silent turns —
        compaction / bootstrap internal turns don't need their own
        history injected and don't want to stomp on an already-primed
        bootstrap preamble.
        """
        tail_turns = int(self._cfg.speaking.get("pi_mono_preamble_turns", 10))
        tail = self._turns.tail(tail_turns)
        summary = compaction_module.read_summary_if_any(self._summary_path)
        if summary:
            self._pending_preamble = compaction_module.build_summary_preamble(
                summary, tail
            )
            self._events.emit(
                "context_bootstrap",
                source="pi_mono_summary",
                tail_len=len(tail),
            )
            return
        preamble = compaction_module.build_bootstrap_preamble(tail)
        if preamble:
            self._pending_preamble = preamble
            self._events.emit(
                "context_bootstrap",
                source="pi_mono_turn_log",
                tail_len=len(tail),
            )
        else:
            # No history yet — drop any stale preamble so the first
            # turn doesn't fire a bootstrap that was primed at daemon
            # start and never consumed.
            self._pending_preamble = None

    # ------------------------------------------------------------------
    # Cue runner (pre-turn vault retrieval)

    def _with_search_note(self, prompt: str, *, voice: bool) -> str:
        """Add when to use ``search_notes``, in turns where it works.

        It goes in the prompt because Claude Code holds MCP tools back until
        the model asks for them, so the tool's own description isn't read.
        """
        if SEARCH_NOTES_TOOL not in self._custom_tool_names:
            return prompt
        cue_cfg = self._cfg.speaking.get("cue_runner") or {}
        if not index_path(cue_cfg, self._cfg.mind_dir).exists():
            return prompt  # a new Alice, with no notes to search yet
        from prompts import load as load_prompt

        note = load_prompt(
            "speaking.search_notes",
            voice=voice,
            load_first=self._backend.harness != "pi-mono",
        )
        return f"{prompt}\n\n{note.strip()}"

    async def _build_cue_packet(self, query: CueQuery) -> CueContext:
        """Query ``cortex-index.db`` and return a vault-context bundle.

        Always returns a :class:`CueContext` (possibly empty). Failure
        must NEVER break the turn — :func:`build_cue_context` enforces
        this with a top-level try/except. The check here keeps the
        gating cheap for the common ``cue_runner.enabled = False``
        path.
        """
        cue_cfg = self._cfg.speaking.get("cue_runner", {})
        if not cue_cfg.get("enabled", False):
            return CueContext(text="", candidates=[])
        return await build_cue_context(
            query.text,
            cue_cfg,
            context=query.last_reply,
            vault_root=(
                self._mind_dir / "cortex-memory" if self._mind_dir is not None else None
            ),
            trace=not self._private,
            sight=query.sight,
        )

    # ------------------------------------------------------------------
    # Kernel spec + handlers

    def _begin_drafts(self, turn_id: str, *, silent: bool) -> None:
        """Install a :class:`DraftStreamer` iff this turn replies on a
        CLI/WS channel. Any failure leaves drafts off — never raises."""
        self.draft_streamer = None
        if silent or self._private:
            return
        if self.chat_trace is not None:
            # Status-chat turn with the owner trace on: trace steps go to
            # the sidecar; drafts/activity have no client here and are
            # dropped by ChatTraceWriter.push. The synthetic channel never
            # matches a real send, so ``_finalize_draft`` leaves it alone.
            try:
                self.draft_streamer = DraftStreamer(
                    push=self.chat_trace.push,
                    channel=ChannelRef(
                        transport=STATUS_TRACE_TRANSPORT, address="sidecar", durable=False
                    ),
                    turn_id=turn_id,
                    trace=True,
                )
            except Exception:  # noqa: BLE001
                log.exception("status-chat trace setup failed; turn runs without it")
                self.draft_streamer = None
            return
        if self._transport_for is None:
            return
        try:
            channel = draft_channel_for(self._current_reply_channel_getter())
            if channel is None:
                return
            transport = self._transport_for(channel.transport)
            push = getattr(transport, "push_lifecycle_event", None)
            if push is None:
                return
            trace = bool(self.trace_requested) and channel.transport in TRACE_TRANSPORTS
            self.draft_streamer = DraftStreamer(
                push=push, channel=channel, turn_id=turn_id, trace=trace
            )
        except Exception:  # noqa: BLE001
            log.exception("draft streamer setup failed; turn runs without drafts")
            self.draft_streamer = None

    def _turn_budget(self) -> tuple[int, int, int]:
        """``(max_seconds, stall_seconds, tool_stall_seconds)`` for a
        user-facing turn. Claude turns keep the old 20-min ceiling and
        no watchdog (their kernel has none); pi turns get the generous
        ceiling + inactivity watchdog (see DEFAULT_PI_*)."""
        sp = self._cfg.speaking
        is_pi = self._backend.harness == "pi-mono"
        max_s = int(
            sp.get(
                "turn_max_seconds",
                DEFAULT_PI_TURN_MAX_SECONDS if is_pi else DEFAULT_TURN_MAX_SECONDS,
            )
        )
        if not is_pi:
            return max_s, 0, 0
        stall = int(sp.get("turn_stall_seconds", DEFAULT_PI_TURN_STALL_SECONDS))
        tool_stall = int(
            sp.get("turn_tool_stall_seconds", DEFAULT_PI_TURN_TOOL_STALL_SECONDS)
        )
        return max_s, stall, tool_stall

    def persona_prompt(self) -> Optional[str]:
        """The persona fragment, plus the core soul page when that is on.
        The same on every turn, or the prompt cache would be lost."""
        return self.soul.system_prompt(self._system_prompt)

    def _build_spec(self, thinking: ThinkingLevel = DEFAULT_TURN_THINKING) -> KernelSpec:
        max_seconds, stall_seconds, tool_stall_seconds = self._turn_budget()
        persona = self.persona_prompt()
        return KernelSpec(
            model=self._model or self._backend.model or self._cfg.speaking.get("model"),
            allowed_tools=BUILTIN_TOOLS + self._custom_tool_names,
            mcp_servers=self._mcp_servers,
            cwd=self._skills_cwd or self._cfg.work_dir,
            add_dirs=[self._mind_dir] if self._mind_dir is not None else None,
            resume=self.session_id,
            # Bound the turn so a wedged SDK stream can't hold the
            # daemon's _turn_lock forever and deafen every transport.
            # See DEFAULT_TURN_MAX_SECONDS.
            max_seconds=max_seconds,
            # Pi only: abort a turn whose backend went silent (no event
            # for stall_seconds; tool_stall_seconds inside a tool call).
            stall_seconds=stall_seconds,
            tool_stall_seconds=tool_stall_seconds,
            # The wake close-out prompt is for thinking; a user-facing
            # turn that hit its ceiling just ends (+ user notice).
            closeout_on_timeout=False,
            # A background command must not hold the turn open.
            end_on_result=True,
            # Adaptive thinking with summarized display so
            # ThinkingBlocks come back with non-empty text. Without
            # display='summarized' the SDK omits thinking text
            # entirely (signature only) and the viewer's trace shows
            # empty (thought) rows. The "medium" level translates to
            # {type: adaptive, display: summarized} inside
            # AnthropicKernel — see _thinking_to_sdk_dict. Open-mic
            # voice turns lower it (see thinking_for_voice_mode).
            thinking=thinking,
            append_system_prompt=(
                f"{persona}\n\n{AUTOMATIC_REJECTION_NOTE}"
                if persona and self._backend.harness != "pi-mono"
                else persona
            ),
            hooks=self._hooks,
            # Speaking runs headless in the s6-supervised ``alice-speaking``
            # service with no human on the harness to answer a permission
            # prompt. ``bypassPermissions`` lets Write/Edit reach paths
            # outside ``cwd`` + ``add_dirs`` (e.g. new skill files under
            # ``/state/worker/alice-skills/speaking/.claude/skills/``) that
            # the SDK's default mode would block on. Thinking's parallel
            # path (``alice_thinking/experiments/runner.py``) uses the pi
            # ``--permission-mode dontAsk`` equivalent for the same reason.
            permission_mode="bypassPermissions",
            # Marks tool calls as Speaking's own: ``status-chat`` tags a
            # post ``reply`` only with this set (background workers run
            # in separate kernels without it → ``status``).
            env={SPEAKING_TURN_ENV: "1"},
            # Incremental deltas only when a live CLI/WS client is
            # watching this turn (see :meth:`_begin_drafts`).
            # …or somebody on the phone waits for her words.
            stream_partial=self.draft_streamer is not None or self._on_call is not None,
            # Reasoning text deltas only for an opted-in trace turn.
            stream_thinking=bool(
                self.draft_streamer is not None and self.draft_streamer.trace
            ),
        )

    def _build_handlers(self, *, silent: bool) -> list:
        """Compose the per-turn kernel handlers.

        Silent turns still need ``session_id`` tracked (so the next
        turn passes ``resume=``) but skip the ``session.json`` write
        and the compaction arming — those are production-turn
        concerns only.
        """

        def _set_session_id(sid: str) -> None:
            self.session_id = sid

        def _arm_compaction() -> None:
            self._compaction.arm()

        handlers: list = [
            # Capture the kernel's structured tool calls for this turn.
            # Installed first (and for silent turns too) so nothing is
            # missed; it's a pure observer with no side effects.
            ToolCaptureHandler(self._tool_capture),
            # MCP bridge watchdog handler — observes ``on_tool_result``
            # and records when a bridge-down marker fires on a per-tool
            # error result. Pure observer at handler time; ``run_turn``
            # fires the sentinel post-hoc so the recycle lands at a
            # safe turn boundary. Installed for silent turns too so a
            # bridge drop during a background/compaction turn still
            # triggers recovery.
            BridgeInterruptHandler(self._bridge_interrupt),
            SessionHandler(
                session_path=self._session_path,
                set_session_id=_set_session_id,
                persist=not silent,
            ),
        ]
        handlers.append(LastEntryHandler(self))
        if not silent:
            threshold = int(
                self._cfg.speaking.get(
                    "context_compaction_threshold",
                    compaction_module.DEFAULT_THRESHOLD,
                )
            )
            handlers.append(CompactionArmer(threshold=threshold, arm=_arm_compaction))
        # CLI trace pass-through. No-op when the active channel isn't
        # CLI, so safe to install for every turn — signal/discord/
        # surface turns silently skip. Installed for silent turns too:
        # bootstrap/compaction trace events would just have no
        # listener.
        if self._cli_transport is not None:
            handlers.append(
                CLITraceHandler(
                    transport=self._cli_transport,
                    get_channel=self._current_reply_channel_getter,
                )
            )
        # Turn-lifecycle event bridge. No-op when the active channel's
        # transport doesn't advertise ``caps.lifecycle_events=True``
        # (Signal, Discord, A2A) — so installing for every turn is
        # safe. Streaming transports (CLI, viewer-chat) get
        # ``tool_call_start``, ``text_*``, ``thinking_*``, ``turn_end``
        # events bridged from the kernel block stream.
        if self._transport_for is not None:
            handlers.append(
                TurnLifecycleHandler(
                    transport_for=self._transport_for,
                    get_channel=self._current_reply_channel_getter,
                )
            )
        if self.soul.enabled:
            handlers.append(CompactBoundaryHandler(self.soul.forget))
        if getattr(self, "_activity", None) is not None:
            handlers.append(ActivityHandler(self._activity))
        if self.chat_status is not None and not silent and not self._private:
            handlers.append(ChatStatusHandler(self.chat_status))
        # Must precede PiSendMessageHandler: that one *executes* the
        # send inside on_tool_use, and the streamer's last draft for a
        # call has to land before the daemon finalizes it.
        if self.draft_streamer is not None and not silent:
            handlers.append(self.draft_streamer)
        if self._on_call is not None and not silent:
            handlers.append(self._on_call)
        if self._backend.harness == "pi-mono" and self._pi_send_message is not None:
            handlers.append(PiSendMessageHandler(self._pi_send_message, self._events))
        return handlers

    # ------------------------------------------------------------------
    # Pre-turn hygiene (Option A — log-only)

    def _log_pre_turn_hygiene(self) -> None:
        """Emit a visibility-only snapshot of Speaking's runtime git state.

        Reads four cheap git values (branch, stash count, untracked file
        count, unpushed commits vs. origin/master) and logs them at INFO.
        Fires a WARNING when the stash pile crosses
        :data:`_HYGIENE_STASH_WARN_THRESHOLD` or the current non-master
        branch has more than :data:`_HYGIENE_UNPUSHED_BRANCH_WARN_THRESHOLD`
        commits ahead of origin/master.

        Contract:

        * MUST NOT mutate git state (no stash, no branch switch, no reset).
        * MUST NOT raise — every subprocess failure is caught and logged
          at DEBUG, the whole body is wrapped in a defensive ``try`` so
          even bugs in this method cannot break :meth:`run_turn`.
        * MUST NOT be slow — each git call has ``timeout=2``.

        This is Option A per thinking's 2026-07-22 pre-turn-branch-checkout
        design and Speaking's 2026-08-06 hold-and-route note. The
        destructive Option B variant is deferred pending Jason review
        after we observe drift metrics for a few days.
        """
        try:
            def _git(args: list[str]) -> Optional[subprocess.CompletedProcess]:
                try:
                    return subprocess.run(
                        ["git", *args],
                        cwd=REPO_PATH,
                        capture_output=True,
                        text=True,
                        timeout=2,
                        check=False,
                    )
                except (
                    subprocess.TimeoutExpired,
                    FileNotFoundError,
                    OSError,
                ) as exc:
                    log.debug(
                        "pre_turn_hygiene: git %s failed (%s)",
                        args[0] if args else "",
                        type(exc).__name__,
                    )
                    return None

            # Branch name — plain ``master`` on the primary branch,
            # otherwise the feature branch label.
            branch: Optional[str]
            r = _git(["rev-parse", "--abbrev-ref", "HEAD"])
            if r is not None and r.returncode == 0:
                branch = r.stdout.strip() or None
            else:
                branch = None

            # Stash count — every accumulated WIP entry adds to the pile.
            stash_count: Optional[int]
            r = _git(["stash", "list"])
            if r is not None and r.returncode == 0:
                stash_count = sum(
                    1
                    for line in r.stdout.splitlines()
                    if line.startswith("stash@")
                )
            else:
                stash_count = None

            # Untracked file count — files git sees but nobody has
            # staged / .gitignored yet.
            untracked_count: Optional[int]
            r = _git(["ls-files", "--others", "--exclude-standard"])
            if r is not None and r.returncode == 0:
                untracked_count = sum(
                    1 for line in r.stdout.splitlines() if line.strip()
                )
            else:
                untracked_count = None

            # Unpushed commits vs origin/master. Non-zero exit here is
            # the expected shape when the remote ref is missing (fresh
            # clone, detached HEAD, etc.) — swallow to ``None``.
            unpushed_commits: Optional[int]
            r = _git(["rev-list", "--count", "origin/master..HEAD"])
            if r is not None and r.returncode == 0:
                try:
                    unpushed_commits = int(r.stdout.strip())
                except ValueError:
                    unpushed_commits = None
            else:
                unpushed_commits = None

            log.info(
                "pre_turn_hygiene: branch=%s, stash=%s, untracked=%s, "
                "unpushed=%s",
                branch,
                stash_count,
                untracked_count,
                unpushed_commits,
            )

            triggered: list[str] = []
            if (
                stash_count is not None
                and stash_count > _HYGIENE_STASH_WARN_THRESHOLD
            ):
                triggered.append(
                    f"stash={stash_count}>{_HYGIENE_STASH_WARN_THRESHOLD}"
                )
            if (
                branch is not None
                and branch != "master"
                and unpushed_commits is not None
                and unpushed_commits > _HYGIENE_UNPUSHED_BRANCH_WARN_THRESHOLD
            ):
                triggered.append(
                    f"branch={branch} unpushed={unpushed_commits}>"
                    f"{_HYGIENE_UNPUSHED_BRANCH_WARN_THRESHOLD}"
                )
            if triggered:
                log.warning(
                    "pre_turn_hygiene: threshold(s) exceeded — %s",
                    "; ".join(triggered),
                )
        except Exception as exc:  # noqa: BLE001 — never block the turn loop
            log.debug(
                "pre_turn_hygiene: swallowed unexpected error (%s: %s)",
                type(exc).__name__,
                exc,
            )

    # ------------------------------------------------------------------
    # Run

    async def run_turn(
        self,
        prompt: str,
        *,
        turn_id: str,
        outbound_recipient: Optional[str],
        silent: bool = False,
        voice_mode: Optional[str] = None,
        cue_query: Optional[CueQuery] = None,
        audience: Optional[Audience] = None,
        on_call: Optional[CallAnswer] = None,
    ) -> str:
        """Execute one SDK turn through the agent kernel.

        ``on_call``: the turn answers somebody on the phone. Its text is the
        answer and goes there as it is written; when they say more, the turn
        ends (``on_call.stopped``) and returns ``""``.

        ``cue_query`` is what to look up in the vault before the turn:
        the person's own words, passed by whoever built the turn (see
        :mod:`alice_speaking.retrieval.cue_query`). ``None`` = no lookup.
        It is never derived from ``prompt``.

        ``audience`` is who will read or hear the reply; it picks the soul
        page when those are on (see :mod:`alice_speaking.soul`).

        ``voice_mode`` (alice-console open-mic mode, or None) picks the
        turn's thinking level via :func:`thinking_for_voice_mode`.

        ``silent=True`` marks the turn as internal (bootstrap or
        compaction) — no missed_reply event, no usage-threshold
        check, no session.json flap. ``outbound_recipient`` is
        informational for the missed_reply event.

        On Layer 1 failure (``resume=`` points at a session the SDK
        no longer has) we clear ``session_id``, prime the Layer 2
        bootstrap preamble, and transparently retry the same prompt
        with a fresh session.

        Returns the concatenated assistant text (useful for
        compaction turns which consume the summary).
        """
        # Pre-turn hygiene snapshot (Option A, log-only). Non-destructive,
        # subprocess failures swallowed. See :meth:`_log_pre_turn_hygiene`.
        self._log_pre_turn_hygiene()
        self._on_call = on_call
        # Cue runner: prepend a vault-context packet to the pending
        # preamble before ``compose_prompt`` consumes it. Turns without a
        # ``cue_query`` (silent, internal, or read by other people) skip it.
        self.last_vault_context = None
        self.last_vault_candidates = None
        # Fresh tool-call accumulator for this turn. ``.clear()`` keeps
        # the list identity stable so any handler already holding a
        # reference (e.g. one rebuilt on the resume retry below) writes
        # into the same buffer.
        self._tool_capture.clear()
        self.last_tool_calls = None
        self.failure, self.failed_after_reply = None, False
        # Fresh bridge-interrupt flag for this turn. Same identity-stable
        # pattern as ``_tool_capture`` so a resume retry's rebuilt handler
        # keeps writing to the same list.
        self._bridge_interrupt.clear()
        if not silent:
            self.last_interrupted = None
            self.last_silence_deliberate = False
        # Pi-mono: resume the persisted pi session when its transcript
        # is on disk, else rebuild the bootstrap preamble (see
        # :meth:`_prepare_pi_session`). Runs BEFORE the cue runner so
        # the vault-context block stacks on top of the turn-log tail
        # (same order as the daemon-start bootstrap path).
        if self._backend.harness == "pi-mono":
            await self._prepare_pi_session(silent=silent)
        notice = "" if silent else self._take_interruption_notice()
        self._append_to_preamble(notice)
        if cue_query and not silent:
            cue_ctx = await self._build_cue_packet(cue_query)
            if cue_ctx.text:
                if self._private:
                    on_call.keep(cue_ctx.text)
                self.last_vault_context = cue_ctx.text
                self.last_vault_candidates = cue_ctx.candidates or None
                self._pending_preamble = (
                    cue_ctx.text + "\n\n" + (self._pending_preamble or "")
                )
        if cue_query and not cue_query.stranger and not silent:
            prompt = self._with_search_note(prompt, voice=voice_mode not in (None, "text"))
        final_prompt = self.compose_prompt(
            self._with_soul_page(prompt, audience, silent=silent)
        )
        self._begin_drafts(turn_id, silent=silent)
        thinking = thinking_for_voice_mode(voice_mode)
        if voice_mode is not None:
            self._events.emit(
                "turn_thinking_level",
                turn_id=turn_id,
                voice_mode=str(voice_mode)[:32],
                thinking=thinking,
            )
        spec = self._build_spec(thinking)
        handlers = self._build_handlers(silent=silent)

        kernel = make_kernel(
            self._backend,
            Quiet(self._events) if self._private else self._events,
            correlation_id=turn_id,
            silent=silent,
            # Generous so Opus's reasoning + replies aren't sliced
            # mid-sentence in the modal trace. Logs grow ~2x on busy
            # days but disk is cheap and the viewer's value depends
            # on this.
            short_cap=4000,
        )

        # Mid-turn steering (pi only). Claude Code drains the daemon's
        # mid-turn inbox via the PostToolUse hook; pi has no Python-side
        # hook, so a per-turn steer inbox feeds the steer-inbox.js
        # extension instead. Closed in ``finally`` so undelivered
        # messages fall back to the daemon's turn-end flush.
        steer = None
        if (
            not silent
            and self._backend.harness == "pi-mono"
            and self._pi_steer_factory is not None
            and hasattr(kernel, "attach_steer")
        ):
            try:
                steer = self._pi_steer_factory(turn_id)
                kernel.attach_steer(steer)
            except Exception:  # noqa: BLE001 — steering is best-effort
                log.exception("pi steer inbox setup failed; turn runs unsteered")
                steer = None

        try:
            try:
                result = await self._run_kernel(kernel, final_prompt, spec, handlers)
            except Exception as exc:  # noqa: BLE001
                # Layer 1 failure recovery: stale resume= → drop session
                # state, prime Layer 2, retry once with a fresh session.
                if self.session_id and _looks_like_missing_session(exc):
                    self._events.emit(
                        "session_resume_failed",
                        turn_id=turn_id,
                        session_id=self.session_id,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    log.warning(
                        "resume=%s failed (%s); retrying with fresh session",
                        self.session_id,
                        type(exc).__name__,
                    )
                    self.session_id = None
                    session_state.clear(self._session_path)
                    self.prime_bootstrap_preamble()
                    # The rejected attempt consumed the notice.
                    self._append_to_preamble(notice)
                    retry_prompt = self.compose_prompt(
                        self._with_soul_page(prompt, audience, silent=silent)
                    )
                    retry_spec = self._build_spec(thinking)
                    # Drop any tool calls captured before the resume failure;
                    # the retry is the turn that actually runs.
                    self._tool_capture.clear()
                    retry_handlers = self._build_handlers(silent=silent)
                    result = await self._run_kernel(
                        kernel, retry_prompt, retry_spec, retry_handlers
                    )
                else:
                    # MCP bridge watchdog: a bridge-down exception (legacy
                    # "Stream closed" or the newer per-call interrupt shape
                    # bubbled as an exception) that's NOT a stale-resume hit
                    # means the in-process bridge died. Drop the reload
                    # sentinel so alice-reload-watcher recycles us before
                    # re-raising — the next turn starts on a fresh process
                    # with a fresh bridge.
                    if _is_bridge_down_text(exc):
                        log.warning(
                            "watchdog: MCP bridge dropped mid-turn (%s); "
                            "requesting hot reload",
                            type(exc).__name__,
                        )
                        _write_watchdog_sentinel(
                            f"MCP bridge dropped mid-turn ({type(exc).__name__})"
                        )
                    raise
        finally:
            if steer is not None:
                with contextlib.suppress(Exception):
                    steer.close()

        # Snapshot the captured tool calls for this turn so callers
        # (_dispatch's turn-log writer, the correctness-eval harness)
        # can read them off the runner, mirroring ``last_vault_*``.
        self.last_tool_calls = list(self._tool_capture)
        self.clean_end = False
        if result.error == "interrupted":
            # They said more; the next turn answers that. A tool that was
            # stopped for it is no sign of a dead bridge.
            self._bridge_interrupt.clear()
            self.soul.done(session_id=self.session_id, ok=False)
            if self.session_id is None:
                self.prime_bootstrap_preamble()
            self._events.emit("turn_interrupted", turn_id=turn_id)
            return ""
        clean_end = self.clean_end = not (result.is_error or result.error or self._bridge_interrupt)
        self.soul.done(
            session_id=self.session_id, ok=not (result.is_error or result.error)
        )

        if result.is_error or result.error:
            # Before the notices below, which are sent like a reply.
            self.failure, self.failed_after_reply = reason_of(result.error), bool(self._turn_did_send_getter())
            # Kernel returned an error result (timeout, etc.). Callers
            # see an empty / partial text; the kernel already emitted
            # the specific error event.
            # Keep whatever reply text already streamed to the client.
            if self.draft_streamer is not None:
                self.draft_streamer.turn_failed = True
            if result.error in ("stalled", "timeout") and not silent:
                self.last_interrupted = str(result.error)
                await self._notify_turn_aborted(turn_id, str(result.error), spec)
            elif not silent and self._backend.harness == "pi-mono":
                await self._notify_plan_problem(turn_id, str(result.error or ""), str(spec.model or ""))
            # MCP bridge watchdog: a bridge-down marker on the error
            # result is the post-hoc form of the same bridge death we
            # catch in the except branch above.
            err_text = str(result.error or "")
            if _is_bridge_down_text(err_text):
                log.warning(
                    "watchdog: MCP bridge dropped (result.error: %s); "
                    "requesting hot reload",
                    err_text[:200],
                )
                _write_watchdog_sentinel(
                    "MCP bridge dropped (result.error)"
                )

        # MCP bridge watchdog — modern per-tool-result shape. When any
        # tool call this turn came back with a bridge-down marker in
        # ``on_tool_result``, :class:`BridgeInterruptHandler` recorded
        # the marker in ``self._bridge_interrupt``. Fire the sentinel
        # here, at the safe turn boundary, so the recycle lands between
        # turns rather than mid-stream. Clear the list after firing so a
        # resume retry of this runner starts clean. One sentinel-write
        # per turn no matter how many tool calls interrupted.
        if self._bridge_interrupt:
            reason_markers = ", ".join(sorted(set(self._bridge_interrupt)))
            log.warning(
                "watchdog: MCP bridge dropped (tool_result interrupted ×%d: %s); "
                "requesting hot reload",
                len(self._bridge_interrupt),
                reason_markers[:200],
            )
            _write_watchdog_sentinel(
                f"MCP bridge dropped (tool_result interrupted ×"
                f"{len(self._bridge_interrupt)})"
            )
            self._bridge_interrupt.clear()

        # Missed-reply observability: only meaningful when the turn
        # was supposed to be able to reach a user and Alice skipped
        # it.
        said = on_call is not None and on_call.answered
        if not silent and not said and not self._turn_did_send_getter():
            self.last_silence_deliberate = (
                clean_end
                and self._may_stay_silent_getter()
                and not reply_was_attempted(
                    self.last_tool_calls, outbound_recipient or ""
                )
            )
            self._events.emit(
                "silent_turn" if self.last_silence_deliberate else "missed_reply",
                turn_id=turn_id,
                outbound_recipient=outbound_recipient,
                session_id=result.session_id,
                unsent_text_chars=len(result.text or ""),
            )

        return result.text

    async def _run_kernel(self, kernel: Any, prompt: str, spec: KernelSpec, handlers: list) -> KernelResult:
        """``kernel.run``, which on a call ends as soon as the caller says more."""
        call = self._on_call
        if call is None:
            return await kernel.run(prompt, spec, handlers=handlers)
        run = asyncio.ensure_future(kernel.run(prompt, spec, handlers=handlers))
        stopped = asyncio.ensure_future(call.stopped.wait())
        try:
            await asyncio.wait({run, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if run.done():
                return run.result()
            await call.finish_tools()
            if hasattr(kernel, "interrupt"):
                kernel.interrupt()
                await asyncio.wait({run}, timeout=INTERRUPT_TIMEOUT_S)
        finally:
            stopped.cancel()
            if not run.done():              # pi has no gentler way, nor has a CLI that hangs
                run.cancel()
                await asyncio.wait({run})
        if not run.cancelled() and (exc := run.exception()) is not None:
            log.info("calls: the turn that was stopped ended with %s", type(exc).__name__)
        return KernelResult(text="", session_id=self.session_id, usage=None, duration_ms=None,
                            cost_usd=None, is_error=True, num_turns=None, error="interrupted")

    async def _notify_plan_problem(self, turn_id: str, error: str, model: str = "") -> None:
        """The ChatGPT sign-in or allowance ran out, or the owner's own model
        can't be reached: say so plainly instead of leaving the owner with
        silence. Never raises."""
        problem = classify_plan_error(error, model)
        if problem is None or self._turn_aborted_notifier is None:
            return
        self._events.emit(
            "plan_problem",
            turn_id=turn_id,
            kind=problem.kind,
            reset_minutes=problem.reset_minutes,
        )
        try:
            await self._turn_aborted_notifier(problem.message(), owner_only=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("plan-problem notice failed: %s", type(exc).__name__)

    async def _notify_turn_aborted(
        self, turn_id: str, reason: str, spec: KernelSpec
    ) -> None:
        """Tell the user the turn was stopped (watchdog / ceiling) so a
        stuck turn never looks like a dead Alice. Pi only — the Claude
        path keeps its existing timeout behaviour. Never raises."""
        if self._backend.harness != "pi-mono" or self._turn_aborted_notifier is None:
            return
        if reason == "stalled":
            windows = [w for w in (spec.stall_seconds, spec.tool_stall_seconds) if w > 0]
            detail = "no progress for over " + _fmt_minutes(min(windows or [0]))
        else:
            minutes = max(1, round(int(spec.max_seconds or 0) / 60))
            detail = f"it ran past the {minutes}-minute limit"
        text = TURN_STALLED_NOTICE.format(detail=detail)
        try:
            await self._turn_aborted_notifier(text)
            self._events.emit("turn_aborted_notice", turn_id=turn_id, reason=reason)
        except Exception as exc:  # noqa: BLE001
            log.warning("turn-aborted notice failed: %s", type(exc).__name__)
            self._events.emit(
                "turn_aborted_notice_failed",
                turn_id=turn_id,
                reason=reason,
                error=type(exc).__name__,
            )


def _fmt_minutes(seconds: int) -> str:
    minutes = max(1, round(int(seconds or 0) / 60))
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


__all__ = [
    "ActivityHandler",
    "BUILTIN_TOOLS",
    "SUMMARY_TAIL_TURNS",
    "BridgeInterruptHandler",
    "ChatStatusHandler",
    "ToolCaptureHandler",
    "TurnRunner",
]


# Per-value cap on captured tool input (chars). Big enough to keep a
# send_message body for the bare-ack check, small enough that the in-memory
# capture stays bounded. The turn log never persists input (see
# ``_dispatch._tool_calls_snapshot``), so this only bounds the eval surface.
_TOOL_INPUT_MAX_CHARS = 4000


def _truncate_tool_input(input: Any) -> dict:
    """Return a shallow, size-bounded copy of a tool's input dict.

    Non-dict inputs collapse to ``{}``. String values longer than
    :data:`_TOOL_INPUT_MAX_CHARS` are truncated; non-string values are
    coerced to a short ``repr`` so the capture can't blow up on a large
    nested payload.
    """
    if not isinstance(input, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in input.items():
        if isinstance(val, str):
            out[str(key)] = val[:_TOOL_INPUT_MAX_CHARS]
        else:
            out[str(key)] = repr(val)[:_TOOL_INPUT_MAX_CHARS]
    return out


class ToolCaptureHandler(NullHandler):
    """Record the kernel's structured tool calls for the current turn.

    The anthropic kernel fans every ``ToolUseBlock`` out to handlers via
    :meth:`on_tool_use` — including MCP tools like ``send_message`` on
    the subscription backend (see
    ``kernels.anthropic.kernel.AnthropicKernel._dispatch_block``). This
    handler captures the structured truth of *what Alice actually
    called*, which is exactly the signal the regex-over-prose approach in
    the legacy benchmark cannot recover.

    Each entry is ``{"name", "id", "input"}`` where ``input`` is a
    *truncated* copy of the tool arguments (capped at
    :data:`_TOOL_INPUT_MAX_CHARS` per string value). The correctness eval
    reads the ``input`` — specifically the ``send_message`` ``message``
    arg — to tell a real, substantive reply from a bare-emoji send, which
    is the whole point of the bare-ack check. The live turn-log writer
    (:func:`alice_speaking._dispatch._tool_calls_snapshot`) strips
    ``input`` back to ``{"name", "id"}`` before persisting, so the log's
    ``MAX_FIELD_BYTES`` discipline is unchanged. The handler appends to a
    caller-owned list so the :class:`TurnRunner` can read it back after
    the kernel returns.
    """

    def __init__(self, sink: list[dict]) -> None:
        self._sink = sink

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        self._sink.append(
            {"name": name, "id": id, "input": _truncate_tool_input(input)}
        )


class BridgeInterruptHandler(NullHandler):
    """Record bridge-down markers surfacing on per-tool error results.

    The MCP bridge watchdog's original design (PR #523) only detected a
    dead bridge via the kernel's top-level ``result.error`` or an
    exception raised from ``kernel.run``. Since ~2026-11 the Claude
    Agent SDK's wire format changed: when the in-process MCP
    server-to-``claude`` subprocess bridge drops, individual MCP tool
    calls return an ``is_error=True`` tool-result with content ``"The
    tool call was interrupted before a result was received. …"`` while
    the kernel itself returns a successful result. The legacy watchdog
    never fires in that shape, so months of bridge-death incidents
    silently rode through without the hot-reload recovery kicking in
    (see ``cortex-memory/research/2026-04-26-mcp-transport-flake.md``
    update for 2026-11-20).

    This handler is a pure observer: on each ``on_tool_result`` with
    ``is_error=True``, if the content stringifies to anything containing
    a bridge-down marker (:data:`_WATCHDOG_BRIDGE_DOWN_MARKERS`), append
    the triggering marker to the caller-owned sink.
    :meth:`TurnRunner.run_turn` reads the sink after the kernel loop
    returns and fires the reload sentinel once, so the recycle lands at
    a safe turn boundary rather than mid-stream. Multiple interrupts in
    the same turn collapse to a single recycle.
    """

    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    async def on_tool_result(
        self, tool_use_id: str, content: Any, is_error: bool
    ) -> None:
        if not is_error:
            return
        if not _is_bridge_down_text(content):
            return
        # Record which marker tripped so the post-hoc log line is
        # self-describing (helps bisect future SDK wire-format drifts).
        try:
            text = content if isinstance(content, str) else str(content)
        except Exception:  # noqa: BLE001
            text = ""
        for marker in _WATCHDOG_BRIDGE_DOWN_MARKERS:
            if marker in text:
                self._sink.append(marker)
                return
        # Defensive fallback: _is_bridge_down_text matched via the repr
        # path. Record a generic sentinel so the turn still recycles.
        self._sink.append("bridge-down (non-string content)")


class ChatStatusHandler(NullHandler):
    """Mirror the kernel's tool-call stream into the Chat tab's status log.

    Installed only for chat-origin turns (see
    :meth:`TurnRunner.begin_chat_status`). Sits on the kernel handler
    seam rather than a settings.json hook so it knows the turn and works
    on every backend (anthropic SDK, pi, hermes).
    """

    def __init__(self, writer: ChatStatusWriter) -> None:
        self._writer = writer

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        self._writer.tool_start(name, input, id)

    async def on_tool_result(
        self, tool_use_id: str, content: Any, is_error: bool
    ) -> None:
        self._writer.tool_end(tool_use_id, is_error)


class CompactBoundaryHandler(NullHandler):
    """Tell when the harness compacted the session by itself, which may have
    dropped anything said earlier in it."""

    def __init__(self, on_compacted: Callable[[], None]) -> None:
        self._on_compacted = on_compacted

    async def on_system(self, event: SystemEvent) -> None:
        if event.subtype == "compact_boundary":
            self._on_compacted()


class LastEntryHandler(NullHandler):
    """Remembers where the session ends, for a copy of it."""

    def __init__(self, runner: TurnRunner) -> None:
        self._runner = runner

    async def on_result(self, summary: TurnSummary) -> None:
        last = getattr(summary, "last_entry", None)
        if summary.session_id and last:
            self._runner.last_entry = (summary.session_id, last)


class ActivityHandler(NullHandler):
    """Feed every turn's tool calls to the live status line. The tracker
    decides what may show and never raises."""

    def __init__(self, tracker: ActivityTracker) -> None:
        self._tracker = tracker

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        self._tracker.tool_start(id, name, input)

    async def on_tool_result(
        self, tool_use_id: str, content: Any, is_error: bool
    ) -> None:
        self._tracker.tool_end(tool_use_id)


class PiSendMessageHandler(NullHandler):
    """Bridge pi's native ``send_message`` tool back into Alice outbox.

    Pi has no MCP client, so :class:`kernels.pi.kernel.PiKernel` exposes a
    tiny extension-defined tool named ``send_message``. When pi emits the
    tool call, this handler executes the same Python sender used by the MCP
    tool in the Claude-Code harness.
    """

    def __init__(
        self,
        send_message: Callable[[dict], Awaitable[dict]],
        events: EventLogger,
    ) -> None:
        self._send_message = send_message
        self._events = events

    _SEND_TIMEOUT_S = 45.0

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        # ``mcp__alice__send_message`` is the real tool, served by the tool
        # bridge; carrying it out here too would send everything twice.
        if name != "send_message":
            return
        if not isinstance(input, dict):
            input = {}
        try:
            result = await asyncio.wait_for(
                self._send_message(input), timeout=self._SEND_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            result = {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"error: send_message timed out after "
                            f"{self._SEND_TIMEOUT_S:.0f}s "
                            "(signal-cli unresponsive?)"
                        ),
                    }
                ],
            }
        except Exception as exc:  # noqa: BLE001
            result = {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": f"error: {type(exc).__name__}: {exc}",
                    }
                ],
            }
        is_error = bool(result.get("isError"))
        self._events.emit(
            "pi_send_message_result",
            tool_call_id=id,
            is_error=is_error,
            result=send_log.tool_result(result),
        )
