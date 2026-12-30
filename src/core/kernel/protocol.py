"""Kernel + BlockHandler Protocols.

The :class:`Kernel` Protocol is the contract every backend impl must
satisfy. Agent code (turn_runner, kernel_adapter, wake) depends ONLY
on this interface — never on a concrete impl. Use
:func:`core.kernel.factory.make_kernel` to construct the right
impl based on config.

The :class:`BlockHandler` Protocol takes only normalized types
(:class:`TurnSummary`, :class:`SystemEvent`) — no SDK leakage.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Protocol, runtime_checkable

from .types import KernelResult, KernelSpec, StreamDelta, SystemEvent, TurnSummary


_log = logging.getLogger(__name__)

__all__ = ["BlockHandler", "Kernel", "NullHandler", "dispatch_stream_delta"]


@runtime_checkable
class BlockHandler(Protocol):
    """Observe blocks and turn outcomes as a kernel runs.

    All methods are async so handlers can do I/O without blocking
    the event loop. Default impls live on :class:`NullHandler` —
    subclass and override only what matters.

    Backend-agnostic: handlers receive normalized types (str text,
    dict tool input, :class:`TurnSummary`, :class:`SystemEvent`).
    """

    async def on_text(self, text: str) -> None: ...
    async def on_tool_use(self, name: str, input: Any, id: str) -> None: ...
    async def on_tool_result(
        self, tool_use_id: str, content: Any, is_error: bool
    ) -> None: ...
    async def on_thinking(self, text: str) -> None: ...
    async def on_user_message(self, content: Any) -> None: ...
    async def on_result(self, summary: TurnSummary) -> None: ...
    async def on_system(self, event: SystemEvent) -> None: ...


class NullHandler:
    """No-op base class — subclass and override what you need."""

    async def on_text(self, text: str) -> None: ...
    async def on_tool_use(self, name: str, input: Any, id: str) -> None: ...
    async def on_tool_result(
        self, tool_use_id: str, content: Any, is_error: bool
    ) -> None: ...
    async def on_thinking(self, text: str) -> None: ...
    async def on_user_message(self, content: Any) -> None: ...
    async def on_result(self, summary: TurnSummary) -> None: ...
    async def on_system(self, event: SystemEvent) -> None: ...
    # Optional, NOT part of the BlockHandler Protocol (that stays
    # runtime-checkable for existing handlers): incremental deltas,
    # delivered only when ``KernelSpec.stream_partial`` is set.
    async def on_stream_delta(self, delta: StreamDelta) -> None: ...
    # Optional too, and only with thinking "off": what she wrote right before
    # a tool call, where the model gives a summary instead of the text.
    async def on_update(self, text: str) -> None: ...


async def dispatch_stream_delta(handlers: list, delta: StreamDelta) -> None:
    """Fan ``delta`` out to every handler that defines ``on_stream_delta``.

    Fail-safe: a raising handler is logged and skipped — stream deltas
    are UX gravy and must never break the kernel loop.
    """
    for h in handlers:
        fn = getattr(h, "on_stream_delta", None)
        if fn is None:
            continue
        try:
            await fn(delta)
        except Exception:  # noqa: BLE001
            _log.exception("on_stream_delta handler failed")


@runtime_checkable
class Kernel(Protocol):
    """Backend-agnostic kernel contract.

    Impls live in :mod:`kernels.anthropic.kernel` and
    :mod:`kernels.pi.kernel`. Agent code never instantiates these
    directly — call :func:`core.kernel.factory.make_kernel`.
    """

    async def run(
        self,
        prompt: str,
        spec: KernelSpec,
        handlers: Optional[list[BlockHandler]] = None,
    ) -> KernelResult: ...
