"""Tests for the ModernMudTransport: auth gate, 202 flow, callback."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import httpx

from alice_speaking.domain.principals import PrincipalRecord
from alice_speaking.transports.base import ChannelRef, OutboundMessage
from alice_speaking.transports.modern_mud import (
    KEY_HEADER,
    SIGNATURE_HEADER,
    ModernMudTransport,
    load_key,
)

KEY = "s3cret"


def _make(calls=None, **kw):
    async def sender(url, body, headers):
        if calls is not None:
            calls.append((url, body, headers))

    return ModernMudTransport(
        key=KEY,
        principal_for={
            "admin1": PrincipalRecord(id="owner", display_name="Owner"),
            "acct-1": PrincipalRecord(id="owner", display_name="Owner"),
        }.get,
        callback_url="http://game/api/alice-callback",
        port=0,
        callback_sender=sender,
        **kw,
    )


async def _post(t, payload, key=KEY):
    transport = httpx.ASGITransport(app=t._build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        headers = {KEY_HEADER: key} if key is not None else {}
        return await c.post("/api/modern-mud/turn", json=payload, headers=headers)


BODY = {"user_id": "admin1", "session_id": "s", "message": "hello"}


def test_valid_request_returns_202_and_queues():
    t = _make()
    r = asyncio.run(_post(t, BODY))
    assert r.status_code == 202
    turn_id = r.json()["turn_id"]
    msg = t._inbox.get_nowait()
    assert msg.origin.address == turn_id
    assert msg.principal.native_id == "admin1"
    assert msg.principal.display_name == "Owner"
    assert msg.text == "hello"


def test_bad_key_401_and_missing_key_401():
    t = _make()
    assert asyncio.run(_post(t, BODY, key="nope")).status_code == 401
    assert asyncio.run(_post(t, BODY, key=None)).status_code == 401
    assert t._inbox.empty()


def test_unmapped_account_403():
    t = _make()
    r = asyncio.run(_post(t, {**BODY, "user_id": "someone"}))
    assert r.status_code == 403
    assert t._inbox.empty()


def test_callback_success_is_signed_and_carries_turn_id():
    calls = []
    t = _make(calls)

    t._open_turns.add("t1")

    async def go():
        await t.send(
            OutboundMessage(
                destination=ChannelRef(transport="modern-mud", address="t1", durable=False),
                text="hi there",
            )
        )
        await t.finish_turn("t1")

    asyncio.run(go())
    url, body, headers = calls[0]
    assert url == "http://game/api/alice-callback"
    payload = json.loads(body)
    assert payload == {"turn_id": "t1", "text": "hi there"}
    assert headers[KEY_HEADER] == KEY
    assert headers[SIGNATURE_HEADER] == hmac.new(
        KEY.encode(), body, hashlib.sha256
    ).hexdigest()


def test_callback_error_has_error_field():
    calls = []
    t = _make(calls)
    asyncio.run(t.finish_turn("t2", error="boom"))
    assert json.loads(calls[0][1]) == {"turn_id": "t2", "error": "boom"}


def test_load_key_reads_file(tmp_path):
    p = tmp_path / "k"
    p.write_text("abc\n")
    assert load_key(str(p)) == "abc"
    assert load_key(str(tmp_path / "missing")) == ""


# ---------------------------------------------------------------------------
# /alice/run default runner: must drive a real speaking turn, not the
# echo stub (regression: the game's `/alice hello` got its own text
# echoed back through the look_at tool and never reached Alice).


async def _drive_agui_run(t, message, *, reply=None, error=None):
    """Open /alice/run, play the daemon's part for the queued turn,
    return the SSE event dicts."""
    body = {
        "threadId": "acct-1",
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": message}],
        "tools": [{"name": "look_at", "description": "", "parameters": {}}],
    }

    async def fake_daemon():
        msg = await asyncio.wait_for(t._inbox.get(), timeout=5)
        assert msg.text == message
        turn_id = msg.origin.address
        if reply is not None:
            await t.send(
                OutboundMessage(
                    destination=ChannelRef(
                        transport="modern-mud", address=turn_id, durable=False
                    ),
                    text=reply,
                )
            )
        await t.finish_turn(turn_id, error)

    transport = httpx.ASGITransport(app=t._build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        daemon = asyncio.create_task(fake_daemon())
        async with c.stream(
            "POST", "/alice/run", json=body, headers={KEY_HEADER: KEY}
        ) as r:
            assert r.status_code == 200
            raw = "".join([chunk async for chunk in r.aiter_text()])
        await daemon
    return [
        json.loads(rec[len("data: ") :])
        for rec in raw.split("\n\n")
        if rec.startswith("data: ")
    ]


def test_alice_run_default_runner_streams_real_turn_reply():
    calls = []
    t = _make(calls)
    events = asyncio.run(
        asyncio.wait_for(_drive_agui_run(t, "hello", reply="Hi Jason."), 10)
    )
    types = [e["type"] for e in events]
    assert "TOOL_CALL_START" not in types  # not the echo stub
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
    text = "".join(
        e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT"
    )
    assert text == "Hi Jason."
    assert calls == []  # answered over SSE, not the legacy callback
    assert t._agui_waiters == {}


def test_alice_run_default_runner_surfaces_turn_error():
    t = _make()
    events = asyncio.run(
        asyncio.wait_for(_drive_agui_run(t, "hello", error="boom"), 10)
    )
    assert any(e["type"] == "RUN_ERROR" and e["message"] == "boom" for e in events)


def test_alice_run_heartbeat_beats_game_read_timeout():
    # modern-mud's httpx client has a 10 s read timeout; a long turn
    # must keep the SSE stream warm faster than that.
    t = _make()
    assert t._agui_router._heartbeat_seconds < 10
