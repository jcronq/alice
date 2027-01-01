"""Tests for the out-of-band send-recovery pre-check on the
missed-reply guardrail.

Jason directive (2026-12-15): when the MCP ``send_message`` tool
transport flakes mid-turn and the model falls back to curling the
signal-cli JSON-RPC daemon directly, the guardrail must NOT stack
a canned apology on top of the reply the recipient already got.

This file pins three scenarios end-to-end plus unit coverage of the
detection helpers:

1. ``send_message`` fires normally → no guardrail, no surface, no
   recovery event (regression — existing behaviour untouched).
2. ``send_message`` skipped but a Bash ``curl`` to the signal-cli
   JSON-RPC daemon targeting the inbound sender was captured → no
   fallback send, ``guardrail_suppressed`` event, and a
   ``mcp-flake-recovered`` audit surface (NOT ``fault-detected``).
3. ``send_message`` skipped and no OOB evidence at all → fallback
   apology sent, ``fallback_reply_sent`` event, and a
   ``fault-detected`` surface (the pre-fix behaviour, preserved).

Plus unit tests on the detector module that cover the tool-call
scan, the signal-log tail scan, and the composite entry point.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking import daemon as daemon_module
from alice_speaking import missed_reply as missed_reply_module
from alice_speaking import missed_reply_recovery as recovery_module
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.infra.signal_rpc import SignalEnvelope
from alice_speaking.transports.signal import SignalEvent
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)


# --------------------------------------------------------------------- fakes
#
# Minimal copies of the fixtures in ``test_missed_reply_guardrail.py`` so
# the two files stay independent. If this fakes block ever grows a
# second user, lift it into a conftest fixture.


class FakeSignal:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(
        self, recipient: str, text: str, attachments: list[str] | None = None
    ) -> None:
        self.sent.append((recipient, text))

    async def start_typing(self, recipient: str) -> None:
        pass

    async def stop_typing(self, recipient: str) -> None:
        pass

    async def aclose(self) -> None:
        pass

    async def wait_ready(self, *a, **k) -> None:
        pass

    def receive(self):
        async def _empty():
            if False:
                yield  # type: ignore[unreachable]

        return _empty()


def _text(t: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=t)], model="claude-opus-4-7")


def _result(session: str) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=5,
        is_error=False,
        num_turns=1,
        session_id=session,
        usage={"input_tokens": 100},
        result=None,
    )


def _bash_tool_use(command: str, tool_id: str = "t-1") -> AssistantMessage:
    """Build an AssistantMessage carrying a Bash ToolUseBlock.

    The kernel fans ToolUseBlocks to ``ToolCaptureHandler.on_tool_use``,
    which appends them to ``TurnRunner._tool_capture`` — the same list
    the guardrail reads through ``last_tool_calls``. So this is enough
    to exercise the tool-call detection path end-to-end.
    """
    return AssistantMessage(
        content=[
            ToolUseBlock(id=tool_id, name="Bash", input={"command": command})
        ],
        model="claude-opus-4-7",
    )


def _patch_query(monkeypatch: pytest.MonkeyPatch, messages_fn) -> None:
    async def fake_query(*, prompt: str, options: Any):
        for m in messages_fn():
            yield m

    def outer(**kwargs):
        return fake_query(**kwargs)

    monkeypatch.setattr("kernels.anthropic.kernel.query", outer)


def _make_daemon(cfg, monkeypatch) -> SpeakingDaemon:
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kwargs: FakeSignal())
    return SpeakingDaemon(cfg)


def _read_events(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


JASON = "+15555550100"


# --------------------------------------------------------------------- unit tests


def test_has_oob_curl_send_matches_recipient_in_bash_command() -> None:
    """A Bash call that curls the signal-cli daemon with the inbound
    sender's number in the payload is detected as OOB evidence."""
    calls = [
        {
            "name": "Bash",
            "id": "t-1",
            "input": {
                "command": (
                    'curl -X POST http://127.0.0.1:8080/api/v1/rpc '
                    '-d \'{"jsonrpc":"2.0","method":"send",'
                    '"params":{"recipients":["+15555550100"]}}\''
                ),
            },
        },
    ]
    hit = recovery_module.has_oob_curl_send(calls, recipient="+15555550100")
    assert hit is not None
    assert hit.source == "tool_call"
    assert "+15555550100" in hit.detail


def test_has_oob_curl_send_requires_all_three_signals() -> None:
    """Bash calls that curl the daemon but DON'T target the inbound
    sender (e.g. curling a ``receive``, or a send to a different
    number) must NOT be treated as recovery evidence."""
    calls = [
        # Right endpoint + method, wrong recipient.
        {
            "name": "Bash",
            "id": "t-1",
            "input": {
                "command": (
                    'curl -X POST http://127.0.0.1:8080/api/v1/rpc '
                    '-d \'{"method":"send","params":{"recipients":["+15555550000"]}}\''
                ),
            },
        },
        # Right endpoint + recipient, wrong method.
        {
            "name": "Bash",
            "id": "t-2",
            "input": {
                "command": (
                    'curl -X POST http://127.0.0.1:8080/api/v1/rpc '
                    '-d \'{"method":"receive","params":{}}\' +15555550100'
                ),
            },
        },
    ]
    assert (
        recovery_module.has_oob_curl_send(calls, recipient="+15555550100") is None
    )


def test_has_oob_curl_send_skips_non_bash_calls() -> None:
    """Non-Bash tool calls (e.g. the MCP ``send_message`` tool itself,
    or a Read) carry no shell command, so they can't be OOB curl
    evidence even if the input blob happens to mention the recipient."""
    calls = [
        {"name": "send_message", "id": "t-1", "input": {"recipient": "+15555550100"}},
        {"name": "Read", "id": "t-2", "input": {"file_path": "/tmp/+15555550100"}},
    ]
    assert (
        recovery_module.has_oob_curl_send(calls, recipient="+15555550100") is None
    )


def test_scan_signal_log_detects_delivery_receipt(tmp_path) -> None:
    """A delivery receipt from the inbound sender dated inside the turn
    window is treated as recovery evidence, regardless of whether a
    tool-call hit was also present."""
    log_path = tmp_path / "signal-daemon.log"
    lines = [
        # Noise — different sender.
        json.dumps({"envelope": {"source": "+15555550000", "receiptMessage": {
            "isDelivery": True, "timestamps": [1_000_000_000_000],
        }}}),
        # The one we want — sender matches, timestamp inside window.
        json.dumps({"envelope": {"source": JASON, "receiptMessage": {
            "isDelivery": True, "timestamps": [1_797_310_357_937],
        }}}),
        # Noise — isDelivery=false (read receipt, not delivery).
        json.dumps({"envelope": {"source": JASON, "receiptMessage": {
            "isDelivery": False, "isRead": True, "timestamps": [1_797_310_357_937],
        }}}),
    ]
    log_path.write_text("\n".join(lines) + "\n")
    hit = recovery_module.scan_signal_log_for_delivery_receipt(
        log_path,
        sender=JASON,
        since_ms=1_797_310_000_000,
        sent_timestamps={1_797_310_357_937},
    )
    assert hit is not None
    assert hit.source == "signal_log"
    assert "1797310357937" in hit.detail


def test_scan_signal_log_ignores_pre_window_receipts(tmp_path) -> None:
    """A receipt whose acked timestamps all fall BEFORE ``since_ms``
    is an old delivery (prior turn, prior run), not evidence of a
    current-turn send."""
    log_path = tmp_path / "signal-daemon.log"
    lines = [
        json.dumps({"envelope": {"source": JASON, "receiptMessage": {
            "isDelivery": True, "timestamps": [1_000_000_000_000],
        }}}),
    ]
    log_path.write_text("\n".join(lines) + "\n")
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            log_path,
            sender=JASON,
            since_ms=1_797_310_000_000,
            sent_timestamps={1_000_000_000_000},
        )
        is None
    )


# Turn b812a9c43245 (2026-12-21): dispatch ``started`` = ...532.707,
# the turn's own "received" reaction went out at ...532.721, the
# context-checkpoint start was ...533.316, and Jason's phone acked the
# reaction. No reply was ever sent, yet the old ``ts >= since_ms``
# check suppressed the apology.
_B812_DISPATCH_START_MS = 1_797_862_532_707
_B812_REACTION_TS = 1_797_862_532_721
_B812_RECEIPT = json.dumps({
    "envelope": {
        "source": JASON, "sourceNumber": JASON, "sourceDevice": 1,
        "timestamp": 1_797_862_534_840,
        "receiptMessage": {
            "when": 1_797_862_534_840, "isDelivery": True, "isRead": False,
            "isViewed": False, "timestamps": [_B812_REACTION_TS],
        },
    },
    "account": "+15555550110",
})


def test_b812_receipt_for_reaction_after_dispatch_start_does_not_recover(
    tmp_path,
) -> None:
    """Regression: a receipt 0.6 s before the checkpoint start but after
    dispatch start, acking a timestamp we never ``send``-ed this turn,
    must NOT count as a reply."""
    log_path = tmp_path / "signal-daemon.log"
    log_path.write_text(_B812_RECEIPT + "\n")
    # No message sends this turn (the reaction is not a send).
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            log_path,
            sender=JASON,
            since_ms=_B812_DISPATCH_START_MS,
            sent_timestamps=set(),
        )
        is None
    )
    # Composite entry point, no curl either -> guardrail must fire.
    assert (
        recovery_module.detect_oob_recovery(
            tool_calls=[],
            signal_log_path=log_path,
            recipient=JASON,
            turn_start_ms=_B812_DISPATCH_START_MS,
            sent_timestamps=set(),
        )
        is None
    )


def test_receipt_for_other_send_in_window_does_not_recover(tmp_path) -> None:
    """Even with a real send this turn, a receipt acking a DIFFERENT
    timestamp (reaction / someone else's send) is not evidence."""
    log_path = tmp_path / "signal-daemon.log"
    log_path.write_text(_B812_RECEIPT + "\n")
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            log_path,
            sender=JASON,
            since_ms=_B812_DISPATCH_START_MS,
            sent_timestamps={_B812_REACTION_TS + 5_000},
        )
        is None
    )


def test_own_send_before_turn_start_does_not_recover(tmp_path) -> None:
    """A send from the previous turn (ts < turn start) is filtered even
    if the caller passes it in and the receipt acks it."""
    log_path = tmp_path / "signal-daemon.log"
    log_path.write_text(_B812_RECEIPT + "\n")
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            log_path,
            sender=JASON,
            since_ms=_B812_REACTION_TS + 1,
            sent_timestamps={_B812_REACTION_TS},
        )
        is None
    )


def test_receipt_acking_own_send_this_turn_recovers(tmp_path) -> None:
    """Positive case: the receipt acks a timestamp our signal client got
    back from a ``send`` during the turn (MCP reply that landed even
    though the tool transport flaked)."""
    log_path = tmp_path / "signal-daemon.log"
    log_path.write_text(_B812_RECEIPT + "\n")
    hit = recovery_module.detect_oob_recovery(
        tool_calls=[],
        signal_log_path=log_path,
        recipient=JASON,
        turn_start_ms=_B812_DISPATCH_START_MS,
        sent_timestamps={_B812_REACTION_TS},
    )
    assert hit is not None
    assert hit.source == "signal_log"
    assert str(_B812_REACTION_TS) in hit.detail


def test_scan_signal_log_missing_file_is_safe(tmp_path) -> None:
    """A missing log path returns ``None`` instead of raising — the
    detector is advisory and must never fail the turn loop."""
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            tmp_path / "does-not-exist.log",
            sender=JASON,
            since_ms=0,
            sent_timestamps={1},
        )
        is None
    )
    assert (
        recovery_module.scan_signal_log_for_delivery_receipt(
            None, sender=JASON, since_ms=0, sent_timestamps={1}
        )
        is None
    )


def test_detect_oob_recovery_prefers_tool_call_over_log(tmp_path) -> None:
    """When both signals are positive, the tool-call hit wins — it's
    the cheaper, more direct evidence (we literally saw the model
    issue the send)."""
    log_path = tmp_path / "signal-daemon.log"
    log_path.write_text(json.dumps({"envelope": {"source": JASON, "receiptMessage": {
        "isDelivery": True, "timestamps": [1_797_310_357_937],
    }}}) + "\n")
    calls = [{
        "name": "Bash",
        "id": "t-1",
        "input": {"command": (
            'curl -X POST http://127.0.0.1:8080/api/v1/rpc '
            '-d \'{"method":"send","params":{"recipients":["+15555550100"]}}\''
        )},
    }]
    hit = recovery_module.detect_oob_recovery(
        tool_calls=calls, signal_log_path=log_path,
        recipient=JASON, turn_start_ms=1_797_310_000_000,
        sent_timestamps={1_797_310_357_937},
    )
    assert hit is not None
    assert hit.source == "tool_call"


# --------------------------------------------------------------------- integration tests


def _oob_curl_msgs() -> list[Any]:
    """Model skips send_message and issues a Bash curl to signal-cli."""
    cmd = (
        'curl -X POST http://127.0.0.1:8080/api/v1/rpc '
        '-H "Content-Type: application/json" '
        '-d \'{"jsonrpc":"2.0","method":"send","id":"1",'
        '"params":{"account":"+15555550110",'
        '"message":"hi back","recipients":["+15555550100"]}}\''
    )
    return [_bash_tool_use(cmd, tool_id="t-curl"), _result("s-oob")]


def _no_reply_msgs() -> list[Any]:
    """send_message was called but nothing went out."""
    return [
        AssistantMessage(
            content=[
                ToolUseBlock(
                    id="t-send",
                    name="mcp__alice__send_message",
                    input={"recipient": "self", "message": "hi"},
                )
            ],
            model="claude-opus-4-7",
        ),
        _result("s-missed"),
    ]


def test_scenario_a_normal_send_short_circuits_before_guardrail(
    cfg, monkeypatch
) -> None:
    """Happy path: when ``_turn_did_send`` flips during a turn (the
    live-site effect of a successful MCP ``send_message`` dispatch),
    the ``handle_signal`` branch short-circuits before any guardrail
    code is reached — so the OOB recovery detector is NOT consulted
    on the happy path, no surface is written, and no suppression /
    fallback events fire.

    We exercise this structurally by stubbing the kernel turn to flip
    the flag, and by verifying the guardrail helper is unreachable
    (no signal-log read, no tool-call scan). The existing
    ``test_missed_reply_guardrail.py`` already covers the full
    happy-path integration against the real MCP bridge.
    """
    monkeypatch.delenv("ALICE_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(
        missed_reply_module, "resolve_instance_name", lambda: "main-alice"
    )
    d = _make_daemon(cfg, monkeypatch)

    async def fake_query(*, prompt: str, options: Any):
        for m in [_text("ack"), _result("s-happy")]:
            yield m

    def outer(**kwargs):
        return fake_query(**kwargs)

    monkeypatch.setattr("kernels.anthropic.kernel.query", outer)

    # Simulate the MCP send_message dispatch by flipping the flag the
    # moment the turn runs. We wrap ``_run_turn`` instead of monkey-
    # patching it so the normal state-reset still happens up front.
    orig_run_turn = d._run_turn

    async def run_and_mark(prompt, *, turn_id, outbound_recipient, silent=False):
        result = await orig_run_turn(
            prompt,
            turn_id=turn_id,
            outbound_recipient=outbound_recipient,
            silent=silent,
        )
        d._turn_did_send = True  # live-site effect of an MCP send landing
        return result

    monkeypatch.setattr(d, "_run_turn", run_and_mark)

    # Trip-wire: the OOB detector must not be consulted on the happy
    # path. If someone wires the guardrail inside an always-on branch,
    # this flips red.
    oob_calls: list[str] = []
    orig_detect = recovery_module.detect_oob_recovery

    def spy_detect(**kwargs):
        oob_calls.append("called")
        return orig_detect(**kwargs)

    monkeypatch.setattr(recovery_module, "detect_oob_recovery", spy_detect)
    monkeypatch.setattr(
        _dispatch_module.missed_reply_recovery_module,
        "detect_oob_recovery",
        spy_detect,
    )

    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=100, source=JASON, body="hi"),
        sender_name="Jason",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    # The guardrail (and thus the OOB detector) was never reached.
    assert oob_calls == [], (
        "OOB detector must not run on the happy path — "
        f"got {len(oob_calls)} call(s)"
    )
    # No surface written.
    surface_dir = pathlib.Path(cfg.mind_dir) / "inner" / "surface"
    assert not surface_dir.exists() or not list(surface_dir.glob("*.md"))
    # No guardrail-fired or suppression events. (Note: TurnRunner still
    # emits ``missed_reply`` whenever ``_turn_did_send`` is False at
    # turn-end; in a real happy-path turn the MCP send_message handler
    # flips the flag mid-stream so that event doesn't fire. We don't
    # assert on it here because this test flips the flag post-hoc —
    # the fallback-not-firing is the live contract we care about.)
    events = _read_events(cfg.event_log_path)
    kinds = {e["event"] for e in events}
    assert "fallback_reply_sent" not in kinds
    assert "guardrail_suppressed" not in kinds


def test_scenario_b_oob_curl_suppresses_fallback(cfg, monkeypatch) -> None:
    """MCP flake recovery: tool call fails to use send_message but a
    Bash curl to signal-cli targeting the inbound sender was captured.
    No fallback apology, ``guardrail_suppressed`` event fires, and the
    audit surface is ``mcp-flake-recovered`` (not ``fault-detected``)."""
    monkeypatch.delenv("ALICE_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(
        missed_reply_module, "resolve_instance_name", lambda: "main-alice"
    )
    d = _make_daemon(cfg, monkeypatch)
    _patch_query(monkeypatch, _oob_curl_msgs)

    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=200, source=JASON, body="ping"),
        sender_name="Jason",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    # Critically: the fallback apology was NOT stacked on top — Jason
    # only got the message he already received via curl. Signal
    # transport should see zero fallback sends.
    assert d.signal.sent == [], (
        f"Expected no fallback send after OOB recovery; got {d.signal.sent!r}"
    )

    # Surface was written with the recovered type, not fault-detected.
    surface_dir = pathlib.Path(cfg.mind_dir) / "inner" / "surface"
    surfaces = list(surface_dir.glob("*.md"))
    assert len(surfaces) == 1
    body = surfaces[0].read_text()
    assert "type: mcp-flake-recovered" in body
    assert "type: fault-detected" not in body
    assert "priority: info" in body
    assert "recovery_source: tool_call" in body
    # Filename carries the recovered tag too.
    assert "mcp-flake-recovered" in surfaces[0].name

    # Events: ``missed_reply`` still fires (turn runner always emits
    # it when _turn_did_send is False), but the guardrail suppressed
    # the fallback and logged why.
    events = _read_events(cfg.event_log_path)
    kinds = {e["event"] for e in events}
    assert "missed_reply" in kinds
    assert "fallback_reply_sent" not in kinds, (
        "fallback apology must NOT fire when OOB recovery is detected"
    )
    suppressed = [e for e in events if e["event"] == "guardrail_suppressed"]
    assert len(suppressed) == 1
    e = suppressed[0]
    assert e["reason"] == "out_of_band_send"
    assert e["recovery_source"] == "tool_call"
    assert e["recipient"] == JASON


def test_scenario_c_real_miss_fires_fallback(cfg, monkeypatch) -> None:
    """Regression check: when there's genuinely no reply (the send
    failed, no curl, no log receipt), the existing guardrail still fires and
    drops a ``fault-detected`` surface — the pre-fix behaviour is
    preserved for the non-recovery case."""
    monkeypatch.delenv("ALICE_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(
        missed_reply_module, "resolve_instance_name", lambda: "main-alice"
    )
    d = _make_daemon(cfg, monkeypatch)
    _patch_query(monkeypatch, _no_reply_msgs)

    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=300, source=JASON, body="?"),
        sender_name="Jason",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    # Fallback apology DID fire.
    assert len(d.signal.sent) == 1
    _, text = d.signal.sent[0]
    assert "without an answer" in text  # generic (non-grandparent) phrasing

    # Surface is the fault-detected flavour.
    surface_dir = pathlib.Path(cfg.mind_dir) / "inner" / "surface"
    surfaces = list(surface_dir.glob("*.md"))
    assert len(surfaces) == 1
    body = surfaces[0].read_text()
    assert "type: fault-detected" in body
    assert "type: mcp-flake-recovered" not in body

    # Events: both missed_reply and fallback_reply_sent. No suppression.
    events = _read_events(cfg.event_log_path)
    kinds = {e["event"] for e in events}
    assert "missed_reply" in kinds
    assert "fallback_reply_sent" in kinds
    assert "guardrail_suppressed" not in kinds


def test_recovered_surface_fields(cfg, monkeypatch, tmp_path) -> None:
    """The recovered surface writer stamps the recovery source/detail
    into the frontmatter so thinking can groom them into a count of
    MCP flake incidents without re-parsing the body."""
    surface_path = missed_reply_module.write_fault_surface(
        mind_dir=cfg.mind_dir,
        instance="main-alice",
        principal_id="jcronq",
        principal_display="Jason",
        original_sender=JASON,
        turn_id="turn-xyz",
        surface_type=missed_reply_module.SURFACE_TYPE_RECOVERED,
        recovery_source="tool_call",
        recovery_detail="Bash#0 matched recipient +15555550100",
    )
    assert surface_path is not None
    body = surface_path.read_text()
    assert "type: mcp-flake-recovered" in body
    assert "recovery_source: tool_call" in body
    assert "Bash#0 matched recipient +15555550100" in body
    # The filename carries the recovered tag — easy to grep/count.
    assert "mcp-flake-recovered" in surface_path.name


def test_scenario_d_receipt_for_reaction_does_not_suppress(
    cfg, monkeypatch
) -> None:
    """End-to-end b812a9c43245 regression: a delivery receipt from the
    sender acking a timestamp inside the turn window, but NOT one of our
    message sends (it's the "received" reaction), must not suppress the
    fallback apology."""
    import time as _time

    monkeypatch.delenv("ALICE_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(
        missed_reply_module, "resolve_instance_name", lambda: "main-alice"
    )
    d = _make_daemon(cfg, monkeypatch)
    _patch_query(monkeypatch, _no_reply_msgs)
    # Acked ts lands after turn start (pre-fix code accepted it).
    acked = int(_time.time() * 1000) + 60_000
    pathlib.Path(cfg.signal_log_path).write_text(json.dumps({"envelope": {
        "source": JASON, "receiptMessage": {
            "isDelivery": True, "timestamps": [acked],
        }}}) + "\n")

    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=400, source=JASON, body="hm"),
        sender_name="Jason",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    assert len(d.signal.sent) == 1, d.signal.sent
    kinds = {e["event"] for e in _read_events(cfg.event_log_path)}
    assert "fallback_reply_sent" in kinds
    assert "guardrail_suppressed" not in kinds


def test_scenario_e_receipt_for_own_send_suppresses(cfg, monkeypatch) -> None:
    """When the signal client recorded a send this turn and the
    recipient acked exactly that timestamp, the apology is suppressed."""
    import time as _time

    monkeypatch.delenv("ALICE_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(
        missed_reply_module, "resolve_instance_name", lambda: "main-alice"
    )
    d = _make_daemon(cfg, monkeypatch)
    _patch_query(monkeypatch, _no_reply_msgs)
    own_ts = int(_time.time() * 1000) + 60_000
    seen: list[tuple[str, int]] = []

    def fake_sent(recipient: str, since_ms: int) -> set[int]:
        seen.append((recipient, since_ms))
        return {own_ts} if own_ts >= since_ms else set()

    d.signal.sent_message_timestamps = fake_sent  # type: ignore[attr-defined]
    pathlib.Path(cfg.signal_log_path).write_text(json.dumps({"envelope": {
        "source": JASON, "receiptMessage": {
            "isDelivery": True, "timestamps": [own_ts],
        }}}) + "\n")

    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=500, source=JASON, body="hm"),
        sender_name="Jason",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    assert seen and seen[0][0] == JASON
    assert d.signal.sent == []
    suppressed = [
        e for e in _read_events(cfg.event_log_path)
        if e["event"] == "guardrail_suppressed"
    ]
    assert len(suppressed) == 1
    assert suppressed[0]["recovery_source"] == "signal_log"
