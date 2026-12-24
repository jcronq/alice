"""End-to-end: signal_dispatch forwarder → real A2A server app → executor.

Regression for the 2026-12-16..17 grand-alice outage. The forwarder
POSTed v1 ``SendMessage`` without an ``A2A-Version`` header; the SDK's
validator read that as 0.3 and returned JSON-RPC -32009 inside an HTTP
200. The forwarder only checked the HTTP status, so main logged
"signal forward: ... local inbox skipped" while the peer dropped the
message before its executor ran. Nothing on either side flagged it.

These tests drive the real server app in-process (``httpx.ASGITransport``,
no socket) so the forwarder and the server's version contract can't
silently drift apart again.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from alice_speaking.infra import a2a_content_filter as cf
from alice_speaking.signal_dispatch import (
    A2AForwardRejected,
    build_forward_payload,
    post_forward,
)
from alice_speaking.transports.a2a import A2ATransport


class _AllowAll:
    async def classify(self, text):
        return cf.Verdict("allow", "none", 0.0)


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, event: str, **fields) -> None:
        self.emitted.append((event, fields))


def _transport(events: _Events | None = None) -> A2ATransport:
    return A2ATransport(
        port=0,
        host="127.0.0.1",
        principal_name="aimax-signal-relay",
        content_classifier=_AllowAll(),
        events=events,
    )


def _payload() -> dict:
    return build_forward_payload(
        body="test from Alice, ignore",
        sender="+15550000001",
        sender_name="Test Sender",
        timestamp_ms=1797527564699,
        label="grandparents-home",
    )


def _client(t: A2ATransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=t.build_app()),
        base_url="http://peer",
        timeout=5.0,
    )


@pytest.mark.asyncio
async def test_forward_reaches_peer_executor():
    """The forwarder's request must be accepted by the real server and
    land on the peer's daemon inbox with the Signal sender intact."""
    events = _Events()
    t = _transport(events)
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload())
        inbound = await asyncio.wait_for(t._inbox.get(), timeout=5.0)

    assert inbound.text == "test from Alice, ignore"
    assert inbound.metadata["signal_sender"] == "+15550000001"
    assert inbound.metadata["dispatch_label"] == "grandparents-home"
    assert any(name == "a2a_inbound_accepted" for name, _ in events.emitted)


@pytest.mark.asyncio
async def test_rpc_error_body_raises_instead_of_logging_success():
    """HTTP 200 + JSON-RPC error must surface as a failed forward."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "error": {"code": -32009, "message": "A2A version '0.3' is not supported"},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://peer"
    ) as client:
        with pytest.raises(A2AForwardRejected) as ei:
            await post_forward(client, "http://peer", _payload())
    assert ei.value.code == -32009


@pytest.mark.asyncio
async def test_peer_logs_protocol_drop(caplog):
    """A request the SDK rejects before the executor (no A2A-Version
    header → treated as 0.3) must be logged + emitted as a drop on the
    receiving side, with the forwarded sender for correlation."""
    events = _Events()
    t = _transport(events)
    caplog.set_level(logging.INFO, logger="alice_speaking.transports.a2a")
    async with _client(t) as client:
        resp = await client.post(
            "/", content=json.dumps(_payload()), headers={"Content-Type": "application/json"}
        )
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32009
    assert t._inbox.empty()

    drops = [f for name, f in events.emitted if name == "a2a_inbound_dropped"]
    assert len(drops) == 1
    assert drops[0]["reason"] == "protocol_error"
    assert drops[0]["signal_sender"] == "+15550000001"
    assert "a2a inbound dropped: reason=protocol_error" in caplog.text
    # Metadata only — message body never reaches the drop log.
    assert "test from Alice, ignore" not in caplog.text


@pytest.mark.asyncio
async def test_peer_logs_content_filter_drop():
    events = _Events()
    t = A2ATransport(port=0, host="127.0.0.1", content_classifier=None, events=events)
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload())
        for _ in range(50):
            if any(n == "a2a_inbound_dropped" for n, _ in events.emitted):
                break
            await asyncio.sleep(0.02)
    drops = [f for name, f in events.emitted if name == "a2a_inbound_dropped"]
    assert drops and drops[0]["reason"] == "content_blocked"
    assert t._inbox.empty()


# ---------------------------------------------------------------------------
# Trusted relay: the forwarder presents its peer token, the peer maps it
# to a registered peer with ``content_filter: off``. Mirrors grand-alice,
# which has no local classifier model yet must accept
# main-alice's Signal relay.


def _trusted_relay_transport(events: _Events, sensitivity: str) -> A2ATransport:
    return A2ATransport(
        port=0,
        host="127.0.0.1",
        principal_name="a2a",
        peer_tokens={"relay-tok": "aimax-signal-relay"},
        peer_content_filters={"aimax-signal-relay": sensitivity},
        content_classifier=None,  # no model configured → fail closed
        events=events,
    )


@pytest.mark.asyncio
async def test_tokened_forward_to_off_peer_skips_filter():
    events = _Events()
    t = _trusted_relay_transport(events, "off")
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload(), token="relay-tok")
        inbound = await asyncio.wait_for(t._inbox.get(), timeout=5.0)
    assert inbound.principal.native_id == "aimax-signal-relay"
    assert inbound.metadata["signal_sender"] == "+15550000001"
    accepted = [f for n, f in events.emitted if n == "a2a_inbound_accepted"]
    assert accepted and accepted[0]["peer_id"] == "aimax-signal-relay"
    assert not any(n == "a2a_content_blocked" for n, _ in events.emitted)


@pytest.mark.asyncio
async def test_untokened_forward_still_fails_closed():
    """The off switch is scoped to the token-holding peer: an anonymous
    forward to the same server is still screened (and, with no model,
    rejected)."""
    events = _Events()
    t = _trusted_relay_transport(events, "off")
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload())
        for _ in range(50):
            if any(n == "a2a_inbound_dropped" for n, _ in events.emitted):
                break
            await asyncio.sleep(0.02)
    drops = [f for n, f in events.emitted if n == "a2a_inbound_dropped"]
    assert drops and drops[0]["reason"] == "content_blocked"
    assert t._inbox.empty()


@pytest.mark.asyncio
async def test_tokened_forward_to_filtered_peer_without_model_fails_open_loudly():
    """No classifier wired is a deploy gap, not a verdict: a registered
    peer at ``medium`` passes, with an ``a2a_content_filter_unconfigured``
    event (2026-12-20: fail-closed silently ate main-alice -> bazzite)."""
    events = _Events()
    t = _trusted_relay_transport(events, "medium")
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload(), token="relay-tok")
        inbound = await asyncio.wait_for(t._inbox.get(), timeout=5.0)
    assert inbound.principal.native_id == "aimax-signal-relay"
    unconfigured = [f for n, f in events.emitted if n == "a2a_content_filter_unconfigured"]
    assert unconfigured and unconfigured[0]["peer_id"] == "aimax-signal-relay"
    assert not any(n == "a2a_inbound_dropped" for n, _ in events.emitted)


# ---------------------------------------------------------------------------
# Acknowledge first, answer once


@pytest.mark.asyncio
async def test_acknowledged_before_the_turn_can_start():
    """2026-12-23: the peer took the message, then its turn's setup held the
    event loop before the HTTP answer was written, and the relay timed out
    on a message that had arrived."""
    order: list[str] = []
    t = _transport()
    app = t.build_app()

    async def recording_app(scope, receive, send):
        async def _send(msg):
            await send(msg)
            if msg["type"] == "http.response.body" and not msg.get("more_body"):
                order.append("acknowledged")

        await app(scope, receive, _send)

    async def daemon():
        await t._inbox.get()
        order.append("turn starts")

    consumer = asyncio.create_task(daemon())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=recording_app), base_url="http://peer"
    ) as client:
        await post_forward(client, "http://peer", _payload())
        await asyncio.wait_for(consumer, 5)
    assert order == ["acknowledged", "turn starts"]


@pytest.mark.asyncio
async def test_same_message_twice_is_answered_once():
    events = _Events()
    t = _transport(events)
    async with _client(t) as client:
        await post_forward(client, "http://peer", _payload())
        await asyncio.wait_for(t._inbox.get(), 5)
        await post_forward(client, "http://peer", _payload())
        await asyncio.sleep(0.05)
    assert t._inbox.empty()
    assert [n for n, _ in events.emitted] == [
        "a2a_inbound_accepted",
        "a2a_inbound_duplicate",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["unauthorized", "rate_limited", "photo_only"])
async def test_immediate_refusal_does_not_read_as_accepted(why):
    t = A2ATransport(
        port=0,
        peer_tokens={"tok": "relay"},
        peer_content_filters={"relay": "off"},
        peer_rate_limits={"relay": 1},
        require_peer_token=True,
    )
    payload = _payload()
    token = "tok"
    if why == "unauthorized":
        token = "wrong"
    elif why == "rate_limited":
        t._rate_limited("relay")
    else:
        payload["params"]["message"]["parts"] = [
            {"text": ""},
            {"raw": "aGk=", "media_type": "image/jpeg"},
        ]
    async with _client(t) as client:
        with pytest.raises(RuntimeError) as ei:
            await post_forward(client, "http://peer", payload, token=token)
    if why == "photo_only":
        assert ei.value.code == -32602
    assert t._inbox.empty()
