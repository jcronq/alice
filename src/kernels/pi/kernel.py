"""PiKernel — :class:`Kernel` impl backed by ``pi --mode json``.

Subprocess-and-JSONL wrapper around pi-coding-agent (Mario Zechner's
Node binary). Architecturally analogous to ``claude_agent_sdk``'s
own subprocess transport — same shape, different binary, different
event vocabulary.

Auth: pi reads ``~/.pi/agent/auth.json``. The container entrypoint
runs the codex→pi bridge to populate that file from
``~/.codex/auth.json``; PiKernel itself doesn't touch auth.

Models registry: pi reads ``~/.pi/agent/models.json`` for its
provider/model list. Alice's source-of-truth registry lives in
the vault at ``~/alice-mind/config/pi-models.json``. PiKernel.run()
stages vault → pi runtime location via
:func:`kernels.pi.models_staging.ensure_pi_models_json` at the start
of every run. Idempotent (skips when content matches) and
fail-soft (warning event, no raise) — pi can always fall back to
its built-in providers.

Skills: PiKernel passes ``--skill <rendered_dir>`` (the per-hemisphere
ephemeral skills dir from Plan 07 P3). Pi auto-discovery falls back
to ``.claude/skills/`` under cwd as well; we set cwd to the same
dir to be defensive.

Session resume (2026-11-22): PiKernel honors
:attr:`KernelSpec.resume` via pi's native ``--session <id>`` +
``--session-dir <dir>`` mechanism. Every turn persists its JSONL
transcript to the session directory (overridable via
``ALICE_PI_SESSION_DIR``); when ``resume=<session_id>`` is passed
and a matching file exists, pi replays the transcript before the
new prompt so the model sees the full conversation. If pi has no
such file, the id may be a session of another harness: it is copied
(:mod:`kernels.session_import`, events ``session_imported`` /
``session_import_failed``) and the copy is resumed. Otherwise we emit
``pi_resume_file_missing`` and fall back to a fresh pi session —
the transport-level id pi then generates is captured by the
translator's ``session`` event and flows back to speaking so the
*next* turn can resume cleanly. Any filesystem failure on the
session-dir degrades to ephemeral ``--no-session`` with a
``pi_session_dir_unavailable`` event — never crash the turn over
missing persistence.
The speaking daemon persists the id in ``inner/state/session.json``
and validates it at boot with :func:`pi_session_exists` (2026-12-19),
so a restart resumes the real pi session, not a turn_log summary.

MCP tools (2026-12-16): pi has no MCP client, so PiKernel bridges
streamable-HTTP MCP servers listed in ``$ALICE_PI_MCP_CONFIG`` (default
``~/alice-mind/config/mcp-servers.json``, Claude Code ``.mcp.json``
shape: ``{"mcpServers": {"<name>": {"type": "http", "url": ...,
"headers": {...}}}}``) via the ``extensions/mcp-bridge.js`` pi
extension. Each remote tool appears as ``mcp__<server>__<tool>`` and
is appended to ``--tools``. Discovery lives in
:mod:`kernels.pi.mcp_bridge`; events ``pi_mcp_bridge`` /
``pi_mcp_server_unreachable``. No config file → no change. This is
independent of ``KernelSpec.mcp_servers`` (in-process SDK servers),
which goes through the tool bridge below.

Alice's own tools and permission gate (2026-12-23): when the spec carries
in-process ``mcp_servers`` or a ``PreToolUse`` hook, the run gets a
:class:`kernels.tool_bridge.ToolBridge` and ``extensions/alice-bridge.js``.
The model sees the same ``mcp__alice__*`` tools as on Claude Code, and
every tool call — pi's built-ins too — is put to the same hook first, so
group-chat limits, worker dispatch and background commands behave the
same. If the gate has not reported in by the time the agent starts, the
run is killed before the model can call anything.

Mid-turn steering (2026-12-16): Claude Code turns get same-channel
follow-ups via the speaking daemon's PostToolUse hook; ``hooks`` is
dropped here, so the daemon instead attaches a
:class:`kernels.pi.steer.PiSteerInbox` (:meth:`PiKernel.attach_steer`).
PiKernel loads ``extensions/steer-inbox.js``, which injects each queued
message with ``pi.sendUserMessage(text, {deliverAs: "steer"})`` — pi
delivers it after the running tool batch finishes, before the next LLM
call. Delivery is confirmed from the user ``message_end`` on pi's JSON
stream; undelivered messages fall back to the daemon's turn-end flush.

Prompt privacy (2026-12-18): nothing the turn carries goes into pi's
argv or environment — ``ps`` and ``/proc/<pid>/cmdline`` would expose
it for the whole turn. The prompt is written to pi's stdin (pi reads
piped stdin to EOF as the initial message). ``append_system_prompt``
goes into a mode-0600 file in a mode-0700 per-turn temp dir and pi gets
only the path (``--append-system-prompt`` accepts "text or file"; pi
reads it at startup, before its first JSON event). The dir is removed
as soon as pi's first event arrives, and in ``finally`` on success,
error, timeout or cancel. Env vars carry paths only. Note pi trims
leading/trailing whitespace of stdin input.

Inactivity watchdog (2026-12-19): ``KernelSpec.stall_seconds`` /
``tool_stall_seconds`` bound how long pi may go without emitting ANY
JSON event (deltas, tool start/end/progress, messages). The window is
the tool one while a tool call is open; ``tool_execution_update``
(e.g. MCP progress forwarded by the bridge) resets it. On expiry the
pending read is cancelled, the transport kills pi (#987's early-exit
path), ``turn_stalled`` is emitted and the result is
``error="stalled"``. No close-out turn for stalls; for ``max_seconds``
timeouts the close-out runs only when ``closeout_on_timeout`` (thinking
wakes; speaking turns opt out).

Pi's auto-compaction is not configured here; grand-Alice's expected
dialogue length (short Signal threads) keeps us well under the
default threshold. If auto-compaction becomes a problem we can add
a pi settings file with ``compaction.enabled: false`` or an
Alice-side cap on transcript length.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import time
from dataclasses import replace as _dc_replace
from importlib import resources
from typing import Any, AsyncIterator, Callable, Optional

from core.events import EventEmitter
from core.mentions import settle_mentions
from core.private_prompt import private_prompt_dir as _private_prompt_dir
from core.kernel import (
    BlockHandler,
    KernelResult,
    KernelSpec,
    ThinkingLevel,
)

from ..harness_tools import harness_server
from ..session_import import resume_in, session_dir as _session_dir
from ..tool_bridge import HARNESS_SERVER, ToolBridge
from . import mcp_bridge as _mcp_bridge
from . import transport as _transport_mod
from .models_staging import ensure_pi_models_json
from .plan_errors import classify as _classify_plan_error
from .steer import STEER_DIR_ENV, PiSteerInbox
from .transport import stream_pi_events
from .translator import PiEventTranslator


__all__ = [
    "PiGateMissing",
    "PiKernel",
    "PiTurnStalled",
    "pi_session_exists",
    "pi_session_to_resume",
]


class PiGateMissing(RuntimeError):
    """The permission gate extension did not load into pi, or pi doesn't ask
    it. The run is stopped."""


class PiTurnStalled(Exception):
    """Raised inside :meth:`PiKernel._drive` when the inactivity
    watchdog fires (see :class:`_StallWatch`). Metadata only."""

    def __init__(self, *, idle_seconds: float, window_seconds: int, tool: Optional[str]):
        super().__init__(
            f"pi produced no events for {int(idle_seconds)}s"
            + (f" (inside tool {tool})" if tool else "")
        )
        self.idle_seconds = idle_seconds
        self.window_seconds = window_seconds
        self.tool = tool


class _StallWatch:
    """Inactivity clock for one pi run.

    Every pi JSON event resets it. While a tool call is open (between
    ``tool_execution_start`` and ``tool_execution_end``) the allowed
    silence is ``tool_window`` (a tool may legitimately run quietly;
    ``tool_execution_update`` progress resets the clock like any other
    event); otherwise it's ``window``. Both 0 → no watchdog.

    The deadline only moves when an event arrives, so a wait that times
    out at :meth:`timeout` really is a stall.
    """

    def __init__(self, window: int, tool_window: int, clock: Callable[[], float]) -> None:
        self.window = max(0, int(window or 0))
        self.tool_window = max(0, int(tool_window or 0)) or self.window
        self._clock = clock
        self.last = clock()
        self._open: dict[str, str] = {}

    @property
    def open_tool(self) -> Optional[str]:
        return next(reversed(self._open.values()), None) if self._open else None

    def current_window(self) -> int:
        return self.tool_window if self._open else self.window

    def observe(self, event: Any) -> None:
        self.last = self._clock()
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        tcid = str(event.get("toolCallId") or "")
        if kind == "tool_execution_start":
            self._open[tcid] = str(event.get("toolName") or "unknown")[:64]
        elif kind == "tool_execution_end":
            self._open.pop(tcid, None)
        elif kind == "agent_end":
            self._open.clear()

    def timeout(self) -> Optional[float]:
        """Seconds until the current window expires; None = unbounded."""
        window = self.current_window()
        if window <= 0:
            return None
        return max(0.0, self.last + window - self._clock())


# Events pi may send before the agent runs. Anything later without the
# permission gate loaded stops the run.
_PRE_AGENT_EVENTS = frozenset({"session", "entry_appended", "session_info_changed"})


# Close-out budget — when the main wake trips its max_seconds, fire ONE
# more turn with this budget so the model can persist state before the
# process exits (Step-5 summary, active-thread.md handoff, daily note
# line). Keeping it short (~2 min) bounds damage if the close-out itself
# hangs; the outer s6 WAKE_TIMEOUT=3600s remains the ultimate backstop.
_CLOSEOUT_MAX_SECONDS = 120


# Prompt sent to the close-out turn. Deliberately prescriptive — the
# model has very little budget here and shouldn't reason about what to
# do, only execute. See wake death-loop fix (2026-10-02):
# 39+ consecutive wakes were hard-killed at the outer 60-min timeout
# with no state persisted; this converts the hard kill into a graceful
# handoff.
_CLOSEOUT_PROMPT = """\
Your main wake just hit the hard-stop budget and was killed mid-work. \
You have a tight ~120-second close-out budget. Do exactly these steps, \
nothing else:

1. Append a brief "Step 5 — close (interrupted)" summary line to the \
wake file you wrote in Step 1 at \
`~/alice-mind/inner/thoughts/<today-UTC>/*-wake.md` (today's UTC date, \
newest file). Note that the hard-stop fired and what you had just \
finished.

2. Write or update `~/alice-mind/inner/state/active-thread.md` with \
the exact remaining next step so the next wake picks up cleanly. \
Use this format:

   ---
   topic: <one-line topic you were working on>
   last_action: <what you had just completed>
   next_step: <concrete next action>
   created: <ISO8601 UTC timestamp>
   ---

3. Append a single-line entry to today's daily note at \
`~/alice-mind/cortex-memory/dailies/<local date>.md` (from \
`date +%Y-%m-%d`, no `-u`: dailies go by the local day) noting the \
interrupted wake and the handoff.

Then stop. Do not start new work. Do not drain the inbox. Do not groom \
the vault. This is a graceful handoff — persist state and exit.
"""


def _resolve_session_dir() -> str:
    """Return the directory where PiKernel stages session JSONL files.

    Env override wins over the bind-mounted default. Both paths resolve
    at argv-build time so a test fixture's ``monkeypatch.setenv`` takes
    effect without a module reload (mirrors the ``ALICE_PI_BIN`` pattern
    in :mod:`kernels.pi.transport`).
    """
    return str(_session_dir())


def _pi_session_file_exists(session_dir: str, session_id: str) -> bool:
    """Return True iff a pi session file matching ``session_id`` exists
    in ``session_dir``.

    Pi stores sessions as ``<ISO-timestamp>_<uuid>.jsonl``. Rather than
    try to recover the timestamp prefix, we scan the directory for any
    file whose name ends with ``_<session_id>.jsonl``. Any IO error
    (missing dir, permission denied, …) resolves to False so the caller
    treats it as "fresh session" instead of crashing the turn.
    """
    if not session_id:
        return False
    try:
        d = pathlib.Path(session_dir)
        if not d.is_dir():
            return False
        suffix = f"_{session_id}.jsonl"
        for entry in d.iterdir():
            # is_file + endswith is enough; we don't need to validate
            # the file contents here — pi re-validates on load and
            # errors out with "No session found matching ..." which
            # our exit-code path surfaces cleanly.
            if entry.is_file() and entry.name.endswith(suffix):
                return True
    except OSError:
        # Treat unreadable session dir as "no resume available"; the
        # fresh-start path still writes a new session file (if the dir
        # is writable later) so continuity recovers on the next turn.
        return False
    return False


def _session_until(session_dir: str, session_id: str, last: str) -> str:
    """The session file through its entry ``last``. ``pi --fork`` copies a
    whole file, so what a running turn has written so far is left out here."""
    path = next(pathlib.Path(session_dir).glob(f"*_{session_id}.jsonl"))
    kept: list[str] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            kept.append(line)
            # Parsing only the likely lines: sessions run to tens of MB.
            if last in line and json.loads(line).get("id") == last:
                return "".join(kept)
    raise ValueError("the entry to fork at is not in the session")


def pi_session_exists(session_id: Optional[str]) -> bool:
    """True iff ``session_id`` has a session JSONL in the resolved
    session dir — i.e. ``resume=session_id`` would really resume.

    The speaking daemon uses this to validate a persisted session id at
    startup and before each turn (the Claude preflight checks the SDK's
    path, which never holds pi sessions).
    """
    return _pi_session_file_exists(_resolve_session_dir(), (session_id or "").strip())


async def pi_session_to_resume(
    session_id: str,
    *,
    cwd: Optional[pathlib.Path],
    model: str,
    emit: Callable[..., Any],
) -> Optional[str]:
    """The pi session that goes on with ``session_id``, or None.

    That is the session itself, or a copy when the conversation has moved on in
    another harness. Only sessions of the same ``cwd`` are looked at. Off the
    event loop:
    transcripts run to tens of MB.
    """
    # How much history fits is read from the model registry.
    ensure_pi_models_json(emit=emit)
    found = await asyncio.to_thread(
        resume_in, "pi", session_id, cwd=cwd, model=_normalize_pi_model(model), emit=emit
    )
    return found or (session_id if pi_session_exists(session_id) else None)


def _thinking_to_pi_arg(level: Optional[ThinkingLevel]) -> str:
    if level is None or level == "off":
        return "off"
    return level


def _normalize_pi_model(model: str) -> str:
    """If the operator wrote ``gpt-5.3-codex`` (no provider prefix),
    prepend ``openai-codex/`` since "pi" backend implies the Codex
    subscription provider. Power users can override by writing
    ``<provider>/<model>`` directly in model.yml."""
    if "/" in model:
        return model
    return f"openai-codex/{model}"


# Map Alice's Claude-Code-style tool names to pi-coding-agent's
# lowercase tool names. WebFetch / WebSearch have no pi equivalent; the
# tool bridge serves them (see :mod:`kernels.harness_tools`).
_PI_TOOL_NAME_MAP: dict[str, Optional[str]] = {
    "Bash": "bash",
    "Read": "read",
    "Write": "write",
    "Edit": "edit",
    "Grep": "grep",
    "Glob": "find",  # closest pi equivalent
    "LS": "ls",
    "Ls": "ls",
    "WebFetch": None,  # not available in pi
    "WebSearch": None,  # not available in pi
    # Only when no in-process server provides it: a tiny native extension
    # with the same tool name, whose calls TurnRunner carries out.
    "mcp__alice__send_message": "send_message",
}

# Alice's instructions call this tool by its short name, and a small model takes
# that word for word. Where the tool bridge serves it, both names work
# (extensions/alice-bridge.js); everything behind pi sees only the long one.
_SEND_MESSAGE = "mcp__alice__send_message"

# signal-cli can hang; the model should hear about it rather than wait.
_BRIDGE_TOOL_TIMEOUTS = {"mcp__alice__send_message": 45.0}


# KernelSpec fields PiKernel cannot honor (Anthropic-SDK-only) and
# silently drops at argv-construction time. Listed here so the
# preflight check in :meth:`PiKernel.run` can warn the operator
# whenever a caller actually populates one — masking these on the
# pi backend is exactly the trap that hid the ``run_experiment``
# MCP-tool wiring bug from us for days. New Anthropic-only fields
# added to :class:`KernelSpec` should be appended here.
_PI_UNSUPPORTED_SPEC_FIELDS: tuple[str, ...] = ("permission_mode",)

# Hook events the tool bridge runs. Any other event in ``spec.hooks`` is
# reported as dropped. (PostToolUse only feeds mid-turn messages in, which
# on pi is the steer inbox's job.)
_PI_SUPPORTED_HOOKS = frozenset({"PreToolUse"})


def _summarize_dropped_value(value: Any) -> str:
    """Cheap, log-safe summary of a dropped field's value.

    Goal is "enough to identify what the operator passed" without
    dumping a 50KB hook table or an MCP server config into the event
    log. Collections report their length; everything else reports its
    type name.
    """
    if isinstance(value, (dict, list, tuple, set)):
        return f"{type(value).__name__}(len={len(value)})"
    return type(value).__name__


def _translate_tools(
    allowed: list[str],
    *,
    on_drop: Optional[Any] = None,
) -> list[str]:
    """Translate Claude tool names to pi names. Unknown names pass
    through lowercased so custom/extension tools (which the
    operator wrote in their pi-native form) still work. Returns
    [] when every requested tool dropped — caller treats that as
    "fall back to pi's default tool set".

    ``on_drop`` (optional) is called once per Claude-only tool name
    that has no pi equivalent (WebFetch, WebSearch, MCP tools). This
    gives :class:`PiKernel` a hook for emitting a visibility event so
    the Claude-code → pi-mono fallback (e.g. Jason's Max token
    exhausted) doesn't silently lose Web* access with no signal."""
    out: list[str] = []
    for name in allowed:
        if name in _PI_TOOL_NAME_MAP:
            mapped = _PI_TOOL_NAME_MAP[name]
            if mapped is not None:
                out.append(mapped)
            elif on_drop is not None:
                on_drop(name)
            continue
        if name.startswith("mcp__"):
            # MCP-backed tools without a direct name map silently drop
            # — pi has no MCP client. Report once so the operator can
            # spot a missing capability in the pi-mode trace.
            if on_drop is not None:
                on_drop(name)
            continue
        # Unknown name: lowercased pass-through. Either it's already
        # a pi-native name, or pi will reject it and the operator
        # gets a clear error.
        out.append(name.lower())
    return out


class PiKernel:
    """Drive one pi session to completion. Implements :class:`Kernel`."""

    def __init__(
        self,
        emitter: EventEmitter,
        *,
        correlation_id: Optional[str] = None,
        silent: bool = False,
        short_cap: int = 2000,
    ) -> None:
        self.emitter = emitter
        self.correlation_id = correlation_id
        self.silent = silent
        self._cap = short_cap
        # Mid-turn steering (see :mod:`kernels.pi.steer`). Attached by
        # the speaking TurnRunner for user-facing turns only.
        self._steer: Optional[PiSteerInbox] = None

    def attach_steer(self, inbox: Optional[PiSteerInbox]) -> None:
        """Wire a per-turn steering inbox into the next :meth:`run`.

        Loads ``extensions/steer-inbox.js`` into pi and points it at
        ``inbox.directory``; every pi event is fed to
        :meth:`PiSteerInbox.observe` so delivery is confirmed from pi's
        own user ``message_end``. The close-out turn never steers.
        """
        self._steer = inbox

    def _emit(self, event: str, **fields: Any) -> None:
        if self.silent:
            return
        if self.correlation_id is not None:
            fields.setdefault("turn_id", self.correlation_id)
        self.emitter.emit(event, **fields)

    def _warn_unsupported_fields(self, spec: KernelSpec) -> None:
        """Emit ``pi_spec_field_dropped`` once per Anthropic-only field
        the caller populated.

        Dropping a field pi has no equivalent for is fine; dropping it
        silently is the trap. The ``run_experiment`` MCP tool was wired into
        ``mcp_servers``, PiKernel ignored it, no signal surfaced, and
        thinking failed to call the tool for days. One event per
        populated drop-field gives the next victim something to grep
        for. See also :data:`_PI_UNSUPPORTED_SPEC_FIELDS`.
        """
        for field_name in _PI_UNSUPPORTED_SPEC_FIELDS:
            value = getattr(spec, field_name, None)
            if value is None or value == {} or value == [] or value == ():
                continue
            self._emit(
                "pi_spec_field_dropped",
                field=field_name,
                value_summary=_summarize_dropped_value(value),
            )
        for event in spec.hooks or {}:
            if event not in _PI_SUPPORTED_HOOKS:
                self._emit(
                    "pi_spec_field_dropped",
                    field=f"hooks.{event}",
                    value_summary=_summarize_dropped_value(spec.hooks[event]),
                )

    async def run(
        self,
        prompt: str,
        spec: KernelSpec,
        handlers: Optional[list[BlockHandler]] = None,
    ) -> KernelResult:
        prompt = settle_mentions(prompt, spec.cwd)
        # Warn loudly about KernelSpec fields PiKernel cannot honor.
        # Must fire BEFORE argv translation (and before the model
        # registry stage) so an operator who passed e.g. an MCP tool
        # config sees the drop event even if a subsequent stage
        # raises.
        self._warn_unsupported_fields(spec)
        # Stage the alice-managed pi model registry before pi reads
        # ``~/.pi/agent/models.json``. Idempotent + fail-soft — never
        # blocks the run, just emits a warning event on failure.
        ensure_pi_models_json(emit=self._emit)

        resume_id = (spec.resume or "").strip()
        if resume_id:
            found = await pi_session_to_resume(
                resume_id, cwd=spec.cwd, model=spec.model, emit=self._emit
            )
            if spec.fork_at and found not in (None, resume_id):
                spec = _dc_replace(spec, fork_at=None)  # a copy has ids of its own
            spec = _dc_replace(spec, resume=found or resume_id)

        handlers = list(handlers or [])
        translator = PiEventTranslator(
            self._emit,
            short_cap=self._cap,
            stream_partial=spec.stream_partial,
            # Owner-console trace turns: forward thinking_delta text live
            # (parity with AnthropicKernel). Without it a pi thinking step
            # stays empty until the block ends — minutes on local Qwen.
            stream_thinking=spec.stream_thinking,
        )

        try:
            if spec.max_seconds and spec.max_seconds > 0:
                async with asyncio.timeout(spec.max_seconds):
                    await self._launch(prompt, spec, translator, handlers)
            else:
                await self._launch(prompt, spec, translator, handlers)
        except PiTurnStalled as exc:
            # Inactivity watchdog: pi was already killed by the
            # transport's early-exit path. No close-out turn — a stall
            # usually means a wedged tool/backend, and another pi run
            # would just hit it again.
            self._emit(
                "turn_stalled",
                idle_seconds=int(exc.idle_seconds),
                window_seconds=exc.window_seconds,
                tool=exc.tool,
            )
            return translator.to_kernel_result(error="stalled", is_error=True)
        except asyncio.TimeoutError:
            self._emit("timeout", max_seconds=spec.max_seconds)
            # Convert the hard kill into a graceful handoff: fire ONE
            # short turn so the model can persist Step-5 + active-thread
            # state before the process exits. The main translator's
            # partial state is preserved — the close-out writes files
            # only, no kernel-result contamination. User-facing turns
            # opt out (``closeout_on_timeout=False``).
            if spec.closeout_on_timeout:
                await self._run_closeout(spec)
            return translator.to_kernel_result(error="timeout", is_error=True)
        except RuntimeError as exc:
            # Not signed in: pi exits before it starts, so there is no
            # errored message to translate. Same outcome as one, though.
            if _classify_plan_error(str(exc)) is None:
                raise
            self._emit("pi_backend_error", stop_reason="exit", message=str(exc))
            return translator.to_kernel_result(error=str(exc), is_error=True)

        return translator.to_kernel_result()

    async def _run_closeout(self, spec: KernelSpec) -> None:
        """Fire a short close-out turn after the main wake times out.

        Uses a fresh translator (silent — we don't need the output) so
        the main wake's partial state survives untouched for the caller.
        Any failure here (second timeout, pi subprocess exits non-zero,
        unexpected event-stream error) is swallowed and logged — the
        caller still gets ``error="timeout"`` and the outer s6
        ``WAKE_TIMEOUT`` is the ultimate backstop.
        """
        closeout_spec = _dc_replace(spec, max_seconds=_CLOSEOUT_MAX_SECONDS)
        # Silent translator — close-out output isn't surfaced to handlers
        # or the final KernelResult; it exists only to drive the pi
        # subprocess side effects (file writes) to completion.
        closeout_translator = PiEventTranslator(
            (lambda *a, **k: None), short_cap=self._cap
        )
        try:
            async with asyncio.timeout(_CLOSEOUT_MAX_SECONDS):
                await self._launch(
                    _CLOSEOUT_PROMPT,
                    closeout_spec,
                    closeout_translator,
                    [],
                    steer=False,
                )
            self._emit("closeout_ok", max_seconds=_CLOSEOUT_MAX_SECONDS)
        except asyncio.TimeoutError:
            self._emit("closeout_timeout", max_seconds=_CLOSEOUT_MAX_SECONDS)
        except Exception as exc:  # noqa: BLE001
            self._emit(
                "closeout_exception",
                type=type(exc).__name__,
                message=str(exc),
            )

    async def _launch(
        self,
        prompt: str,
        spec: KernelSpec,
        translator: PiEventTranslator,
        handlers: list[BlockHandler],
        *,
        steer: bool = True,
    ) -> None:
        """Build argv (no content) and run pi with ``prompt`` on stdin.

        Any file-backed content (the appended system prompt) lives in a
        private per-turn dir that is removed on pi's first event and,
        unconditionally, when this returns / raises / is cancelled.
        """
        async with self._open_bridge(spec) as bridge:
            await self._launch_bridged(
                prompt, spec, translator, handlers, bridge, steer=steer
            )

    @contextlib.asynccontextmanager
    async def _open_bridge(self, spec: KernelSpec) -> AsyncIterator[Optional[ToolBridge]]:
        """The run's tool bridge, or None when the spec needs neither
        Alice's tools, nor a gate, nor a stand-in for a Claude built-in."""
        servers = dict(spec.mcp_servers or {})
        gated = bool((spec.hooks or {}).get("PreToolUse"))
        extras = harness_server(
            spec.allowed_tools or [],
            hooks=spec.hooks,
            cwd=str(spec.cwd) if spec.cwd is not None else None,
        )
        if extras is not None:
            servers[HARNESS_SERVER] = extras.config
        if not servers and not gated:
            yield None
            return
        async with ToolBridge(
            servers,
            hooks=spec.hooks,
            allowed_tools=[*(spec.allowed_tools or []), *(extras.names if extras else [])],
            cwd=str(spec.cwd) if spec.cwd is not None else None,
            emit=self._emit,
            tool_timeouts=_BRIDGE_TOOL_TIMEOUTS,
        ) as bridge:
            yield bridge

    async def _launch_bridged(
        self,
        prompt: str,
        spec: KernelSpec,
        translator: PiEventTranslator,
        handlers: list[BlockHandler],
        bridge: Optional[ToolBridge],
        *,
        steer: bool,
    ) -> None:
        with _private_prompt_dir() as private:
            append_path: Optional[str] = None
            if spec.append_system_prompt:
                append_path = private.write(
                    "append-system-prompt.md", spec.append_system_prompt
                )
            cut_path: Optional[str] = None
            if spec.fork and spec.fork_at and spec.resume:
                rows = await asyncio.to_thread(
                    _session_until, _resolve_session_dir(), spec.resume, spec.fork_at
                )
                cut_path = private.write("fork.jsonl", rows)
            argv = self._build_argv(
                spec,
                steer=steer,
                append_system_prompt_path=append_path,
                bridge=bridge,
                fork_path=cut_path,
            )
            await self._drive(
                argv,
                spec,
                translator,
                handlers,
                prompt=prompt,
                on_first_event=private.cleanup,
                bridge=bridge,
            )

    async def _drive(
        self,
        argv: list[str],
        spec: KernelSpec,
        translator: PiEventTranslator,
        handlers: list[BlockHandler],
        *,
        prompt: str,
        on_first_event: Optional[Callable[[], None]] = None,
        bridge: Optional[ToolBridge] = None,
    ) -> None:
        cwd = str(spec.cwd) if spec.cwd is not None else None
        env: Optional[dict[str, str]] = None
        if _mcp_bridge_extension_path() in argv:
            # Point the JS bridge at the same config the kernel used.
            env = {
                **os.environ,
                _mcp_bridge.MCP_CONFIG_ENV: _mcp_bridge.resolve_config_path(),
            }
        steer = self._steer if _steer_extension_path() in argv else None
        if steer is not None:
            env = {**(env or os.environ), STEER_DIR_ENV: str(steer.directory)}
        if spec.env:
            env = {**(env or os.environ), **spec.env}
        if bridge is not None:
            env = {**(env or os.environ), **bridge.env}
        # No version checks or catalog downloads in the middle of a turn.
        env = {**(env or os.environ), "PI_OFFLINE": "1"}
        events = stream_pi_events(
            argv, cwd=cwd, env=env, stdin_data=prompt.encode("utf-8")
        )
        gate_reported = False
        watch = _StallWatch(
            spec.stall_seconds, spec.tool_stall_seconds, time.monotonic
        )
        async with contextlib.aclosing(events):
            while True:
                wait = watch.timeout()
                try:
                    if wait is None:
                        event = await anext(events)
                    else:
                        # Timing out cancels the pending read; the
                        # transport's finally then kills pi (#987).
                        event = await asyncio.wait_for(anext(events), wait)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    raise PiTurnStalled(
                        idle_seconds=time.monotonic() - watch.last,
                        window_seconds=watch.current_window(),
                        tool=watch.open_tool,
                    ) from None
                watch.observe(event)
                if (
                    bridge is not None
                    and not bridge.gate_ready
                    and not gate_reported
                    and event.get("type") not in _PRE_AGENT_EVENTS
                ):
                    gate_reported = True
                    self._emit("pi_bridge_missing", gated=bridge.gated)
                    if bridge.gated:
                        raise PiGateMissing(
                            "pi started without its permission gate; turn stopped"
                        )
                if (
                    bridge is not None
                    and bridge.gated
                    and event.get("type") == "tool_execution_end"
                    and not event.get("isError")
                    and not bridge.was_checked(event.get("toolCallId"))
                ):
                    self._emit("pi_gate_bypassed", tool=event.get("toolName"))
                    raise PiGateMissing(
                        "pi ran a tool without asking the permission gate; turn stopped"
                    )
                if event.get("toolName") == "send_message" and bridge is not None and _SEND_MESSAGE in bridge.tool_names:
                    event = {**event, "toolName": _SEND_MESSAGE}
                if on_first_event is not None:
                    # Pi has finished startup (system prompt files read,
                    # stdin consumed) before it emits anything.
                    on_first_event()
                    on_first_event = None
                if steer is not None:
                    steer.observe(event)
                await translator.handle(event, handlers)

    def _build_argv(
        self,
        spec: KernelSpec,
        *,
        steer: bool = True,
        append_system_prompt_path: Optional[str] = None,
        bridge: Optional[ToolBridge] = None,
        fork_path: Optional[str] = None,
    ) -> list[str]:
        """Flags, ids and paths only — NEVER prompt or user content.

        The prompt goes to pi on stdin and the appended system prompt
        as a private file path (see :meth:`_launch`); argv is readable
        by anyone who can list processes.
        """
        # Read PI_BIN dynamically so test fixtures + runtime env
        # changes (ALICE_PI_BIN) take effect without needing a
        # module reload of kernels.pi.kernel.
        argv: list[str] = [
            _transport_mod.pi_bin(),
            "--mode",
            "json",
            "-p",  # print mode; the prompt itself arrives on stdin
            "--no-skills",  # disable directory-based discovery
            # Only the extensions named below: nothing from ~/.pi, the
            # project, or pi's built-ins (codemode would let the model
            # reach tools this turn doesn't list).
            "--no-extensions",
        ]
        # Session persistence + resume. Pi natively stores one JSONL
        # per session under ``--session-dir``; ``--session <id>`` loads
        # a prior one. We pre-check for the file because pi exits 1
        # when the id doesn't match — the "fresh session" path has to
        # omit --session entirely so pi can mint a new uuid.
        session_dir = self._stage_session_dir()
        if session_dir is None:
            # Can't persist → keep today's ephemeral behavior. No
            # resume, no history saved. The daemon still passes
            # resume= on subsequent turns; without a dir we just
            # ignore it (and the drop event tells the operator why).
            argv.append("--no-session")
        else:
            argv.extend(["--session-dir", session_dir])
            resume_id = (spec.resume or "").strip()
            if resume_id:
                if _pi_session_file_exists(session_dir, resume_id):
                    if spec.fork:
                        argv.extend(["--fork", fork_path or resume_id])
                    else:
                        argv.extend(["--session", resume_id])
                else:
                    # First turn of a new session_id (or the JSONL
                    # was purged). Fresh session; translator captures
                    # the new id for the next turn's resume=.
                    self._emit(
                        "pi_resume_file_missing",
                        session_id=resume_id,
                        session_dir=session_dir,
                    )
        # Skill discovery: explicit --skill <rendered_dir> beats
        # pi's auto-discovery from cwd's .claude/skills (which would
        # find the same files, but being explicit avoids surprises
        # if cwd ever drifts from skills_cwd).
        if spec.cwd is not None:
            skills_dir = spec.cwd / ".claude" / "skills"
            if skills_dir.is_dir():
                argv.extend(["--skill", str(skills_dir)])

        # Translate Alice's Claude-Code-style tool names ("Bash",
        # "Read", ...) to pi's lowercase set ("bash", "read", ...).
        # If translation drops every name (e.g. all-WebFetch list)
        # don't pass --tools at all — that lets pi default to its
        # full built-in set rather than running with zero tools.
        # ``on_drop`` surfaces every Claude-only tool that has no pi
        # equivalent so the fallback trace shows exactly which
        # capabilities were lost — the Jason-Max-exhausted fallback
        # path used to drop WebFetch/WebSearch with no event.
        # HTTP MCP bridge: discover tools from the configured MCP
        # servers (cached ~60s) so their ``mcp__<server>__<tool>`` names
        # can join the --tools allowlist — pi filters extension tools
        # against it. No config → None → zero behavior change.
        bridge_names = self._discover_mcp_tools()

        own_names = bridge.tool_names if bridge is not None else []
        served = {*bridge_names, *own_names}
        if f"mcp__{HARNESS_SERVER}__WebFetch" in served:
            served.add("WebFetch")
        if f"mcp__{HARNESS_SERVER}__WebSearch" in served:
            served.add("WebSearch")

        def _on_tool_drop(name: str) -> None:
            if name in served:
                return  # served by the MCP bridge, not lost
            self._emit("pi_tool_dropped", tool=name)

        translated = _translate_tools(
            [n for n in spec.allowed_tools or [] if n not in own_names],
            on_drop=_on_tool_drop,
        )
        if "send_message" in translated:
            argv.extend(["--extension", _send_message_extension_path()])
        if steer and self._steer is not None and self._steer.active:
            argv.extend(["--extension", _steer_extension_path()])
        if bridge is not None:
            # Before the external bridge: its gate must see every call.
            argv.extend(["--extension", _alice_bridge_extension_path()])
        if bridge_names:
            argv.extend(["--extension", _mcp_bridge_extension_path()])
        if translated:
            translated.extend(
                n for n in [*own_names, *bridge_names] if n not in translated
            )
            if _SEND_MESSAGE in own_names:
                translated.append("send_message")
        if translated:
            argv.extend(["--tools", ",".join(translated)])

        argv.extend(["--model", _normalize_pi_model(spec.model)])
        argv.extend(["--thinking", _thinking_to_pi_arg(spec.thinking)])

        if append_system_prompt_path:
            # pi resolves an existing path to its file contents.
            argv.extend(["--append-system-prompt", append_system_prompt_path])

        # add_dirs: silently ignored. Anthropic's claude_agent_sdk
        # uses ``add_dirs`` to grant the agent extra read access
        # beyond cwd, but pi has no equivalent flag — its tools
        # default to whole-filesystem read access from the user
        # account, so skill bodies referencing absolute paths
        # (e.g. ~/alice-mind/...) still resolve via Read/Bash.
        # mcp_servers and the PreToolUse hook go through the tool
        # bridge; anything still unsupported is reported by
        # :meth:`_warn_unsupported_fields`.
        return argv

    def _discover_mcp_tools(self) -> list[str]:
        """Return bridged MCP tool names (empty when no config).

        Emits ``pi_mcp_bridge`` (server → tool count) when at least one
        server answered, and ``pi_mcp_server_unreachable`` per server
        that didn't. Never raises.
        """
        try:
            found = _mcp_bridge.discover()
        except Exception as exc:  # noqa: BLE001 — never break a turn
            self._emit(
                "pi_mcp_server_unreachable",
                server="*",
                error=f"{type(exc).__name__}: {exc}",
            )
            return []
        if found is None:
            return []
        for server, error in found.errors.items():
            self._emit("pi_mcp_server_unreachable", server=server, error=error)
        if found.tools:
            self._emit(
                "pi_mcp_bridge",
                config=found.config_path,
                servers={k: len(v) for k, v in found.tools.items()},
            )
        return found.tool_names

    def _stage_session_dir(self) -> Optional[str]:
        """Ensure the session JSONL directory exists and is writable.

        Returns the resolved dir path on success, or ``None`` on any
        filesystem failure (permission denied, read-only mount, …).
        Emits ``pi_session_dir_unavailable`` on failure so operators
        can grep for continuity drops. Callers fall back to
        ``--no-session`` when ``None`` is returned — we never crash
        a turn over missing persistence.
        """
        session_dir = _resolve_session_dir()
        try:
            pathlib.Path(session_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._emit(
                "pi_session_dir_unavailable",
                path=session_dir,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None
        return session_dir


def _send_message_extension_path() -> str:
    return str(resources.files("kernels.pi").joinpath("extensions", "send-message.js"))


def _mcp_bridge_extension_path() -> str:
    return str(resources.files("kernels.pi").joinpath("extensions", "mcp-bridge.js"))


def _alice_bridge_extension_path() -> str:
    return str(resources.files("kernels.pi").joinpath("extensions", "alice-bridge.js"))


def _steer_extension_path() -> str:
    return str(resources.files("kernels.pi").joinpath("extensions", "steer-inbox.js"))
