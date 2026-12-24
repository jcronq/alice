"""Signal sender-based dispatch — forward specific inbound Signal senders
to a peer Alice over A2A JSON-RPC instead of handling them locally.

Loaded from ``alice.config.json`` under ``signal.dispatch.forwards``:

    "signal": {
      "dispatch": {
        "forwards": [
          {
            "senders": ["+15555550103"],
            "target": "http://10.200.0.2:7878",
            "label": "grandparents-home"
          }
        ]
      }
    }

Each forward entry maps a set of Signal E.164 sender numbers to a
single A2A JSON-RPC endpoint. :meth:`SignalDispatchConfig.lookup`
returns the matching :class:`ForwardRule` or ``None`` for an
unknown sender.

:func:`build_forward_payload` builds the A2A ``SendMessage`` JSON-RPC
envelope and :func:`deliver_forward` gets it to the peer. The payload carries the original Signal sender
number, display name, millisecond timestamp, and dispatch label in
both the inner ``Message.metadata`` and the top-level
``params.metadata`` so the receiving A2A server can plumb the
sender identity through to its reply-routing logic.

Delivery has three outcomes, not two (:class:`Delivery`). A refused
connection means the peer never saw the message. A timeout after the
request went out means *we don't know*: the peer may have it and may
already be answering. In that case the message is only sent again to a
peer whose agent card says it recognises repeats
(:data:`FORWARD_DEDUP_EXTENSION`); any other peer could answer twice.

The transport fork lives in ``transports/signal.py::_produce`` —
forwarded senders never land on the local inbox, whatever the outcome:
tenant isolation requires that cross-household messages never cross
over, even on error. For the same reason nothing here logs or returns
message text, including error text the peer wrote (it may quote the
message back).
"""

from __future__ import annotations

import asyncio
import base64
import enum
import logging
import mimetypes
import os
import pathlib
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

import httpx

log = logging.getLogger(__name__)

# Agent-card extension a peer lists when it recognises a relayed Signal
# message it already has (same sender + timestamp), even across a restart,
# and answers it once.
FORWARD_DEDUP_EXTENSION = "urn:alice:a2a:signal-forward-dedup:v1"

_MESSAGE_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "urn:alice:signal-forward")

# Per-request limits. The peer acknowledges in milliseconds when it is
# awake; after days idle, on a loaded host, it can need many seconds.
CONNECT_TIMEOUT_S = 5.0
ACK_TIMEOUT_S = 45.0
CARD_TIMEOUT_S = 15.0
# Measured from when the message arrived. Nothing reached the peer: how long
# to keep trying before saying so (covers a restart on the other side).
UNREACHABLE_AFTER_S = 45.0
# Fate unknown: how long to keep asking a peer that recognises repeats.
UNCONFIRMED_AFTER_S = 150.0
_RETRY_DELAYS_S = (2.0, 4.0, 8.0, 15.0)

@dataclass(frozen=True)
class ForwardRule:
    """One sender-set → one A2A target. Immutable; built from
    ``alice.config.json`` via :func:`from_mapping`."""

    senders: frozenset[str]
    target: str
    label: str


@dataclass(frozen=True)
class SignalDispatchConfig:
    """Parsed ``signal.dispatch`` block. Empty tuple = feature off."""

    forwards: tuple[ForwardRule, ...] = ()

    def lookup(self, sender: str) -> Optional[ForwardRule]:
        """Return the first :class:`ForwardRule` containing ``sender``,
        or ``None``. Rules are scanned in declared order; operators are
        expected not to duplicate a sender across rules, but a dup
        silently picks the first entry rather than erroring."""
        for rule in self.forwards:
            if sender in rule.senders:
                return rule
        return None


class SignalDispatchConfigError(ValueError):
    """Raised on malformed ``signal.dispatch`` shape in alice.config.json."""


def _normalize_senders(raw: Iterable[Any], field_path: str) -> frozenset[str]:
    out: set[str] = set()
    for value in raw:
        if not isinstance(value, str):
            raise SignalDispatchConfigError(
                f"{field_path} entries must be strings "
                f"(got {type(value).__name__})"
            )
        stripped = value.strip()
        if stripped:
            out.add(stripped)
    return frozenset(out)


def from_mapping(data: Mapping[str, Any] | None) -> SignalDispatchConfig:
    """Parse the ``signal.dispatch`` sub-mapping from
    ``alice.config.json``. Missing / empty → empty config (feature
    off, local behaviour preserved)."""
    if not data:
        return SignalDispatchConfig()
    raw_forwards = data.get("forwards")
    if raw_forwards is None:
        return SignalDispatchConfig()
    if not isinstance(raw_forwards, list):
        raise SignalDispatchConfigError(
            f"signal.dispatch.forwards must be a list "
            f"(got {type(raw_forwards).__name__})"
        )
    rules: list[ForwardRule] = []
    for i, entry in enumerate(raw_forwards):
        if not isinstance(entry, Mapping):
            raise SignalDispatchConfigError(
                f"signal.dispatch.forwards[{i}] must be a mapping "
                f"(got {type(entry).__name__})"
            )
        senders_raw = entry.get("senders")
        if not isinstance(senders_raw, list) or not senders_raw:
            raise SignalDispatchConfigError(
                f"signal.dispatch.forwards[{i}].senders must be a non-empty list"
            )
        senders = _normalize_senders(
            senders_raw, f"signal.dispatch.forwards[{i}].senders"
        )
        if not senders:
            raise SignalDispatchConfigError(
                f"signal.dispatch.forwards[{i}].senders is empty after "
                f"stripping whitespace"
            )
        target = entry.get("target")
        if not isinstance(target, str) or not target.strip():
            raise SignalDispatchConfigError(
                f"signal.dispatch.forwards[{i}].target must be a non-empty string"
            )
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            raise SignalDispatchConfigError(
                f"signal.dispatch.forwards[{i}].label must be a non-empty string"
            )
        rules.append(
            ForwardRule(
                senders=senders,
                target=target.strip(),
                label=label.strip(),
            )
        )
    return SignalDispatchConfig(forwards=tuple(rules))


def _attachment_to_file_part(attachment: Any) -> dict[str, Any]:
    """Encode one Signal :class:`Attachment` as an A2A ``FilePart``.

    Accepts anything duck-typed with ``path`` (a filesystem path),
    ``content_type`` (MIME string, optional), and ``filename``
    (optional sender-supplied name). Reads the file bytes off disk
    and base64-encodes them inline — simplest cross-host transport,
    no shared filesystem assumption with the peer.

    The shape matches the v1 ``Part`` proto (``raw`` for inline bytes,
    ``media_type`` for MIME, ``filename`` for the sender-supplied name).
    The A2A SDK's ParseDict reads this directly off the JSON.
    """
    path = pathlib.Path(getattr(attachment, "path"))
    raw_bytes = path.read_bytes()
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    mime = getattr(attachment, "content_type", None) or ""
    if not mime:
        guessed, _ = mimetypes.guess_type(path.name)
        mime = guessed or "application/octet-stream"
    name = getattr(attachment, "filename", None) or path.name
    part: dict[str, Any] = {
        "raw": encoded,
        "media_type": mime,
    }
    if name:
        part["filename"] = name
    return part


def build_forward_payload(
    *,
    body: str,
    sender: str,
    sender_name: str,
    timestamp_ms: int,
    label: str,
    attachments: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Build a Google A2A ``message/send`` JSON-RPC envelope.

    Schema follows a2a-sdk ``SendMessageRequest`` /
    ``MessageSendParams``: one top-level ``message`` with a ``user``
    role and one text part plus one ``FilePart`` per attachment. We
    carry the Signal sender identity twice — on the inner
    ``Message.metadata`` (so the SDK preserves it on the Task) and
    on ``params.metadata`` (so a receiver inspecting the raw JSON-RPC
    envelope sees it without opening the Message). Both copies are
    identical; the receiver can read whichever is more convenient.

    Fire-and-forget: ``configuration.return_immediately=True`` tells
    the peer to return as soon as it accepts the task. Without this
    flag the peer blocks until its kernel turn reaches a terminal
    state (typically 15-60s), the forwarder times out, and the
    failure path (correctly) drops the envelope — but the sender
    sees that as a spurious "unreachable" notice even though the peer
    was actually processing fine. Keeps the forward path accurate.

    ``message_id`` is derived from the Signal sender and timestamp, so
    the same Signal message always carries the same id.
    """
    metadata = {
        "signal_sender": sender,
        "signal_sender_name": sender_name,
        "signal_timestamp": int(timestamp_ms),
        "dispatch_label": label,
    }
    parts: list[dict[str, Any]] = [
        {"text": body or ""},
    ]
    for att in attachments or ():
        try:
            parts.append(_attachment_to_file_part(att))
        except Exception as exc:  # noqa: BLE001
            # Don't let one unreadable attachment sink the whole
            # forward — keep the other parts and log so operators
            # see what dropped. Silent regression was Finding 2;
            # a visible drop is still better than hanging the turn.
            log.warning(
                "signal forward: skipping unreadable attachment "
                "(path=%s): %s",
                getattr(att, "path", "<unknown>"),
                exc,
            )
    return {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "SendMessage",
        "params": {
            "message": {
                "role": "ROLE_USER",
                "message_id": uuid.uuid5(
                    _MESSAGE_ID_NAMESPACE, f"{sender}|{int(timestamp_ms)}"
                ).hex,
                "parts": parts,
                "metadata": metadata,
            },
            "configuration": {"return_immediately": True},
            "metadata": metadata,
        },
    }


# ---------------------------------------------------------------------------
# HTTP delivery
#
# httpx — same client used by signal_rpc. Tests replace
# ``_default_http_post`` / ``_default_dedup_probe`` with fakes.


# Every A2A request must carry the protocol version it speaks. The SDK's
# server-side validator treats a missing ``A2A-Version`` header as
# ``0.3``; the v1 ``SendMessage`` handler then rejects it with
# JSON-RPC error -32009 inside an HTTP 200. That was the 2026-12-16..17
# grand-alice outage: every forward "succeeded" on our side and died
# in the peer's validator before reaching its executor.
A2A_VERSION_HEADER = "A2A-Version"
A2A_PROTOCOL_VERSION = "1.0"
FORWARD_HEADERS: dict[str, str] = {
    "Content-Type": "application/json",
    A2A_VERSION_HEADER: A2A_PROTOCOL_VERSION,
}

# Same header the A2A server resolves to a registered peer
# (``transports.a2a_client.PEER_TOKEN_HEADER``; kept local so this module
# doesn't import the a2a SDK). Without it every forward lands on the
# peer's unauthenticated catch-all, which the content filter always
# screens at the fail-closed default — the peer can't opt a trusted
# relay out of screening without exempting every anonymous caller.
PEER_TOKEN_HEADER = "x-alice-peer-token"


def forward_headers(token: Optional[str] = None) -> dict[str, str]:
    """Forward request headers, plus our peer token when we have one."""
    headers = dict(FORWARD_HEADERS)
    if token:
        headers[PEER_TOKEN_HEADER] = token
    return headers


def forward_token(cfg: Any = None) -> Optional[str]:
    """Outbound identity token for forwards: the parsed ``a2a-peers``
    identity token, else ``ALICE_A2A_IDENTITY_TOKEN`` from the env."""
    peers = getattr(cfg, "a2a_peers", None)
    tok = getattr(peers, "identity_token", None) or os.environ.get(
        "ALICE_A2A_IDENTITY_TOKEN"
    )
    return (tok or "").strip() or None


class A2AForwardRejected(RuntimeError):
    """The peer answered HTTP 200 but the JSON-RPC body is an error —
    the forward never reached the peer's executor."""

    def __init__(self, code: Any, message: str) -> None:
        super().__init__(f"peer rejected forward: JSON-RPC {code}: {message}")
        self.code = code
        self.rpc_message = message


class A2AForwardRefused(RuntimeError):
    """The peer took the request but ended the task without a turn."""

    def __init__(self, state: str) -> None:
        super().__init__(f"peer refused forward: {state}")
        self.state = state


class A2AForwardUnconfirmed(RuntimeError):
    """A 2xx answer that isn't an A2A result, so it confirms nothing."""


def _raise_unless_accepted(resp: Any) -> None:
    """Raise unless the body is a JSON-RPC result for a live task."""
    _raise_for_rpc_error(resp)
    try:
        result = resp.json()["result"]
        task = result.get("task") or result
        state = str((task.get("status") or {}).get("state") or "")
    except Exception as exc:  # noqa: BLE001 — any other shape = not our peer
        raise A2AForwardUnconfirmed("response is not an A2A result") from exc
    if state.upper().endswith(("FAILED", "REJECTED")):
        raise A2AForwardRefused(state)


def _raise_for_rpc_error(resp: Any) -> None:
    """Raise :class:`A2AForwardRejected` when the JSON-RPC response body
    carries an ``error`` member. A2A servers report protocol failures
    (version mismatch, invalid params, method not found) as HTTP 200 +
    JSON-RPC error, so ``raise_for_status`` alone can't see them."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 — non-JSON body = nothing to inspect
        return
    if isinstance(body, dict) and body.get("error") is not None:
        err = body["error"]
        if isinstance(err, dict):
            raise A2AForwardRejected(err.get("code"), str(err.get("message", "")))
        raise A2AForwardRejected(None, str(err))


async def post_forward(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    *,
    token: Optional[str] = None,
) -> Any:
    """POST one forward envelope on ``client`` and validate the reply.

    Raises ``httpx.HTTPStatusError`` on non-2xx,
    :class:`A2AForwardRejected` on a JSON-RPC error body,
    :class:`A2AForwardRefused` when the peer ended the task at once, and
    :class:`A2AForwardUnconfirmed` for any other answer. Split out of
    :func:`_default_http_post` so tests can drive it against an
    in-process ASGI app.
    """
    resp = await client.post(
        url.rstrip("/") + "/",
        json=payload,
        headers=forward_headers(token),
    )
    resp.raise_for_status()
    _raise_unless_accepted(resp)
    return resp


async def _default_http_post(
    url: str, payload: dict[str, Any], *, token: Optional[str] = None
) -> Any:
    """One POST. A2A JSON-RPC lives at the root of the target URL
    (``/``); trailing slashes are normalised in :func:`post_forward`."""
    timeout = httpx.Timeout(ACK_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await post_forward(client, url, payload, token=token)


async def fetch_dedup_support(
    client: httpx.AsyncClient, url: str, *, token: Optional[str] = None
) -> bool:
    """Does the peer's agent card say it recognises repeats?

    An answer without the extension — older code, an error page — is a no.
    Transport errors propagate: they are no answer at all.
    """
    resp = await client.get(
        url.rstrip("/") + "/.well-known/agent-card.json",
        headers=forward_headers(token),
    )
    if resp.status_code != 200:
        return False
    try:
        extensions = resp.json()["capabilities"].get("extensions") or []
        return any(e.get("uri") == FORWARD_DEDUP_EXTENSION for e in extensions)
    except Exception:  # noqa: BLE001 — not a card we understand
        return False


async def _default_dedup_probe(url: str, *, token: Optional[str] = None) -> bool:
    timeout = httpx.Timeout(CARD_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await fetch_dedup_support(client, url, token=token)


# ---------------------------------------------------------------------------
# Delivery


class Delivery(enum.Enum):
    DELIVERED = "delivered"
    #: The peer certainly does not have the message.
    NOT_DELIVERED = "not_delivered"
    #: The request went out and nothing confirmed or refused it.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryResult:
    outcome: Delivery
    #: What went wrong, from our own vocabulary (error class, status code).
    #: Never text supplied by the peer.
    detail: str = ""
    #: How often the request went out.
    sends: int = 0
    #: The peer recognises repeats, so sending again was safe.
    peer_dedups: bool = False


# Raised before any request bytes leave.
_NEVER_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.InvalidURL,
)
# JSON-RPC errors the A2A server raises while validating a request, before
# it hands the message on: parse error, invalid request, method not found,
# invalid params, unsupported operation / content type / extension / version.
# Others (internal error, invalid agent response) can come after it has.
_REFUSED_RPC_CODES = frozenset(
    {-32700, -32600, -32601, -32602, -32004, -32005, -32008, -32009}
)


def classify_failure(exc: BaseException) -> Delivery:
    """NOT_DELIVERED only when the peer certainly doesn't have the
    message; everything unrecognised is UNKNOWN."""
    if isinstance(exc, _NEVER_SENT + (A2AForwardRefused,)):
        return Delivery.NOT_DELIVERED
    if isinstance(exc, A2AForwardRejected):
        if exc.code in _REFUSED_RPC_CODES:
            return Delivery.NOT_DELIVERED
    elif isinstance(exc, httpx.HTTPStatusError):
        # A 5xx (or 408) can come from a proxy that already passed it on.
        status = exc.response.status_code
        if status < 500 and status != 408:
            return Delivery.NOT_DELIVERED
    return Delivery.UNKNOWN


def _describe_failure(exc: BaseException) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, A2AForwardRejected):
        return f"JSON-RPC error {exc.code if isinstance(exc.code, int) else '?'}"
    if isinstance(exc, A2AForwardRefused):
        return "refused by the peer"
    return type(exc).__name__


async def deliver_forward(
    *,
    rule: ForwardRule,
    payload: dict[str, Any],
    token: Optional[str] = None,
    received_at: Optional[float] = None,
    closing: Optional[asyncio.Event] = None,
) -> DeliveryResult:
    """Get one forward to the peer and say what is known about it.

    - Never sent (no connection): try again until ``UNREACHABLE_AFTER_S``.
      Safe with any peer.
    - Refused: NOT_DELIVERED at once.
    - Unknown: send the same message again, until ``UNCONFIRMED_AFTER_S``,
      but only while the peer's card lists :data:`FORWARD_DEDUP_EXTENSION`
      — and only if it already did *before* the first send. A peer updated
      in between took the first copy with code that kept no record of it.

    ``received_at`` (event-loop time) starts both clocks, so a queue of
    messages to a dead peer doesn't wait the full time for each one.
    ``closing`` ends the retrying early; cancellation returns what is
    known so far. Always returns, never raises. The caller MUST NOT handle
    the message locally on any outcome.
    """
    loop = asyncio.get_running_loop()
    start = loop.time() if received_at is None else received_at
    sends = 0
    unknown = False  # some send may have arrived
    recorded = False  # the peer keeps a record of what it takes in
    detail = ""

    def result(outcome: Delivery) -> DeliveryResult:
        return DeliveryResult(outcome, detail, sends, recorded)

    def so_far() -> DeliveryResult:
        return result(Delivery.UNKNOWN if unknown else Delivery.NOT_DELIVERED)

    attempt = 0
    try:
        while True:
            try:
                dedups: Optional[bool] = await _default_dedup_probe(
                    rule.target, token=token
                )
            except _NEVER_SENT as exc:
                dedups = None
                reachable = False
                detail = detail if unknown else _describe_failure(exc)
            except Exception:  # noqa: BLE001 — no answer; the send may still work
                dedups = None
                reachable = True
            else:
                reachable = True

            if unknown and dedups is False:
                return so_far()
            if reachable and (not unknown or dedups):
                if not unknown:
                    recorded = bool(dedups)
                sends += 1
                was_unknown, unknown = unknown, True
                try:
                    await _default_http_post(rule.target, payload, token=token)
                    detail = ""
                    return result(Delivery.DELIVERED)
                except Exception as exc:  # noqa: BLE001
                    refused = classify_failure(exc) is Delivery.NOT_DELIVERED
                    if refused:
                        # Says nothing about an earlier copy.
                        unknown = was_unknown
                    if isinstance(exc, _NEVER_SENT):
                        sends -= 1
                    if not (refused and was_unknown):
                        detail = _describe_failure(exc)
                    if refused and not isinstance(exc, _NEVER_SENT):
                        return so_far()
                if unknown and not recorded:
                    return so_far()

            limit = UNCONFIRMED_AFTER_S if unknown else UNREACHABLE_AFTER_S
            delay = _RETRY_DELAYS_S[min(attempt, len(_RETRY_DELAYS_S) - 1)]
            attempt += 1
            if loop.time() + delay > start + limit:
                return so_far()
            if await pause(delay, closing):
                return so_far()
    except asyncio.CancelledError:
        detail = detail or "interrupted by a shutdown"
        return so_far()


async def pause(delay: float, closing: Optional[asyncio.Event]) -> bool:
    """Sleep up to ``delay`` seconds; True when ``closing`` is set."""
    if closing is None:
        await asyncio.sleep(delay)
        return False
    try:
        await asyncio.wait_for(closing.wait(), max(0.0, delay))
    except asyncio.TimeoutError:
        return closing.is_set()
    return True


__all__ = [
    "Delivery",
    "DeliveryResult",
    "FORWARD_DEDUP_EXTENSION",
    "classify_failure",
    "deliver_forward",
    "fetch_dedup_support",
    "pause",
    "A2AForwardRefused",
    "A2AForwardUnconfirmed",
    "ForwardRule",
    "PEER_TOKEN_HEADER",
    "forward_headers",
    "forward_token",
    "SignalDispatchConfig",
    "SignalDispatchConfigError",
    "from_mapping",
    "build_forward_payload",
    "post_forward",
    "A2AForwardRejected",
    "FORWARD_HEADERS",
]
