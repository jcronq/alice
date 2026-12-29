"""Translate pi-coding-agent JSONL events to Alice-shaped handler
calls + a final :class:`KernelResult`.

Event vocabulary mapping (see ``docs/refactor/09-spike-pi-coding-agent.md``):

| Pi event                       | Alice action                                 |
|--------------------------------|----------------------------------------------|
| ``session``                    | record session_id + cwd                      |
| ``agent_start``                | (no-op; lifecycle marker)                    |
| ``turn_start``                 | (no-op; lifecycle marker)                    |
| ``message_update`` text_delta  | accumulate text → ``on_text(delta)``         |
| ``message_update`` text_end    | (no-op; final block already accumulated)     |
| ``message_update`` thinking    | ``on_thinking(text)``                        |
| ``tool_execution_start``       | emit ``tool_use`` + ``on_tool_use(...)``     |
| ``tool_execution_end``         | emit ``tool_result`` + ``on_tool_result(...)``|
| ``tool_execution_update``      | ``tool_progress`` (metadata) + handlers'     |
|                                | optional ``on_tool_progress(...)``           |
| ``message_end`` (assistant)    | capture usage + cost from ``message.usage``  |
| ``turn_end``                   | last seen turn → fed to KernelResult         |
| ``agent_end`` / ``agent_settled`` | terminal; build KernelResult             |
| ``compaction_*``               | emit ``compaction`` event                    |
| ``auto_retry_*``               | emit ``auto_retry`` event                    |
| ``error``                      | raise RuntimeError(message)                  |
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core import send_log
from core.kernel import (
    BlockHandler,
    KernelResult,
    StreamDelta,
    SystemEvent,
    TurnSummary,
    UsageInfo,
)

from core.kernel.protocol import dispatch_stream_delta

from .usage import pi_usage_to_info


__all__ = ["PiEventTranslator", "PROGRESS_DETAIL_KEY", "progress_message"]


#: ``details`` key Alice's MCP bridge (extensions/mcp-bridge.js) sets on
#: ``onUpdate`` partial results carrying an MCP ``notifications/progress``
#: message. Only this field is ever forwarded off-box: other tools'
#: partial results (bash output, file text) are content and stay put.
PROGRESS_DETAIL_KEY = "alice_progress"

#: Cap on a forwarded progress message (it's a status line, not content).
_PROGRESS_MESSAGE_CAP = 120

#: Minimum seconds between two ``tool_progress`` emissions per tool call
#: without a message change (bash can stream an update per output line).
_PROGRESS_EMIT_INTERVAL_S = 5.0


def progress_message(partial: Any) -> Optional[str]:
    """Extract the bridge's metadata-only progress line from a pi
    ``tool_execution_update`` ``partialResult``; None for anything else."""
    if not isinstance(partial, dict):
        return None
    details = partial.get("details")
    if not isinstance(details, dict):
        return None
    prog = details.get(PROGRESS_DETAIL_KEY)
    if not isinstance(prog, dict):
        return None
    msg = prog.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return None
    msg = " ".join(msg.split())
    if len(msg) > _PROGRESS_MESSAGE_CAP:
        msg = msg[: _PROGRESS_MESSAGE_CAP - 1] + "…"
    return msg


# Truncation cap propagated from PiKernel.
_DEFAULT_CAP = 2000


def _short(value: Any, cap: int = _DEFAULT_CAP) -> Any:
    """Mirror :func:`core.sdk_compat._short` for stringification."""
    import json as _json

    try:
        text = (
            value
            if isinstance(value, str)
            else _json.dumps(value, default=str, ensure_ascii=False)
        )
    except Exception:  # noqa: BLE001
        text = str(value)
    if len(text) <= cap:
        return text
    return text[: cap - 1] + "…"


# Session bookkeeping with no counterpart in Alice (pi 1.x).
_QUIET_EVENTS = frozenset(
    {
        "queue_update",
        "entry_appended",
        "session_info_changed",
        "thinking_level_changed",
    }
)


@dataclass
class _State:
    parts: list[str] = field(default_factory=list)
    session_id: Optional[str] = None
    usage: Optional[UsageInfo] = None
    duration_ms: Optional[int] = None
    is_error: bool = False
    error_message: Optional[str] = None
    num_turns: int = 0
    finished: bool = False
    # First user-message timestamp (ms) — start of the wall clock.
    # Pi's session event has no timestamp; we use the first message
    # we see (typically the user prompt arriving) as t0.
    start_ms: Optional[int] = None
    # Last assistant message timestamp (ms), for duration calc.
    last_message_ms: Optional[int] = None
    # Assistant-message counter for StreamDelta keys (contentIndex
    # restarts at 0 in every assistant message).
    msg_seq: int = 0
    # toolCallId -> (last progress message, monotonic time emitted).
    progress: dict = field(default_factory=dict)


class PiEventTranslator:
    """Stateful processor for pi --mode json output.

    Constructed once per :meth:`PiKernel.run` call. Driven by the
    pi event loop; each event in turn invokes the right handler
    methods and updates internal state. Call :meth:`to_kernel_result`
    once the stream is drained (or a timeout fires).
    """

    def __init__(
        self,
        emit: Callable[..., None],
        *,
        short_cap: int = _DEFAULT_CAP,
        stream_partial: bool = False,
        stream_thinking: bool = False,
    ) -> None:
        self._emit = emit
        self._cap = short_cap
        self._stream_partial = stream_partial
        # Forward thinking_delta text (owner console trace only).
        self._stream_thinking = stream_thinking
        self._state = _State()

    @property
    def session_id(self) -> Optional[str]:
        return self._state.session_id

    @property
    def is_error(self) -> bool:
        return self._state.is_error

    async def handle(
        self,
        event: dict,
        handlers: list[BlockHandler],
    ) -> None:
        kind = event.get("type")
        if kind == "session":
            self._state.session_id = event.get("id")
            self._emit(
                "system",
                subtype="pi.session",
                data={
                    "id": event.get("id"),
                    "cwd": event.get("cwd"),
                    "version": event.get("version"),
                },
            )
            sysev = SystemEvent(subtype="pi.session", data=dict(event))
            for h in handlers:
                await h.on_system(sysev)
            return

        if kind in ("agent_start", "turn_start"):
            return

        if kind == "message_start":
            # Framing marker; capture timestamp for duration calc but
            # don't emit (would be redundant with the more useful
            # message_end which has usage + final content).
            msg = event.get("message") or {}
            ts_ms = msg.get("timestamp")
            if isinstance(ts_ms, int) and self._state.start_ms is None:
                self._state.start_ms = ts_ms
            if msg.get("role") == "assistant":
                self._state.msg_seq += 1
            return

        if kind == "message_update":
            await self._handle_message_update(event, handlers)
            return

        if kind == "message_end":
            await self._handle_message_end(event, handlers)
            return

        if kind == "tool_execution_start":
            name = event.get("toolName") or "unknown"
            args = event.get("args") or {}
            tcid = event.get("toolCallId") or ""
            self._emit(
                "tool_use",
                name=name,
                input=_short(send_log.tool_input(name, args), self._cap),
                id=tcid,
            )
            for h in handlers:
                await h.on_tool_use(name, args, tcid)
            return

        if kind == "tool_execution_end":
            tcid = event.get("toolCallId") or ""
            result = event.get("result")
            is_error = bool(event.get("isError"))
            self._emit(
                "tool_result",
                id=tcid,
                is_error=is_error,
                content=_short(send_log.tool_result(result), self._cap),
            )
            for h in handlers:
                await h.on_tool_result(tcid, result, is_error)
            return

        if kind == "tool_execution_update":
            await self._handle_tool_update(event, handlers)
            return

        if kind == "turn_end":
            self._state.num_turns += 1
            return

        if kind in ("agent_end", "agent_settled"):
            # agent_end closes one low-level run; retries and compaction
            # may still follow it. agent_settled (1.x) is the real end.
            self._state.finished = True
            return

        if kind in _QUIET_EVENTS:
            return

        if kind in ("compaction_start", "compaction_end"):
            self._emit(
                "compaction",
                phase=kind,
                # Numbers only: ``result`` holds a summary of the whole
                # conversation, which has no place in the event log.
                **{
                    k: event[k]
                    for k in ("reason", "aborted", "willRetry", "errorMessage")
                    if k in event
                },
                **{
                    k: (event.get("result") or {})[k]
                    for k in ("tokensBefore", "estimatedTokensAfter")
                    if k in (event.get("result") or {})
                },
            )
            return

        if kind in (
            "auto_retry_start",
            "auto_retry_end",
            "summarization_retry_scheduled",
            "summarization_retry_attempt_start",
            "summarization_retry_finished",
        ):
            self._emit(
                "auto_retry",
                phase=kind,
                **{k: v for k, v in event.items() if k not in ("type",)},
            )
            return

        if kind == "error":
            self._state.is_error = True
            self._state.error_message = (
                event.get("message") or event.get("error") or "pi reported an error"
            )
            raise RuntimeError(f"pi error: {self._state.error_message}")

        # Unknown event type — emit verbatim under a "pi.unknown"
        # subtype so we can iterate on the translator without losing
        # diagnostics.
        self._emit(
            "system", subtype=f"pi.{kind}", data={"raw": _short(event, self._cap)}
        )

    async def _handle_tool_update(
        self, event: dict, handlers: list[BlockHandler]
    ) -> None:
        """A running tool reported progress. Metadata only: the tool
        name and (bridge-tagged tools only) a short status line such as
        ``waiting on ComfyUI · position 7`` — never ``partialResult``
        content. Throttled per tool call."""
        import time as _time

        tcid = str(event.get("toolCallId") or "")
        name = str(event.get("toolName") or "unknown")[:64]
        message = progress_message(event.get("partialResult"))
        now = _time.monotonic()
        last = self._state.progress.get(tcid)
        if last is not None and last[0] == message and now - last[1] < _PROGRESS_EMIT_INTERVAL_S:
            return
        self._state.progress[tcid] = (message, now)
        self._emit("tool_progress", id=tcid, name=name, message=message)
        for h in handlers:
            fn = getattr(h, "on_tool_progress", None)
            if fn is None:
                continue
            try:
                await fn(tcid, name, message)
            except Exception:  # noqa: BLE001 — progress is UX gravy
                import logging

                logging.getLogger(__name__).debug("on_tool_progress failed", exc_info=True)

    async def _handle_message_update(
        self, event: dict, handlers: list[BlockHandler]
    ) -> None:
        ame = event.get("assistantMessageEvent") or {}
        ame_kind = ame.get("type")
        if self._stream_partial:
            await self._fan_stream_delta(ame, handlers)
        if ame_kind == "text_delta":
            # Accumulate into KernelResult.text; defer event emission
            # to text_end so the trace + handlers see one
            # ``assistant_text`` per completed block (matching
            # AnthropicKernel's TextBlock semantic). Streaming
            # per-delta produced one node per ~3-character chunk in
            # the viewer — visually noisy without giving the operator
            # extra information.
            delta = ame.get("delta") or ""
            if delta:
                self._state.parts.append(delta)
        elif ame_kind == "text_end":
            content = ame.get("content") or ""
            if not content:
                return
            self._emit("assistant_text", text=_short(content, self._cap))
            for h in handlers:
                await h.on_text(content)
        elif ame_kind == "thinking_end":
            content = ame.get("content") or ""
            if not content:
                return
            self._emit("thinking", text=_short(content, self._cap))
            for h in handlers:
                await h.on_thinking(content)
        # text_start / thinking_start / thinking_delta are framing /
        # streaming markers; their content surfaces on the matching
        # _end event.

    async def _fan_stream_delta(self, ame: dict, handlers: list[BlockHandler]) -> None:
        """Surface pi's incremental text / tool-call deltas as
        :class:`StreamDelta`. Never raises (best-effort UX)."""
        try:
            kind = ame.get("type")
            idx = ame.get("contentIndex")
            key = f"p{self._state.msg_seq}:{idx}"
            delta: Optional[StreamDelta] = None
            if kind == "toolcall_start":
                # 1.x names the tool here; 0.71 carried it in ``partial``.
                name = ame.get("toolName")
                partial = ame.get("partial") or {}
                content = partial.get("content") if isinstance(partial, dict) else None
                if isinstance(content, list) and isinstance(idx, int) and 0 <= idx < len(content):
                    block = content[idx]
                    if isinstance(block, dict):
                        name = block.get("name")
                delta = StreamDelta(kind="tool_start", key=key, name=name)
            elif kind == "toolcall_delta":
                delta = StreamDelta(kind="tool_input", key=key, delta=ame.get("delta") or "")
            elif kind == "text_delta":
                delta = StreamDelta(kind="text", key=key, delta=ame.get("delta") or "")
            elif kind == "thinking_start":
                # Metadata only (no text): a reasoning block opened.
                # Qwen-class local models think for minutes before the
                # reply starts; clients show "thinking…" meanwhile.
                delta = StreamDelta(kind="thinking_start", key=key)
            elif kind == "thinking_delta" and self._stream_thinking:
                text = ame.get("delta") or ""
                if text:
                    delta = StreamDelta(kind="thinking", key=key, delta=text)
            elif kind in ("toolcall_end", "text_end", "thinking_end"):
                delta = StreamDelta(kind="block_end", key=key)
            if delta is not None:
                await dispatch_stream_delta(handlers, delta)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).debug("pi stream delta mapping failed", exc_info=True)

    async def _handle_message_end(
        self, event: dict, handlers: list[BlockHandler]
    ) -> None:
        msg = event.get("message") or {}
        if msg.get("role") != "assistant":
            return

        usage_dict = msg.get("usage")
        usage_info = pi_usage_to_info(usage_dict)
        if usage_info is not None:
            self._state.usage = usage_info

        ts_ms = msg.get("timestamp")
        if isinstance(ts_ms, int):
            if self._state.start_ms is None:
                self._state.start_ms = ts_ms
            self._state.last_message_ms = ts_ms

        # Derive duration: from the first message we saw (user prompt
        # if message_start fired, otherwise this assistant message)
        # to the assistant's terminal timestamp.
        if self._state.start_ms is not None and self._state.last_message_ms is not None:
            self._state.duration_ms = self._state.last_message_ms - self._state.start_ms

        # Backend error on the assistant message. Pi surfaces upstream
        # provider failures (ChatGPT usage-limit, auth revoked, model
        # unreachable, …) via ``stopReason=="error"`` + ``errorMessage``
        # on message_end, NOT via a top-level ``error`` event. If we
        # don't check this field the translator reports a successful
        # empty turn, the daemon emits ``missed_reply`` without a visible
        # reason, and the user sees dead silence. Observed on grand-Alice
        # 2026-11-23: three forwarded inbounds ate codex quota
        # (``You have hit your ChatGPT usage limit``) and produced zero
        # signal_sends. Set is_error + error_message on state so
        # :meth:`to_kernel_result` surfaces ``KernelResult.error``; the
        # turn_runner's error branch (and any downstream guardrail) can
        # then surface a human-visible fallback.
        stop_reason = msg.get("stopReason")
        error_message = msg.get("errorMessage")
        is_error = bool(stop_reason == "error" and error_message)
        if not is_error:
            # pi retried a failed request and this answer got through.
            self._state.is_error = False
            self._state.error_message = None
            if self._stream_partial:
                await dispatch_stream_delta(
                    handlers, StreamDelta(kind="message_end", key=f"p{self._state.msg_seq}:")
                )
        if is_error:
            self._state.is_error = True
            self._state.error_message = str(error_message)
            # Visible grep target for operators debugging silent-turn
            # outages. Separate from the ``result`` event so the trace
            # shows cause and effect side by side.
            self._emit(
                "pi_backend_error",
                stop_reason=stop_reason,
                message=str(error_message),
                session_id=self._state.session_id,
            )

        self._emit(
            "result",
            session_id=self._state.session_id,
            num_turns=self._state.num_turns + 1,
            duration_ms=self._state.duration_ms,
            total_cost_usd=None,
            is_error=is_error,
            usage=self._usage_event_dict(),
            **({"error": self._state.error_message} if is_error else {}),
        )
        summary = TurnSummary(
            session_id=self._state.session_id,
            usage=usage_info,
            duration_ms=self._state.duration_ms,
            cost_usd=None,
            is_error=is_error,
            num_turns=self._state.num_turns + 1,
            raw=msg,
        )
        for h in handlers:
            await h.on_result(summary)

    def _usage_event_dict(self) -> Optional[dict]:
        if self._state.usage is None:
            return None
        import dataclasses

        return dataclasses.asdict(self._state.usage)

    def to_kernel_result(
        self, *, error: Optional[str] = None, is_error: bool = False
    ) -> KernelResult:
        # Caller-supplied error (e.g. "timeout" from PiKernel.run) wins
        # over the stream-captured one so the explicit timeout path keeps
        # its stable identifier. If the caller didn't pass an error, fall
        # back to whatever _handle_message_end captured (backend error on
        # a stopReason=="error" message) so KernelResult.error is never
        # a silent None when is_error is True.
        final_error = error if error is not None else self._state.error_message
        return KernelResult(
            text="".join(self._state.parts).strip(),
            session_id=self._state.session_id,
            usage=self._state.usage,
            duration_ms=self._state.duration_ms,
            cost_usd=None,
            is_error=is_error or self._state.is_error,
            num_turns=self._state.num_turns,
            error=final_error,
        )
