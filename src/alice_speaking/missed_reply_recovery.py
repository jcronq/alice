"""Out-of-band send detection for the missed-reply guardrail.

Context: the missed-reply guardrail in :mod:`.missed_reply` fires
when a Signal-inbound turn ends without any ``send_message`` tool
call — the signal the turn runner emits as ``missed_reply``. When
the MCP ``send_message`` tool transport flakes mid-turn (recurring
pattern — see ``feedback_mcp_send_message_fallback`` and
``feedback_daemon_rpc_trips_missed_reply``), the model's documented
fallback is to ``curl`` the signal-cli JSON-RPC daemon at
``127.0.0.1:8080`` directly. The reply lands on Signal, but the
guardrail — which only watched for the MCP tool — concludes the
turn missed its reply and sends a stacked apology on top. Jason
sees two messages per turn: the real one and the canned "something
went wrong on my end" fallback.

This module is the second source of truth the guardrail checks
before firing the apology. Three advisory signals, cheapest first:

* :func:`has_oob_curl_send` scans the turn's captured tool calls
  for a Bash ``curl`` to the signal-cli JSON-RPC daemon whose
  payload targets the current inbound sender.
* :func:`has_logged_shell_send` matches a Bash ``notify`` (or a curl
  whose captured command was cut short) with a send to the sender in
  the outbound log.
* :func:`scan_signal_log_for_delivery_receipt` tails the signal-cli
  daemon log for a delivery receipt from the inbound sender that acks
  one of OUR message sends made during this turn — the recipient's
  phone acknowledging that it got the reply.

The receipt check used to accept any acked timestamp ``>= turn start``.
That was a false positive (turn ``b812a9c43245``, 2026-12-21): the
turn's own "received" emoji *reaction* goes out ~15 ms after turn
start, the recipient's phone acks reactions with delivery receipts
too, and the apology was suppressed though no reply was ever sent.
Receipts now only count when the acked timestamp is one the daemon's
signal client got back from a ``send`` RPC to this recipient during
the turn (``sent_timestamps``). Reactions, typing indicators and
earlier turns' sends are never in that set.

:func:`detect_oob_recovery` composes them and returns a structured
:class:`OutOfBandRecovery` or ``None``. A positive hit on any
suppresses the fallback. False negatives leak back into the
existing fallback path — which is the pre-fix behavior, so nothing
regresses when the signals are unreliable.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import pathlib
import re
from typing import Any, Collection, Iterable, Optional

from . import signal_outbound

log = logging.getLogger(__name__)


#: Last-N bytes of the signal-cli daemon log we scan per guardrail
#: fire. The log reaches ~25 MB in production; we only care about
#: recent entries that fall inside the turn window (≤ a few minutes
#: at the outside). 128 KB covers hundreds of envelopes with
#: comfortable headroom.
_LOG_TAIL_BYTES = 128 * 1024


#: Match the signal-cli JSON-RPC endpoint in a Bash ``curl`` blob.
#: The documented fallback in ``CLAUDE.md`` targets ``127.0.0.1:8080``
#: inside the alice container, but model-written variants may hit
#: ``localhost``, the container's published host port on
#: ``10.20.30.177:8080``, or ``host.docker.internal`` from a sibling
#: container. We keep the regex loose: the point is to *positively
#: identify a recovery*, not to police every curl.
_CURL_TARGET = re.compile(
    r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0"
    r"|host\.docker\.internal"
    r"|10\.20\.30\.177):8080/api/v1/rpc",
    re.IGNORECASE,
)
_METHOD_SEND = re.compile(r'"method"\s*:\s*"send"')
_NOTIFY = re.compile(r"(?:^|[\s;&|(/])notify\s")


def _is_shell(tc: dict[str, Any]) -> bool:
    # "Bash" from Claude Code, "bash" from pi.
    return str(tc.get("name") or "").lower() == "bash"


@dataclasses.dataclass(frozen=True)
class OutOfBandRecovery:
    """Structured evidence of an out-of-band signal-cli send.

    Returned by :func:`detect_oob_recovery` when the fallback-apology
    gate should stand down. The guardrail logs these fields in the
    ``guardrail_suppressed`` event so the audit trail shows *why*
    the guardrail stayed quiet.
    """

    source: str  # "tool_call" | "outbound_log" | "signal_log"
    detail: str  # short free-form note (tool index, log line timestamp, …)


def _tool_input_as_text(tc: dict[str, Any]) -> str:
    """Flatten a captured tool call's ``input`` dict to one text blob.

    :class:`ToolCaptureHandler` records inputs as truncated strings
    per key (see :func:`turn_runner._truncate_tool_input`). We concat
    the values so regex scans can inspect command / body / payload
    fields in a single pass, regardless of which Bash argument the
    model used.
    """
    inp = tc.get("input") or {}
    if not isinstance(inp, dict):
        return ""
    return " ".join(str(v) for v in inp.values())


def has_oob_curl_send(
    tool_calls: Iterable[dict[str, Any]],
    *,
    recipient: str,
) -> Optional[OutOfBandRecovery]:
    """Return evidence of a Bash ``curl`` to the signal-cli daemon.

    ``tool_calls`` is the ``last_tool_calls`` list the turn runner
    exposes (``[{name, id, input}, ...]``). ``recipient`` is the
    inbound Signal sender's E.164 number.

    We require all three signals to appear in the SAME Bash call's
    command blob: the RPC target, ``"method":"send"``, and the
    recipient number. Looser matches would risk conflating unrelated
    curls (health checks, ``receive`` polling, sends targeting a
    different sender from an earlier turn whose output lingered in
    scrollback).
    """
    if not recipient:
        return None
    for idx, tc in enumerate(tool_calls or ()):
        if not _is_shell(tc):
            continue
        blob = _tool_input_as_text(tc)
        if not blob:
            continue
        if not _CURL_TARGET.search(blob):
            continue
        if not _METHOD_SEND.search(blob):
            continue
        if recipient not in blob:
            continue
        return OutOfBandRecovery(
            source="tool_call",
            detail=f"Bash#{idx} matched recipient {recipient}",
        )
    return None


def has_logged_shell_send(
    tool_calls: Iterable[dict[str, Any]],
    *,
    recipient: str,
    since_ms: int,
    outbound_log_path: Optional[pathlib.Path],
) -> Optional[OutOfBandRecovery]:
    """Return evidence that a shell command this turn reached ``recipient``.

    Takes both a ``notify`` or signal-cli ``curl`` command from this turn
    and a delivered send in the outbound log since the turn began. The log
    alone isn't enough: Home Assistant and other scripts write to it too.
    """
    if outbound_log_path is None or not recipient:
        return None
    blobs = [_tool_input_as_text(tc) for tc in tool_calls or () if _is_shell(tc)]
    if not any(_NOTIFY.search(b) or _CURL_TARGET.search(b) for b in blobs):
        return None
    try:
        recent = signal_outbound.recent_external(
            recipient, path=pathlib.Path(outbound_log_path)
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("outbound log read failed: %s", exc)
        return None
    # The log keeps whole seconds.
    since = datetime.datetime.fromtimestamp(since_ms // 1000, datetime.timezone.utc)
    for rec in reversed(recent):
        source = str(rec.get("source") or "")
        if rec["_t"] >= since and not source.endswith("home-assistant"):
            return OutOfBandRecovery(
                source="outbound_log", detail=f"{source} send at {rec.get('ts')}"
            )
    return None


def scan_signal_log_for_delivery_receipt(
    log_path: Optional[pathlib.Path],
    *,
    sender: str,
    since_ms: int,
    sent_timestamps: Collection[int],
) -> Optional[OutOfBandRecovery]:
    """Return evidence of a Signal delivery receipt from ``sender``
    acking one of our own message sends from this turn.

    A receipt in the signal-cli daemon log looks like::

        {"envelope": {"source": "+15555550100", ...,
           "receiptMessage": {"isDelivery": true,
                              "timestamps": [1797310357937]}},
         "account": "+15555550110"}

    where ``timestamps`` are the message timestamps the recipient is
    acknowledging. A receipt only counts when an acked timestamp is in
    ``sent_timestamps`` (the ``send`` RPC timestamps our signal client
    recorded for this recipient during the turn) AND ``>= since_ms``.
    A bare time-window check is not enough: reactions and other sends
    near the turn boundary are acked too. Curl-fallback sends are
    covered by :func:`has_oob_curl_send` instead.

    ``log_path`` may be ``None`` (no signal log wired, e.g. in tests);
    the scan short-circuits to ``None`` without raising. An empty
    ``sent_timestamps`` also short-circuits — nothing we sent can be
    acked, so there is no reply to find.
    """
    if log_path is None or not sender:
        return None
    own = {int(t) for t in (sent_timestamps or ()) if int(t) >= since_ms}
    if not own:
        return None
    try:
        p = pathlib.Path(log_path)
        if not p.is_file():
            return None
        size = p.stat().st_size
        read_bytes = min(size, _LOG_TAIL_BYTES)
        with p.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            tail = fh.read()
    except OSError as exc:
        log.debug("signal-log tail read failed: %s", exc)
        return None
    # Byte-level split, decode line by line so a mid-char seek doesn't
    # blow up the whole scan. We iterate NEWEST-first (reversed) so a
    # fresh delivery receipt wins over any stale ones in the window.
    for raw in reversed(tail.splitlines()):
        try:
            line = raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        if sender not in line or "receiptMessage" not in line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        envelope = payload.get("envelope")
        if not isinstance(envelope, dict):
            continue
        if envelope.get("source") != sender:
            continue
        receipt = envelope.get("receiptMessage")
        if not isinstance(receipt, dict):
            continue
        if not receipt.get("isDelivery"):
            continue
        timestamps = receipt.get("timestamps") or []
        for ts in timestamps:
            if isinstance(ts, (int, float)) and int(ts) in own:
                return OutOfBandRecovery(
                    source="signal_log",
                    detail=(
                        f"delivery receipt from {sender} "
                        f"acking ts={int(ts)}"
                    ),
                )
    return None


def detect_oob_recovery(
    *,
    tool_calls: Iterable[dict[str, Any]],
    signal_log_path: Optional[pathlib.Path],
    recipient: str,
    turn_start_ms: int,
    sent_timestamps: Collection[int] = (),
    outbound_log_path: Optional[pathlib.Path] = None,
) -> Optional[OutOfBandRecovery]:
    """Composite detector — tool-call evidence first, log scans after.

    Cheapest signal first: the tool-call list is in-memory and the
    scan is a dozen dict lookups. The log scan is a bounded disk
    read, only reached when the tool-call check missed. Any
    match suppresses the apology; all missing means the turn
    truly produced no reply and the guardrail should fire.

    ``sent_timestamps`` are the Signal timestamps of messages the
    daemon's signal client sent to ``recipient`` since turn start
    (see ``SignalRPC.sent_message_timestamps``). Without them the
    receipt scan can never match.
    """
    tc_hit = has_oob_curl_send(tool_calls, recipient=recipient)
    if tc_hit is not None:
        return tc_hit
    shell_hit = has_logged_shell_send(
        tool_calls,
        recipient=recipient,
        since_ms=turn_start_ms,
        outbound_log_path=outbound_log_path,
    )
    if shell_hit is not None:
        return shell_hit
    return scan_signal_log_for_delivery_receipt(
        signal_log_path,
        sender=recipient,
        since_ms=turn_start_ms,
        sent_timestamps=sent_timestamps,
    )


__all__ = [
    "OutOfBandRecovery",
    "detect_oob_recovery",
    "has_logged_shell_send",
    "has_oob_curl_send",
    "scan_signal_log_for_delivery_receipt",
]
