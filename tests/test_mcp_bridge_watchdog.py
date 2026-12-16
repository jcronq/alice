"""MCP bridge watchdog: marker detection + post-hoc sentinel-drop.

Pins the fix for the 2026-11+ MCP transport-interrupt flake. The
in-process ``claude``-CLI-to-MCP-server bridge drops after sustained
healthy stretches; starting in 2026-11 the Claude Agent SDK stopped
raising "Stream closed" and instead returned per-tool ``is_error=True``
results with content "The tool call was interrupted before a result was
received." The pre-fix watchdog in ``PR #523`` only matched the legacy
"Stream closed" marker, so the modern shape silently rode through — see
``cortex-memory/research/2026-04-26-mcp-transport-flake.md``, update for
2026-11-20.

These tests pin:

1. ``_is_bridge_down_text`` recognizes both the legacy and the modern
   wire markers (and tolerates non-string content).
2. :class:`BridgeInterruptHandler` records the triggering marker on an
   ``is_error=True`` tool result and ignores ``is_error=False`` results
   plus unrelated error content.
3. The handler collapses N interrupts to one recorded trigger per marker
   instance (so a loud turn still drops exactly one sentinel).
"""

from __future__ import annotations

import pytest

from alice_speaking import turn_runner


LEGACY_MARKER = "Stream closed at sendRequest (whatever)"
MODERN_CONTENT = (
    "The tool call was interrupted before a result was received. "
    "It may or may not have completed on the server — verify before "
    "assuming it succeeded, and retry if needed."
)


# ---------------------------------------------------------------------------
# _is_bridge_down_text
# ---------------------------------------------------------------------------


def test_is_bridge_down_text_legacy_marker() -> None:
    assert turn_runner._is_bridge_down_text(LEGACY_MARKER) is True


def test_is_bridge_down_text_modern_marker() -> None:
    assert turn_runner._is_bridge_down_text(MODERN_CONTENT) is True


def test_is_bridge_down_text_unrelated_error() -> None:
    assert (
        turn_runner._is_bridge_down_text("ToolExecutionError: bad input")
        is False
    )


def test_is_bridge_down_text_none_and_empty() -> None:
    assert turn_runner._is_bridge_down_text(None) is False
    assert turn_runner._is_bridge_down_text("") is False


def test_is_bridge_down_text_non_string_content() -> None:
    # Tool-result content can arrive as a list of dict-blocks; the
    # helper must coerce via ``str()`` and still match.
    blocks = [{"type": "text", "text": MODERN_CONTENT}]
    assert turn_runner._is_bridge_down_text(blocks) is True


def test_is_bridge_down_text_marker_is_exported_alias() -> None:
    # The legacy constant stays live so PR #523-era callers / tests
    # that reach into the module still work.
    assert (
        turn_runner._WATCHDOG_BRIDGE_DOWN_MARKER
        == turn_runner._WATCHDOG_BRIDGE_DOWN_MARKERS[0]
    )
    assert "Stream closed" in turn_runner._WATCHDOG_BRIDGE_DOWN_MARKERS
    assert any(
        "tool call was interrupted" in m
        for m in turn_runner._WATCHDOG_BRIDGE_DOWN_MARKERS
    )


# ---------------------------------------------------------------------------
# BridgeInterruptHandler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handler_records_modern_interrupt() -> None:
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    await handler.on_tool_result(
        tool_use_id="toolu_test", content=MODERN_CONTENT, is_error=True
    )
    assert sink == [
        "tool call was interrupted before a result was received"
    ]


@pytest.mark.asyncio
async def test_handler_records_legacy_marker() -> None:
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    await handler.on_tool_result(
        tool_use_id="toolu_test", content=LEGACY_MARKER, is_error=True
    )
    assert sink == ["Stream closed"]


@pytest.mark.asyncio
async def test_handler_ignores_success_results() -> None:
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    await handler.on_tool_result(
        tool_use_id="toolu_test",
        content="sent via current channel (12 chars)",
        is_error=False,
    )
    assert sink == []


@pytest.mark.asyncio
async def test_handler_ignores_unrelated_errors() -> None:
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    await handler.on_tool_result(
        tool_use_id="toolu_test",
        content="ToolExecutionError: HTTP 500 from signal-cli",
        is_error=True,
    )
    assert sink == []


@pytest.mark.asyncio
async def test_handler_handles_list_of_blocks() -> None:
    # Mirror the wire shape seen on some kernel paths — content is a
    # list of text blocks rather than a bare string.
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    await handler.on_tool_result(
        tool_use_id="toolu_test",
        content=[{"type": "text", "text": MODERN_CONTENT}],
        is_error=True,
    )
    assert sink == [
        "tool call was interrupted before a result was received"
    ]


@pytest.mark.asyncio
async def test_handler_accumulates_multiple_interrupts() -> None:
    # A single bad turn may produce many interrupted tool results; the
    # handler records each one. The ``run_turn`` consumer collapses to
    # one sentinel-write — verified in the ``turn_runner`` integration
    # by the single ``_write_watchdog_sentinel`` call per turn.
    sink: list[str] = []
    handler = turn_runner.BridgeInterruptHandler(sink)
    for i in range(4):
        await handler.on_tool_result(
            tool_use_id=f"toolu_test_{i}",
            content=MODERN_CONTENT,
            is_error=True,
        )
    assert len(sink) == 4
    assert set(sink) == {
        "tool call was interrupted before a result was received"
    }
