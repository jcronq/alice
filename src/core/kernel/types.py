"""Backend-agnostic types for the kernel layer.

Every Kernel impl (anthropic, pi) takes the SAME :class:`KernelSpec`,
returns the SAME :class:`KernelResult`, and feeds handlers the SAME
:class:`TurnSummary` + :class:`SystemEvent`. SDK-specific types
(Anthropic's ``ResultMessage``, pi's ``agent_end`` event) are
translated by each impl before crossing the abstraction boundary.

Adding a new backend means writing a translator from native types
to these dataclasses. Agent code (turn_runner, wake) never touches
backend types directly.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Any, Literal, Optional


__all__ = [
    "ThinkingLevel",
    "KernelSpec",
    "KernelResult",
    "UsageInfo",
    "TurnSummary",
    "SystemEvent",
]


# Normalized thinking-effort enum. Each Kernel impl translates to its
# native shape (Anthropic: ThinkingConfig dict; pi: --thinking flag).
ThinkingLevel = Literal["off", "minimal", "low", "medium", "high"]


@dataclass(frozen=True)
class UsageInfo:
    """Normalized token usage.

    Field names mirror Anthropic's wire format because existing
    event-log consumers (``viewer.aggregators._usage_breakdown``)
    parse those exact keys from JSONL. Pi-side usage dicts map to
    these names in :func:`kernels.pi.usage.pi_usage_to_info`.

    Top-level fields are cumulative across the agent loop's internal
    API calls (Claude Code aggregates them in ``ResultMessage.usage``).
    ``iterations``, when populated, carries one dict per internal call
    in order — useful for "post-turn context size" estimation, since
    ``iterations[-1]`` reflects the last call's prompt size rather
    than the sum-of-prompts across all calls. None for backends that
    don't expose per-call breakdowns.
    """

    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    iterations: Optional[list[dict[str, int]]] = None


@dataclass
class KernelSpec:
    """Inputs to one :meth:`Kernel.run` invocation. Backend-agnostic.

    Each Kernel impl translates the fields to its native option
    shape. Callers populate this dataclass using only the documented
    field types — never construct SDK-specific dicts here.

    ``mcp_servers`` is honored only by AnthropicKernel; PiKernel
    ignores it (pi has no built-in MCP).

    ``thinking`` is a normalized effort level; AnthropicKernel maps
    it to ``ThinkingConfig`` and PiKernel maps it to its
    ``--thinking`` flag.

    ``permission_mode`` is the SDK's permission gate (``default`` /
    ``acceptEdits`` / ``plan`` / ``bypassPermissions`` / ``dontAsk`` /
    ``auto``). ``None`` keeps the SDK default. Set
    ``"bypassPermissions"`` for sandboxed daemons that need the agent
    to Write/Edit outside the configured ``cwd`` + ``add_dirs`` surface
    without the harness blocking on a human-permission prompt it can
    never answer. Anthropic-specific; PiKernel ignores it and emits
    a ``pi_spec_field_dropped`` event when populated.
    """

    model: str
    allowed_tools: list[str] = field(default_factory=list)
    cwd: Optional[pathlib.Path] = None
    resume: Optional[str] = None
    max_seconds: int = 0  # 0 or negative = unbounded
    thinking: Optional[ThinkingLevel] = None
    append_system_prompt: Optional[str] = None
    mcp_servers: Optional[dict] = None  # Anthropic-specific; PiKernel ignores
    add_dirs: Optional[list[pathlib.Path]] = None
    # PreToolUse / PostToolUse / etc. hook registry. Supports tool-name
    # regex matching and modifying tool inputs. alice_speaking uses a
    # PreToolUse matcher on ``Task|Agent`` to intercept the SDK's
    # built-in sub-agent tool and detach work into asyncio background
    # tasks instead of blocking the parent turn. Anthropic-specific;
    # PiKernel ignores (and emits a ``pi_spec_field_dropped`` event).
    hooks: Optional[dict] = None
    # SDK permission gate — see class docstring. Anthropic-specific;
    # PiKernel ignores (and emits a ``pi_spec_field_dropped`` event).
    permission_mode: Optional[str] = None
    # Ask the backend for incremental stream deltas (text + tool-input
    # JSON) and surface them via ``on_stream_delta``. Off by default:
    # only turns with a live streaming client (CLI / WS) turn it on.
    # AnthropicKernel maps it to ``include_partial_messages``; PiKernel
    # always streams, so it only gates delta fan-out there.
    stream_partial: bool = False
    # Also stream reasoning text as ``StreamDelta(kind="thinking")``.
    # Off by default and only meaningful with ``stream_partial``: the
    # owner's alice-console opts in per message (``trace``) to render a
    # collapsible thinking + tool-call block. Every other turn keeps
    # thinking text inside the daemon.
    stream_thinking: bool = False
    # Inactivity watchdog (PiKernel only; other kernels ignore it).
    # ``stall_seconds`` > 0 aborts the run when the backend produced no
    # event at all (no delta, no tool start/end/progress, no message)
    # for that long. While a tool call is open the window is
    # ``tool_stall_seconds`` instead (a tool may legitimately run
    # silently; progress updates reset the clock). 0 = no watchdog.
    stall_seconds: int = 0
    tool_stall_seconds: int = 0
    # Run the wake close-out turn after a ``max_seconds`` timeout
    # (PiKernel). Thinking wakes want it; user-facing speaking turns
    # don't (its prompt writes wake/thread state files).
    closeout_on_timeout: bool = True
    # End the run at the result that answers this prompt, instead of
    # when the backend's stream closes. The Claude CLI keeps its stream
    # open while a background command it started is still running, which
    # would hold a user-facing turn (and every queued message) for as
    # long as the command takes. Off for workers and thinking wakes:
    # they may rely on resuming when their own background command ends.
    # AnthropicKernel only; the other kernels end with their process.
    end_on_result: bool = False
    # Extra environment for the agent's process (and so every tool call
    # it makes), merged over ``os.environ``. Speaking sets
    # ``ALICE_SPEAKING_TURN=1`` here so ``status-chat`` can tell its own
    # chat reply from a background worker's milestone post: workers run
    # in their own kernels with no ``env`` and don't inherit it.
    env: Optional[dict[str, str]] = None
    # Go on in a copy of ``resume`` with an id of its own; the session itself
    # stays as it is. ``fork_at``: the copy ends with this entry (the uuid of
    # an assistant message for Claude Code, an entry id for pi), so that a turn
    # which is running in the session at the moment isn't in it.
    fork: bool = False
    fork_at: Optional[str] = None


@dataclass
class KernelResult:
    """What :meth:`Kernel.run` returns. Backend-agnostic.

    ``text`` is the concatenated assistant text content. ``usage``
    is the normalized token-usage summary; may be ``None`` if the
    turn errored before producing one. ``cost_usd`` is ``None`` for
    subscription-billed backends (pi-codex via ChatGPT subscription
    can't surface a real USD cost). ``error`` is set on timeout or
    internal kernel error; the caller decides whether to retry.
    """

    text: str
    session_id: Optional[str]
    usage: Optional[UsageInfo]
    duration_ms: Optional[int]
    cost_usd: Optional[float]
    is_error: bool
    num_turns: Optional[int]
    error: Optional[str] = None  # "timeout" | None — extend as cases come up


@dataclass(frozen=True)
class TurnSummary:
    """``a turn just finished`` payload for handlers.

    Replaces backend-specific message types (Anthropic's
    ``ResultMessage``, pi's ``turn_end``) in
    :meth:`BlockHandler.on_result`. ``raw`` is the original backend
    object as an escape hatch — handlers should NOT rely on its
    shape; if you need a field, surface it on this dataclass.
    """

    session_id: Optional[str]
    usage: Optional[UsageInfo]
    duration_ms: Optional[int]
    cost_usd: Optional[float]
    is_error: bool
    num_turns: Optional[int]
    raw: Any = None
    # The turn's last entry in the session, where the backend tells it.
    last_entry: Optional[str] = None


@dataclass(frozen=True)
class SystemEvent:
    """System message normalized for handlers."""

    subtype: str
    data: dict


@dataclass(frozen=True)
class StreamDelta:
    """One incremental piece of an in-progress assistant block.

    Backend-agnostic view of Anthropic ``StreamEvent`` content-block
    events and pi ``message_update`` events. Delivered to handlers that
    define ``on_stream_delta`` (see :func:`core.kernel.protocol.
    dispatch_stream_delta`). Never authoritative: the completed block
    still arrives via ``on_text`` / ``on_tool_use``.

    ``kind``:
      - ``"tool_start"`` — a tool_use block opened; ``name`` set.
      - ``"tool_input"`` — ``delta`` is the next raw JSON fragment of
        that tool's input (concatenate in order).
      - ``"text"`` — ``delta`` is the next piece of assistant text.
      - ``"thinking_start"`` — a reasoning block opened. Metadata only:
        ``delta`` is always empty.
      - ``"thinking"`` — ``delta`` is the next piece of reasoning text.
        Emitted ONLY when ``KernelSpec.stream_thinking`` is set (the
        owner's console asked for a trace); otherwise thinking text
        never rides a StreamDelta.
      - ``"block_end"`` — the block identified by ``key`` closed.
      - ``"message_end"`` — the whole assistant message is there. If another
        one begins without it, the request broke off and is made again.

    ``key`` identifies the block within the turn (stable across its
    deltas, unique across assistant messages).
    """

    kind: str
    key: str
    name: Optional[str] = None
    delta: str = ""
