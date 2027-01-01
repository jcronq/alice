"""STATUS replies on a scoped peer's A2A request also reach its inbox,
and a missing content classifier no longer silently eats trusted peers.

2026-12-20: Speaking answered bazzite-alice's change requests with
``send_message(recipient='self', 'STATUS ...')``, which only streamed on
the request task. Bazzite reads her A2A inbox, so both replies looked
like silence. Separately, Bazzite's filter (medium, no model wired)
failed closed on every message from main-alice.
"""

from __future__ import annotations

import asyncio
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from alice_speaking._dispatch import a2a_peer_inbox
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.tools.messaging import SELF_RECIPIENT
from alice_speaking.transports import ChannelRef
from alice_speaking.transports.a2a import A2ATransport

PEER_URL = "http://10.20.30.199:7878"
TASK = ChannelRef(transport="a2a", address="task-123", durable=False)
INBOX = ChannelRef(transport="a2a", address=PEER_URL, durable=True)


def _book(durable=True, address=PEER_URL):
    return AddressBook(
        [
            PrincipalRecord(
                id="bazzite-alice",
                display_name="Bazzite Alice",
                channels=[
                    PrincipalChannel(
                        transport="a2a", address=address, durable=durable, preferred=True
                    )
                ],
            )
        ]
    )


def _msg(metadata, native_id="bazzite-alice"):
    return SimpleNamespace(
        principal=SimpleNamespace(native_id=native_id, display_name="Bazzite Alice"),
        metadata=metadata,
    )


SCOPED = {"peer_id": "bazzite-alice", "peer_scope": "manga-ui"}


# ─── inbox resolution ──────────────────────────────────────────────────


def test_scoped_peer_with_durable_a2a_channel_resolves_inbox():
    ctx = SimpleNamespace(address_book=_book())
    assert a2a_peer_inbox(ctx, _msg(SCOPED)) == INBOX


@pytest.mark.parametrize(
    "ctx,msg",
    [
        (SimpleNamespace(address_book=_book()), _msg({"peer_id": "bazzite-alice"})),  # unscoped
        (SimpleNamespace(address_book=_book(durable=False)), _msg(SCOPED)),
        (SimpleNamespace(address_book=_book(address="task-x")), _msg(SCOPED)),
        (SimpleNamespace(address_book=_book()), _msg(SCOPED, native_id="stranger")),
        (SimpleNamespace(), _msg(SCOPED)),
    ],
)
def test_no_inbox_when_not_a_durable_scoped_peer(ctx, msg):
    assert a2a_peer_inbox(ctx, msg) is None


# ─── _send_message mirroring ───────────────────────────────────────────


def _daemon(inbox):
    d = SimpleNamespace()
    d._current_turn_is_status_chat = False
    d._current_turn_kind = "a2a"
    d._emergency_bypass = False
    d._current_reply_channel = TASK
    d._current_a2a_peer_inbox = inbox
    d._peer_inbox_tasks = set()
    d._turn_did_send = False
    d._turn_last_outbound = None
    d._has_sent = types.MethodType(SpeakingDaemon._has_sent, d)
    d.events = MagicMock()
    d._dispatch_outbound = AsyncMock()

    class _Face:
        def speaking(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *a):
                    return False

            return _Ctx()

    d.face = _Face()
    d._deliver_status_to_peer_inbox = types.MethodType(
        SpeakingDaemon._deliver_status_to_peer_inbox, d
    )
    return d


async def _send(d, recipient, text):
    await SpeakingDaemon._send_message(d, recipient, text)
    if d._peer_inbox_tasks:
        await asyncio.gather(*list(d._peer_inbox_tasks))


def _channels(d):
    return [c.args[0] for c in d._dispatch_outbound.await_args_list]


@pytest.mark.asyncio
async def test_self_status_reply_goes_to_task_and_peer_inbox():
    d = _daemon(INBOX)
    await _send(d, SELF_RECIPIENT, "STATUS mui-7: accepted — on it")
    assert _channels(d) == [TASK, INBOX]
    inbox_call = d._dispatch_outbound.await_args_list[1]
    assert inbox_call.args[1] == "STATUS mui-7: accepted — on it"
    d.events.emit.assert_any_call(
        "a2a_status_to_peer_inbox", recipient=PEER_URL, text_len=len("STATUS mui-7: accepted — on it")
    )


@pytest.mark.asyncio
async def test_non_status_self_reply_stays_on_task():
    d = _daemon(INBOX)
    await _send(d, SELF_RECIPIENT, "Sure, here's how re-posing works")
    assert _channels(d) == [TASK]


@pytest.mark.asyncio
async def test_unscoped_turn_status_stays_on_task():
    d = _daemon(None)
    await _send(d, SELF_RECIPIENT, "STATUS x: accepted — ok")
    assert _channels(d) == [TASK]


@pytest.mark.asyncio
async def test_explicit_peer_recipient_is_not_duplicated():
    d = _daemon(INBOX)
    await _send(d, INBOX, "STATUS x: complete — shipped")
    assert _channels(d) == [INBOX]


@pytest.mark.asyncio
async def test_inbox_delivery_failure_is_logged_not_raised():
    d = _daemon(INBOX)
    d._dispatch_outbound = AsyncMock(side_effect=[None, RuntimeError("peer down")])
    await _send(d, SELF_RECIPIENT, "STATUS x: declined — out of scope")
    assert d._turn_did_send is True
    (call,) = [
        c for c in d.events.emit.call_args_list if c.args[0] == "a2a_status_to_peer_inbox"
    ]
    assert "peer down" in call.kwargs["error"]


def test_intake_framing_matches_code():
    prompt = A2ATransport(port=0).build_prompt(
        principal_name="Bazzite Alice", stamp="now", text="REQUEST mui-1: x", metadata=SCOPED
    )
    assert "recipient='self', message='STATUS <request-id>" in prompt
    assert "peer's own A2A inbox" in prompt
    assert "That streams back to the peer on this task" not in prompt


# ─── content filter: missing classifier ────────────────────────────────


class _Events:
    def __init__(self):
        self.emitted = []

    def emit(self, name, **fields):
        self.emitted.append((name, fields))


@pytest.mark.asyncio
async def test_registered_peer_passes_when_no_classifier_configured(caplog):
    events = _Events()
    t = A2ATransport(
        port=0,
        peer_tokens={"tok": "main-alice"},
        peer_content_filters={"main-alice": "medium"},
        content_classifier=None,
        events=events,
    )
    decision = await t._check_content("main-alice", "hello", "task-1")
    assert decision.blocked is False
    assert decision.error == "no classifier configured"
    assert "UNCONFIGURED" in caplog.text
    assert events.emitted == [
        (
            "a2a_content_filter_unconfigured",
            {"peer_id": "main-alice", "sensitivity": "medium", "task_id": "task-1"},
        )
    ]


@pytest.mark.asyncio
async def test_anonymous_caller_still_fails_closed_without_classifier():
    t = A2ATransport(port=0, content_classifier=None)
    decision = await t._check_content(None, "hello", "task-2")
    assert decision.blocked is True
    assert decision.category == "classifier_error"
