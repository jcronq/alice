"""AnthropicKernel — :class:`Kernel` impl backed by ``claude_agent_sdk``.

One SDK ``query()`` call, end-to-end, with observability. The kernel
is the smallest reusable unit of agent work: given a prompt, a
model, a tool allowlist, and an optional ``resume`` pointer, it
drives the SDK's async generator to completion, emits structured
events at every block boundary, and returns a
:class:`KernelResult`.

It knows NOTHING about:

- Signal, quiet hours, emergencies, surfaces, inner/notes, or the
  speaking daemon's producer/consumer queue.
- Session persistence across restarts (that's a handler's job — see
  :class:`BlockHandler`).
- Context compaction (also a handler).
- Bootstrap preambles, missed-reply detection, outbox gating.

It DOES handle:

- Building :class:`ClaudeAgentOptions` from a typed
  :class:`KernelSpec` (translating ``ThinkingLevel`` to the SDK's
  ``ThinkingConfig`` dict, wrapping ``append_system_prompt`` in the
  SDK's preset shape, etc.).
- Dispatching ``AssistantMessage`` blocks (text / tool_use /
  thinking) to observers + handlers.
- Emitting kernel-level events (``assistant_text``, ``tool_use``,
  ``thinking``, ``user_message``, ``result``, ``system``) via the
  shared :class:`EventEmitter`.
- Converting SDK message types (``ResultMessage``,
  ``SystemMessage``) to backend-agnostic
  :class:`TurnSummary` / :class:`SystemEvent` before calling
  handlers.
- Timeout wrapping (``max_seconds > 0``) and graceful cancellation.
- Catching + emitting ``exception`` events without swallowing them.

Handlers are the extension mechanism. A handler implements a
subset of :class:`BlockHandler` methods and gets called for each
relevant block before the kernel moves on. The speaking daemon
composes three handlers (session persistence, compaction armer,
CLI trace); the thinking hemisphere doesn't currently use any.

Design notes:

- Events carry an optional ``correlation_id`` — daemon uses
  turn_id; thinking wakes use wake_id. Passed once at construction.
- ``silent=True`` suppresses kernel-level event emission for
  internal turns (bootstrap preamble injection, compaction
  summaries). Handlers still fire — they may choose to observe
  silent turns or not.
- ``RuntimeError`` from the inner loop (rate_limit, SDK error,
  result is_error) propagates. The caller decides retry semantics.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import Any, AsyncIterator, Callable, Optional

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

try:  # StreamEvent ships with include_partial_messages (SDK >= 0.1.x).
    from claude_agent_sdk import StreamEvent
except ImportError:  # pragma: no cover — older SDK: partial streaming off
    StreamEvent = None  # type: ignore[assignment,misc]

from core import send_log, turn_failure
from core.events import EventEmitter
from core.mentions import plain_mentions, settle_mentions
from core.private_prompt import private_prompt_dir
from core.kernel.protocol import BlockHandler, dispatch_stream_delta
from core.kernel.types import (
    KernelResult,
    KernelSpec,
    StreamDelta,
    SystemEvent,
    ThinkingLevel,
    TurnSummary,
    UsageInfo,
)
from core.sdk_compat import _short
from core.turn_failure import ModelError

from ..session_import import resume_in


__all__ = ["AnthropicKernel", "SessionNotFoundError"]


class SessionNotFoundError(RuntimeError):
    """Claude Code did not take the session it was to resume. The speaking
    daemon knows this name: it starts a fresh one with a recap."""


#: How long to keep listening after a result we can't tie to our prompt.
#: The CLI starts on the queued prompt within milliseconds of such a
#: result, so silence for this long means the result was the answer.
UNMATCHED_RESULT_GRACE_S = 5.0


async def _own_turn_messages(
    prompt: str,
    options: ClaudeAgentOptions,
    *,
    on_prompt_start: Callable[[], None],
    on_unmatched_result: Callable[[ResultMessage], None],
    interrupted: asyncio.Event,
) -> AsyncIterator[Any]:
    """Yield the messages of one ``query()`` up to this prompt's result.

    Two things about the Claude CLI make "read until the stream closes"
    and "stop at the first result" both wrong:

    - After a result the CLI stays alive while a background command it
      started is running, then runs another model turn about it.
    - Resuming a session whose background command was cut off makes the
      CLI emit an empty result (``num_turns=0``) for the leftover task
      notification BEFORE it starts on our prompt.

    With a plain string prompt the SDK closes the CLI's stdin at that
    first result. Hooks and in-process MCP tools answer over stdin, so
    from then on the CLI rejects every tool call with "The user doesn't
    want to take this action right now".

    So: hold stdin open by streaming the prompt from a generator that
    doesn't finish, tag the prompt with a uuid, and have the CLI echo it
    (``--replay-user-messages``) when it starts on it. The first result
    after the echo is ours. Closing the query then ends the CLI.

    ``interrupted`` stops the turn: the CLI's own interrupt request (what
    ``ClaudeSDKClient.interrupt`` sends) goes down the same open stdin. It ends
    the API request and running tools at once, completes the transcript and
    answers with an error result, so the session can be resumed.
    """
    prompt_uuid = str(uuid.uuid4())

    async def _held_open_prompt() -> AsyncIterator[dict[str, Any]]:
        yield {
            "type": "user",
            "session_id": "",
            "message": {"role": "user", "content": prompt},
            "parent_tool_use_id": None,
            "uuid": prompt_uuid,
        }
        await interrupted.wait()
        yield {
            "type": "control_request",
            "request_id": f"interrupt-{prompt_uuid}",
            "request": {"subtype": "interrupt"},
        }
        await asyncio.Event().wait()  # until the SDK cancels us on close

    options = dataclasses.replace(
        options,
        extra_args={**(options.extra_args or {}), "replay-user-messages": None},
    )
    stream = query(prompt=_held_open_prompt(), options=options)
    started = False
    unmatched: Optional[ResultMessage] = None
    try:
        while True:
            try:
                async with asyncio.timeout(
                    None if unmatched is None else UNMATCHED_RESULT_GRACE_S
                ):
                    msg = await anext(stream)
            except StopAsyncIteration:
                if unmatched is not None:
                    yield unmatched
                return
            except TimeoutError:
                if unmatched is None:  # the SDK's own, not our grace
                    raise
                yield unmatched
                return
            if unmatched is not None:
                on_unmatched_result(unmatched)
                unmatched = None
            if (
                isinstance(msg, UserMessage)
                and getattr(msg, "uuid", None) == prompt_uuid
            ):
                started = True
                on_prompt_start()
                continue
            if isinstance(msg, ResultMessage):
                if not started and not msg.is_error:
                    unmatched = msg
                    continue
                yield msg
                return
            yield msg
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()


def _is_refused_request(msg: AssistantMessage) -> bool:
    """The API did not accept what was sent: a history it can't take, or one
    that is too long. Limits, sign-in and outages are something else."""
    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    return msg.error == "invalid_request" or "API Error: 400" in text or "Prompt is too long" in text


def _why_no_answer(msg: AssistantMessage) -> str:
    """The error code alone doesn't say: an answer that a safety filter stopped is an "invalid_request", too."""
    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    return turn_failure.classify(f"{getattr(msg, 'stop_reason', None)} {msg.error} {text}")


async def _plain_skill_args(
    input_data: dict[str, Any], tool_use_id: Optional[str], context: Any
) -> dict[str, Any]:
    """PreToolUse hook. A skill's text is loaded like a prompt, with the
    arguments in it, and those may repeat what somebody else wrote."""
    tool_input = input_data.get("tool_input") or {}
    args = tool_input.get("args")
    if not isinstance(args, str):
        return {}
    plain = plain_mentions(args, input_data.get("cwd") or None)
    if plain == args:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "args": plain},
        }
    }


def _thinking_to_sdk_dict(level: Optional[ThinkingLevel]) -> Optional[dict]:
    """Map our normalized :data:`ThinkingLevel` to the SDK's
    ``ThinkingConfig`` dict shape.

    Mapping preserves the previous default behaviour: callers that
    used to pass ``{"type": "adaptive", "display": "summarized"}``
    now pass ``"medium"`` and the dict is reconstructed here.
    """
    if level is None:
        return None
    if level == "off":
        # Explicitly disabled: omitting the flag leaves the CLI's own
        # default (adaptive thinking on current models) in force.
        return {"type": "disabled"}
    if level == "minimal":
        return {"type": "adaptive", "display": "minimal"}
    if level in ("low", "medium"):
        return {"type": "adaptive", "display": "summarized"}
    if level == "high":
        return {"type": "extended", "display": "summarized"}
    raise ValueError(f"unknown ThinkingLevel: {level!r}")


def _normalize_iter_usage(raw: Any) -> Optional[dict[str, int]]:
    """Pull the four canonical token counts off an AssistantMessage's
    per-call usage dict. Returns None for non-dicts so the iteration
    list stays clean."""
    if not isinstance(raw, dict):
        return None
    return {
        "input_tokens": int(raw.get("input_tokens") or 0),
        "output_tokens": int(raw.get("output_tokens") or 0),
        "cache_read_input_tokens": int(raw.get("cache_read_input_tokens") or 0),
        "cache_creation_input_tokens": int(raw.get("cache_creation_input_tokens") or 0),
    }


def _anthropic_usage_to_info(
    raw: Optional[dict],
    iterations: Optional[list[dict[str, int]]] = None,
) -> Optional[UsageInfo]:
    """Convert Anthropic's ``ResultMessage.usage`` dict + per-iteration
    usage list to :class:`UsageInfo`. Returns ``None`` if the source is
    missing or not a dict (errors before usage was emitted).

    ``iterations`` carries one normalized dict per AssistantMessage seen
    during the agent loop — last entry ≈ the prompt size on the final
    API call, which is the right input for context-pressure checks.
    """
    if not raw or not isinstance(raw, dict):
        return None
    return UsageInfo(
        input_tokens=int(raw.get("input_tokens") or 0),
        output_tokens=int(raw.get("output_tokens") or 0),
        cache_read_input_tokens=raw.get("cache_read_input_tokens"),
        cache_creation_input_tokens=raw.get("cache_creation_input_tokens"),
        total_tokens=raw.get("total_tokens"),
        iterations=iterations or None,
    )


def _usage_info_to_event_dict(usage: Optional[UsageInfo]) -> Optional[dict]:
    """Serialize :class:`UsageInfo` for the JSONL event log so
    aggregators (which expect Anthropic-shaped keys) keep working
    unchanged across both backends."""
    if usage is None:
        return None
    return dataclasses.asdict(usage)


class AnthropicKernel:
    """Drive one SDK ``query()`` to completion with observability +
    handlers. Implements the :class:`Kernel` Protocol.

    Usage::

        kernel = AnthropicKernel(emitter, correlation_id="turn-abc123")
        result = await kernel.run(
            prompt="hello",
            spec=KernelSpec(model=os.environ["ALICE_KERNEL_MODEL"], allowed_tools=["Bash"]),
            handlers=[SessionHandler(...)],
        )
    """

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
        self._answered = False  # the model said or did something in this run
        self._refused = False  # the API did not accept the request
        self._interrupted = asyncio.Event()

    def interrupt(self) -> None:
        """End the turn that is running (``end_on_result`` specs only). ``run``
        then returns with ``error="interrupted"``."""
        self._interrupted.set()

    def _emit(self, event: str, **fields: Any) -> None:
        if self.silent:
            return
        if self.correlation_id is not None:
            fields.setdefault("turn_id", self.correlation_id)
        self.emitter.emit(event, **fields)

    async def run(
        self,
        prompt: str,
        spec: KernelSpec,
        handlers: Optional[list[BlockHandler]] = None,
    ) -> KernelResult:
        prompt = settle_mentions(prompt, spec.cwd)
        handlers = list(handlers or [])
        resume_id = (spec.resume or "").strip()
        found: Optional[str] = None
        self._answered = self._refused = False
        if resume_id:
            # The id may be a session of another harness, or an older copy of
            # one that moved on there. Off the event loop: tens of MB.
            found = await asyncio.to_thread(
                resume_in,
                "claude-code",
                resume_id,
                cwd=spec.cwd,
                model=spec.model,
                emit=self._emit,
            )
            if spec.fork_at and found not in (None, resume_id):
                spec = dataclasses.replace(spec, fork_at=None)  # a copy has ids of its own
            spec = dataclasses.replace(spec, resume=found or resume_id)
        try:
            return await self._run_prompt(prompt, spec, handlers)
        except Exception as exc:
            # The CLI exits without a word when it has no such session or can't
            # read it. Once it has answered, a retry could do the work twice.
            if (
                resume_id
                and found != resume_id
                and not self._answered
                and (self._refused or type(exc).__name__ == "ProcessError")
            ):
                self._emit(
                    "resume_rejected",
                    session_id=spec.resume,
                    imported=found is not None,
                    error=type(exc).__name__,
                )
                raise SessionNotFoundError("Claude Code did not take this session") from exc
            raise

    async def _run_prompt(
        self, prompt: str, spec: KernelSpec, handlers: list[BlockHandler]
    ) -> KernelResult:
        # Persona / system-prompt fragment goes to the claude CLI as a
        # private 0600 file, never as argv text (see core.private_prompt).
        with private_prompt_dir() as private:
            append_path: Optional[str] = None
            if spec.append_system_prompt:
                append_path = private.write(
                    "append-system-prompt.md", spec.append_system_prompt
                )
            options = self._build_options(
                spec, append_system_prompt_path=append_path
            )
            return await self._run_with_options(prompt, spec, handlers, options)

    async def _run_with_options(
        self,
        prompt: str,
        spec: KernelSpec,
        handlers: list[BlockHandler],
        options: ClaudeAgentOptions,
    ) -> KernelResult:

        parts: list[str] = []
        session_id: Optional[str] = None
        usage_info: Optional[UsageInfo] = None
        duration_ms: Optional[int] = None
        cost_usd: Optional[float] = None
        is_error = False
        num_turns: Optional[int] = None
        # Per-AssistantMessage usage. Each AssistantMessage corresponds
        # to one internal API call inside the agent loop; the last
        # entry's prompt size is what the next turn would build on, so
        # downstream consumers (compaction trigger, viewer sidebar)
        # use ``iterations[-1]`` rather than the cumulative top-level
        # totals.
        iter_usages: list[dict[str, int]] = []

        last_entry: Optional[str] = None

        prompt_arg: Any = prompt
        stream_state = _StreamState()

        def _prompt_started() -> None:
            # Anything before this belonged to a leftover notification.
            parts.clear()
            iter_usages.clear()

        own_turn: Any = None
        if spec.end_on_result:
            own_turn = _own_turn_messages(
                prompt,
                options,
                on_prompt_start=_prompt_started,
                on_unmatched_result=lambda m: self._emit(
                    "result_skipped", num_turns=getattr(m, "num_turns", None)
                ),
                interrupted=self._interrupted,
            )

        async def _drive() -> None:
            nonlocal session_id, usage_info, duration_ms, cost_usd, is_error, num_turns, last_entry
            async for msg in own_turn or query(prompt=prompt_arg, options=options):
                if StreamEvent is not None and isinstance(msg, StreamEvent):
                    if spec.stream_partial:
                        await _fan_stream_event(
                            msg, stream_state, handlers, thinking=spec.stream_thinking
                        )
                    continue
                if isinstance(msg, AssistantMessage):
                    if getattr(msg, "error", None) == "rate_limit":
                        raise ModelError("claude rate_limit", turn_failure.LIMIT)
                    if getattr(msg, "error", None):
                        self._refused = _is_refused_request(msg)
                        raise ModelError(f"claude error: {msg.error}", _why_no_answer(msg))
                    self._answered = True
                    if not getattr(msg, "parent_tool_use_id", None):
                        last_entry = getattr(msg, "uuid", None) or last_entry
                    iter_norm = _normalize_iter_usage(getattr(msg, "usage", None))
                    if iter_norm is not None:
                        iter_usages.append(iter_norm)
                    for block in msg.content:
                        await self._dispatch_block(block, parts, handlers)
                        if (spec.thinking == "off" and isinstance(block, ThinkingBlock) and block.thinking.strip()
                                and not getattr(msg, "parent_tool_use_id", None)):
                            await _fan_update(block.thinking.strip(), handlers)
                elif isinstance(msg, UserMessage):
                    self._emit("user_message", content=_short(send_log.tool_result(msg.content), self._cap))
                    # Tool results arrive as ToolResultBlocks inside the
                    # follow-up user message. Surface each one as an
                    # on_tool_result boundary signal so consumers can close
                    # the tool span they opened on the matching on_tool_use.
                    if isinstance(msg.content, list):
                        for block in msg.content:
                            if isinstance(block, ToolResultBlock):
                                is_error = bool(block.is_error)
                                self._emit(
                                    "tool_result",
                                    id=block.tool_use_id,
                                    is_error=is_error,
                                    content=_short(send_log.tool_result(block.content), self._cap),
                                )
                                for h in handlers:
                                    await h.on_tool_result(
                                        block.tool_use_id, block.content, is_error
                                    )
                    for h in handlers:
                        await h.on_user_message(msg.content)
                elif isinstance(msg, ResultMessage):
                    session_id = msg.session_id
                    usage_info = _anthropic_usage_to_info(msg.usage, iter_usages)
                    duration_ms = getattr(msg, "duration_ms", None)
                    cost_usd = getattr(msg, "total_cost_usd", None)
                    is_error = msg.is_error
                    num_turns = getattr(msg, "num_turns", None)
                    self._emit(
                        "result",
                        session_id=msg.session_id,
                        num_turns=num_turns,
                        duration_ms=duration_ms,
                        total_cost_usd=cost_usd,
                        is_error=msg.is_error,
                        usage=_usage_info_to_event_dict(usage_info),
                    )
                    summary = TurnSummary(
                        session_id=session_id,
                        usage=usage_info,
                        duration_ms=duration_ms,
                        cost_usd=cost_usd,
                        is_error=is_error,
                        num_turns=num_turns,
                        raw=msg,
                        last_entry=last_entry,
                    )
                    for h in handlers:
                        await h.on_result(summary)
                    if msg.is_error and not self._interrupted.is_set():
                        detail = getattr(msg, "result", None) or "unknown"
                        raise ModelError(f"claude result error: {detail}")
                elif isinstance(msg, SystemMessage):
                    raw_data = msg.data or {}
                    filtered = _filter_system_data(raw_data, cap=self._cap)
                    self._emit("system", subtype=msg.subtype, data=filtered)
                    event = SystemEvent(subtype=msg.subtype, data=raw_data)
                    for h in handlers:
                        await h.on_system(event)

        try:
            if spec.max_seconds and spec.max_seconds > 0:
                async with asyncio.timeout(spec.max_seconds):
                    await _drive()
            else:
                await _drive()
        except asyncio.TimeoutError:
            self._emit("timeout", max_seconds=spec.max_seconds)
            return KernelResult(
                text="".join(parts),
                session_id=session_id,
                usage=usage_info,
                duration_ms=duration_ms,
                cost_usd=cost_usd,
                is_error=True,
                num_turns=num_turns,
                error="timeout",
            )
        finally:
            if own_turn is not None:
                await own_turn.aclose()

        return KernelResult(
            text="".join(parts).strip(),
            session_id=session_id,
            usage=usage_info,
            duration_ms=duration_ms,
            cost_usd=cost_usd,
            is_error=is_error,
            num_turns=num_turns,
            error="interrupted" if self._interrupted.is_set() and is_error else None,
        )

    async def _dispatch_block(
        self,
        block: Any,
        parts: list[str],
        handlers: list[BlockHandler],
    ) -> None:
        if isinstance(block, TextBlock):
            parts.append(block.text)
            self._emit("assistant_text", text=_short(block.text, self._cap))
            for h in handlers:
                await h.on_text(block.text)
        elif isinstance(block, ToolUseBlock):
            self._emit(
                "tool_use",
                name=block.name,
                input=_short(send_log.tool_input(block.name, block.input), self._cap),
                id=block.id,
            )
            for h in handlers:
                await h.on_tool_use(block.name, block.input, block.id)
        elif isinstance(block, ThinkingBlock):
            self._emit("thinking", text=_short(block.thinking, self._cap))
            for h in handlers:
                await h.on_thinking(block.thinking)

    def _build_options(
        self,
        spec: KernelSpec,
        *,
        append_system_prompt_path: Optional[str] = None,
    ) -> ClaudeAgentOptions:
        kwargs: dict[str, Any] = {
            "model": spec.model,
            "allowed_tools": spec.allowed_tools,
            # SDK default is 1MB, which dense tool-use turns blow through
            # (observed CLIJSONDecodeError 2026-04-26). 10MB is a generous
            # margin without unbounded memory exposure.
            "max_buffer_size": 10 * 1024 * 1024,
        }
        if spec.cwd is not None:
            kwargs["cwd"] = str(spec.cwd)
        if spec.mcp_servers is not None:
            kwargs["mcp_servers"] = spec.mcp_servers
        if spec.resume:
            kwargs["resume"] = spec.resume
        thinking_dict = _thinking_to_sdk_dict(spec.thinking)
        if thinking_dict is not None:
            kwargs["thinking"] = thinking_dict
        if spec.thinking in ("off", "low"):
            # Adaptive thinking's depth follows effort; "low" would
            # otherwise be identical to "medium" (same ThinkingConfig).
            # "off" needs it too: models flagged rejects_disabled_thinking
            # (claude-opus-5-5) make the CLI silently rewrite
            # ``--thinking disabled`` to adaptive, so effort is the only
            # knob that actually cuts thinking ("low" is the floor).
            kwargs["effort"] = "low"
        if spec.add_dirs:
            kwargs["add_dirs"] = [str(p) for p in spec.add_dirs]
        if spec.append_system_prompt:
            # Keep the Claude Code default system prompt (preset, no
            # ``append`` key → the SDK adds no flag) and append our
            # personae fragment from a private file. The SDK's
            # ``append: <str>`` shape would put the persona — including
            # the user's personal notes — into the CLI's argv, readable
            # via ``ps`` for the whole turn.
            if append_system_prompt_path is None:
                raise ValueError(
                    "append_system_prompt requires a private file path; "
                    "never pass it through argv"
                )
            kwargs["system_prompt"] = {"type": "preset", "preset": "claude_code"}
            kwargs["extra_args"] = {
                "append-system-prompt-file": append_system_prompt_path
            }
        if spec.resume and spec.fork:
            kwargs["fork_session"] = True
            if spec.fork_at:
                kwargs.setdefault("extra_args", {})["resume-session-at"] = spec.fork_at
        hooks = dict(spec.hooks or {})
        hooks["PreToolUse"] = [
            *(hooks.get("PreToolUse") or []),
            HookMatcher(matcher="Skill", hooks=[_plain_skill_args]),
        ]
        kwargs["hooks"] = hooks
        if spec.env:
            kwargs["env"] = dict(spec.env)
        if spec.permission_mode is not None:
            kwargs["permission_mode"] = spec.permission_mode
        if spec.stream_partial and StreamEvent is not None:
            kwargs["include_partial_messages"] = True
        return ClaudeAgentOptions(**kwargs)


async def _fan_update(text: str, handlers: list) -> None:
    """What she wrote right before a tool call. From Opus 5.5 on, more than a sentence or two there
    comes as a thinking block that holds a summary of it, not as text (Anthropic's docs: "progress
    updates"), and whoever shows only text loses it. With thinking "off" the CLI asks such models for
    ``display: updates``: reasoning is then always empty, so a block with words is one of these. With a
    level that asks for summaries of the reasoning the two can't be told apart, so there it isn't used.
    """
    for h in handlers:
        if (fn := getattr(h, "on_update", None)) is not None:
            await fn(text)


class _StreamState:
    """Per-run bookkeeping for mapping SDK StreamEvents to StreamDelta."""

    __slots__ = ("msg_seq",)

    def __init__(self) -> None:
        self.msg_seq = 0


async def _fan_stream_event(
    msg: Any, state: _StreamState, handlers: list, *, thinking: bool = False
) -> None:
    """Translate one raw Anthropic stream event into a :class:`StreamDelta`.

    Only top-level (non-subagent) content-block events are surfaced.
    ``thinking`` (``KernelSpec.stream_thinking``) additionally forwards
    ``thinking_delta`` text; without it reasoning stays metadata-only.
    Never raises — partial streaming is best-effort UX and must not
    perturb the turn.
    """
    try:
        if getattr(msg, "parent_tool_use_id", None):
            return
        ev = getattr(msg, "event", None) or {}
        etype = ev.get("type")
        if etype == "message_start":
            state.msg_seq += 1
            return
        idx = ev.get("index")
        key = f"a{state.msg_seq}:{idx}"
        delta: Optional[StreamDelta] = None
        if etype == "content_block_start":
            block = ev.get("content_block") or {}
            if block.get("type") in ("tool_use", "server_tool_use"):
                delta = StreamDelta(kind="tool_start", key=key, name=block.get("name"))
            elif block.get("type") in ("thinking", "redacted_thinking"):
                # Metadata only: the thinking text itself is never put
                # on a StreamDelta (it must not leave the daemon).
                delta = StreamDelta(kind="thinking_start", key=key)
        elif etype == "content_block_delta":
            d = ev.get("delta") or {}
            dtype = d.get("type")
            if dtype == "input_json_delta":
                delta = StreamDelta(kind="tool_input", key=key, delta=d.get("partial_json") or "")
            elif dtype == "text_delta":
                delta = StreamDelta(kind="text", key=key, delta=d.get("text") or "")
            elif dtype == "thinking_delta" and thinking:
                text = d.get("thinking") or ""
                if text:
                    delta = StreamDelta(kind="thinking", key=key, delta=text)
        elif etype == "content_block_stop":
            delta = StreamDelta(kind="block_end", key=key)
        elif etype == "message_stop":
            delta = StreamDelta(kind="message_end", key=f"a{state.msg_seq}:")
        if delta is not None:
            await dispatch_stream_delta(handlers, delta)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).debug("stream event mapping failed", exc_info=True)


# Fields we don't surface in system events — random uuids, ambient
# settings the trace doesn't need to repeat per turn, version strings,
# etc. Everything else flows through (and gets _short-truncated).
_SYSTEM_DATA_NOISE = {
    "type",  # redundant with event="system"
    "uuid",  # per-event random
    "analytics_disabled",
    "fast_mode_state",
    "apiKeySource",
    "output_style",
    "permissionMode",  # we control this
    "agents",  # long preset list
    "plugins",  # long preset list
    "memory_paths",  # private filesystem paths
}


def _filter_system_data(data: dict, *, cap: int) -> dict:
    """Drop noise + truncate large values so system events stay readable."""
    out: dict = {}
    for key, value in data.items():
        if key in _SYSTEM_DATA_NOISE:
            continue
        if isinstance(value, (list, dict)):
            # Compact summary — full lists/dicts blow up log size.
            if isinstance(value, list):
                out[key] = (
                    value[:20]
                    if all(isinstance(v, (str, int, float, bool)) for v in value)
                    else f"[{len(value)} items]"
                )
            else:
                out[key] = list(value.keys())[:30]
        elif isinstance(value, str):
            out[key] = _short(value, cap)
        else:
            out[key] = value
    return out
