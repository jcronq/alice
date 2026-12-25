"""What the relay concludes about a forwarded message, and that no path to
a conclusion makes the peer answer twice.

The peer is the real A2A server app, in-process. ``_Wire`` sits between and
loses requests or answers on command.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from alice_speaking import signal_dispatch as sd
from alice_speaking.infra import a2a_content_filter as cf
from alice_speaking.internal.forward_ledger import ForwardLedger, forward_key
from alice_speaking.signal_dispatch import Delivery
from alice_speaking.transports.a2a import A2ATransport

RULE = sd.ForwardRule(
    senders=frozenset({"+15555550103"}), target="http://peer", label="other-home"
)


def _payload(timestamp_ms: int = 1797527564699) -> dict:
    return sd.build_forward_payload(
        body="hello",
        sender="+15555550103",
        sender_name="Test Sender",
        timestamp_ms=timestamp_ms,
        label="other-home",
    )


def _peer(ledger_path=None, **kw) -> A2ATransport:
    kw.setdefault("peer_content_filters", {"relay": "off"})
    return A2ATransport(
        port=0, peer_tokens={"tok": "relay"}, forward_ledger_path=ledger_path, **kw
    )


def _turns(peer: A2ATransport) -> int:
    return peer._inbox.qsize()


class _Wire:
    """Per request: ``ok``, ``down`` (never connects), or ``lost`` (the peer
    handles it, the answer never comes back). Last entry repeats."""

    def __init__(self, monkeypatch, peer, posts=("ok",), cards=("ok",)) -> None:
        self.peer = peer
        self.posts, self.cards = list(posts), list(cards)
        self.post_count = 0
        monkeypatch.setattr(sd, "_default_http_post", self._post)
        monkeypatch.setattr(sd, "_default_dedup_probe", self._card)
        monkeypatch.setattr(sd, "_RETRY_DELAYS_S", (0.01,))
        # Short only where the script never ends well and giving up is what is
        # tested. Otherwise a slow CI machine uses the time up before the
        # answer that would have come.
        ends_well = self.posts[-1] == "ok" and self.cards[-1] == "ok"
        monkeypatch.setattr(sd, "UNREACHABLE_AFTER_S", 4.0 if ends_well else 0.3)
        monkeypatch.setattr(sd, "UNCONFIRMED_AFTER_S", 4.0 if ends_well else 0.5)

    @staticmethod
    def _next(script: list):
        return script.pop(0) if len(script) > 1 else script[0]

    async def _through(self, fate, call):
        if fate == "down":
            raise httpx.ConnectError("refused")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.peer.build_app()),
            base_url="http://peer",
        ) as client:
            result = await call(client)
        await asyncio.sleep(0.02)  # let the executor queue it
        if fate == "lost":
            raise httpx.ReadTimeout("")
        return result

    async def _post(self, url, payload, *, token=None):
        self.post_count += 1
        return await self._through(
            self._next(self.posts),
            lambda c: sd.post_forward(c, url, payload, token=token),
        )

    async def _card(self, url, *, token=None):
        fate = self._next(self.cards)
        if isinstance(fate, bool):
            return fate
        return await self._through(
            fate, lambda c: sd.fetch_dedup_support(c, url, token=token)
        )


async def _deliver(**kw) -> sd.DeliveryResult:
    return await asyncio.wait_for(
        sd.deliver_forward(rule=RULE, payload=_payload(), token="tok", **kw), 5
    )


@pytest.mark.asyncio
async def test_lost_answer_is_resolved_by_asking_again(monkeypatch, tmp_path):
    peer = _peer(tmp_path / "ledger")
    _Wire(monkeypatch, peer, posts=["lost", "lost", "ok"])
    result = await _deliver()
    assert (result.outcome, result.sends) == (Delivery.DELIVERED, 3)
    assert _turns(peer) == 1


@pytest.mark.asyncio
async def test_repeat_is_recognised_after_the_peer_restarts(monkeypatch, tmp_path):
    first = _peer(tmp_path / "ledger")
    wire = _Wire(monkeypatch, first, posts=["lost", "ok"], cards=["ok", "down", "ok"])
    restarted: list[A2ATransport] = []
    post = wire._post

    async def post_then_restart(url, payload, *, token=None):
        try:
            return await post(url, payload, token=token)
        finally:
            if not restarted:
                restarted.append(_peer(tmp_path / "ledger"))
                wire.peer = restarted[0]

    monkeypatch.setattr(sd, "_default_http_post", post_then_restart)
    assert (await _deliver()).outcome is Delivery.DELIVERED
    assert (_turns(first), _turns(restarted[0])) == (1, 0)


@pytest.mark.asyncio
async def test_peer_without_the_feature_is_never_sent_a_second_copy(monkeypatch):
    peer = _peer()  # no durable ledger → not advertised, like older code
    wire = _Wire(monkeypatch, peer, posts=["lost", "ok"])
    result = await _deliver()
    assert result == sd.DeliveryResult(Delivery.UNKNOWN, "ReadTimeout", 1, False)
    assert wire.post_count == 1 and _turns(peer) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [False, "lost"])
async def test_peer_updated_after_the_first_copy_is_not_sent_another(
    monkeypatch, tmp_path, before
):
    """The first copy went to code that kept no record (or that we knew
    nothing about), so the new code can't recognise a repeat of it."""
    wire = _Wire(
        monkeypatch, _peer(tmp_path / "ledger"), posts=["lost"], cards=[before, True]
    )
    assert (await _deliver()).outcome is Delivery.UNKNOWN
    assert wire.post_count == 1


@pytest.mark.asyncio
async def test_peer_rolled_back_after_the_first_copy_is_not_sent_another(
    monkeypatch, tmp_path
):
    wire = _Wire(
        monkeypatch, _peer(tmp_path / "ledger"), posts=["lost"], cards=[True, False]
    )
    assert (await _deliver()).outcome is Delivery.UNKNOWN
    assert wire.post_count == 1


@pytest.mark.asyncio
async def test_refused_connections_are_retried_with_any_peer(monkeypatch):
    peer = _peer()
    _Wire(monkeypatch, peer, posts=["down", "ok"], cards=["down", "down", "ok"])
    result = await _deliver()
    assert (result.outcome, result.sends) == (Delivery.DELIVERED, 1)
    assert _turns(peer) == 1


@pytest.mark.asyncio
async def test_unreachable_throughout_is_not_delivered(monkeypatch):
    wire = _Wire(monkeypatch, _peer(), cards=["down"])
    result = await _deliver()
    assert result == sd.DeliveryResult(Delivery.NOT_DELIVERED, "ConnectError", 0, False)
    assert wire.post_count == 0


@pytest.mark.asyncio
async def test_peer_dying_later_does_not_make_an_earlier_copy_undelivered(
    monkeypatch, tmp_path
):
    _Wire(
        monkeypatch,
        _peer(tmp_path / "ledger"),
        posts=["lost", "down"],
        cards=["ok", "ok", "down"],
    )
    result = await _deliver()
    assert result.outcome is Delivery.UNKNOWN
    assert (result.detail, result.sends) == ("ReadTimeout", 1)


@pytest.mark.asyncio
async def test_backlog_to_a_dead_peer_does_not_wait_again(monkeypatch):
    wire = _Wire(monkeypatch, _peer(), cards=["down"])
    monkeypatch.setattr(sd, "UNREACHABLE_AFTER_S", 60.0)
    long_ago = asyncio.get_running_loop().time() - 120
    assert (await _deliver(received_at=long_ago)).outcome is Delivery.NOT_DELIVERED
    assert wire.post_count == 0


@pytest.mark.asyncio
async def test_closing_stops_the_retries(monkeypatch, tmp_path):
    _Wire(monkeypatch, _peer(tmp_path / "ledger"), posts=["lost"])
    monkeypatch.setattr(sd, "_RETRY_DELAYS_S", (60.0,))
    monkeypatch.setattr(sd, "UNCONFIRMED_AFTER_S", 300.0)
    closing = asyncio.Event()
    closing.set()
    assert (await _deliver(closing=closing)).outcome is Delivery.UNKNOWN


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://peer/")
    return httpx.HTTPStatusError(
        "", request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize(
    "exc, outcome",
    [
        (httpx.ConnectError(""), Delivery.NOT_DELIVERED),
        (httpx.ConnectTimeout(""), Delivery.NOT_DELIVERED),
        (httpx.PoolTimeout(""), Delivery.NOT_DELIVERED),
        (_status_error(401), Delivery.NOT_DELIVERED),
        (_status_error(404), Delivery.NOT_DELIVERED),
        (sd.A2AForwardRejected(-32009, ""), Delivery.NOT_DELIVERED),
        (sd.A2AForwardRefused("TASK_STATE_FAILED"), Delivery.NOT_DELIVERED),
        (httpx.ReadTimeout(""), Delivery.UNKNOWN),
        (httpx.WriteError(""), Delivery.UNKNOWN),
        (httpx.WriteTimeout(""), Delivery.UNKNOWN),
        (httpx.RemoteProtocolError(""), Delivery.UNKNOWN),
        (_status_error(408), Delivery.UNKNOWN),
        (_status_error(502), Delivery.UNKNOWN),
        (_status_error(504), Delivery.UNKNOWN),
        (sd.A2AForwardRejected(-32603, ""), Delivery.UNKNOWN),
        (sd.A2AForwardUnconfirmed(""), Delivery.UNKNOWN),
        (RuntimeError("unforeseen"), Delivery.UNKNOWN),
    ],
)
def test_classify_failure(exc, outcome):
    assert sd.classify_failure(exc) is outcome


@pytest.mark.asyncio
async def test_repeat_is_acknowledged_even_over_the_rate_limit(monkeypatch, tmp_path):
    peer = _peer(tmp_path / "ledger", peer_rate_limits={"relay": 1})
    _Wire(monkeypatch, peer, posts=["lost", "ok"])
    assert (await _deliver()).outcome is Delivery.DELIVERED
    assert _turns(peer) == 1


@pytest.mark.asyncio
async def test_copy_arriving_while_the_first_is_screened_is_a_repeat(tmp_path):
    screening, finish = asyncio.Event(), asyncio.Event()

    class Slow:
        async def classify(self, text):
            screening.set()
            await finish.wait()
            return cf.Verdict("allow", "none", 0.0)

    peer = _peer(
        tmp_path / "ledger",
        peer_content_filters={"relay": "medium"},
        content_classifier=Slow(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=peer.build_app()), base_url="http://peer"
    ) as client:
        for _ in range(2):
            await sd.post_forward(client, "http://peer", _payload(), token="tok")
            await asyncio.wait_for(screening.wait(), 2)
        finish.set()
        await asyncio.wait_for(peer._inbox.get(), 2)
        await asyncio.sleep(0.05)
    assert _turns(peer) == 0


@pytest.mark.asyncio
async def test_refused_message_is_not_remembered_as_received(tmp_path):
    peer = _peer(tmp_path / "ledger", peer_rate_limits={"relay": 1})
    peer._rate_limited("relay")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=peer.build_app()), base_url="http://peer"
    ) as client:
        with pytest.raises(sd.A2AForwardRefused):
            await sd.post_forward(client, "http://peer", _payload(), token="tok")
        await asyncio.sleep(0.02)
        peer._peer_hits.clear()
        await sd.post_forward(client, "http://peer", _payload(), token="tok")
        await asyncio.wait_for(peer._inbox.get(), 2)


def test_same_signal_message_same_id():
    def mid(ts):
        return _payload(ts)["params"]["message"]["message_id"]

    assert mid(1) == mid(1) != mid(2)


def test_forward_key_needs_sender_and_timestamp_and_is_per_peer():
    md = {"signal_sender": "+15555550103", "signal_timestamp": 5}
    assert forward_key("a", md) == forward_key("a", {**md, "signal_timestamp": 5.0})
    assert forward_key("a", md) != forward_key("b", md)
    for bad in ({}, {**md, "signal_sender": ""}, {**md, "signal_timestamp": "x"}):
        assert forward_key("a", bad) is None


def test_ledger_is_bounded_and_survives_reopening(tmp_path):
    path = tmp_path / "state" / "ledger"
    ledger = ForwardLedger(path, capacity=3)
    for i in range(10):
        assert ledger.claim(f"k{i}")
        ledger.commit(f"k{i}")
    assert len(path.read_text().split()) < 6
    again = ForwardLedger(path, capacity=3)
    assert again.durable
    assert not again.claim("k9") and not again.claim("k7")
    assert again.claim("k0")


def test_unusable_ledger_is_not_advertised(tmp_path):
    (tmp_path / "file").write_text("")
    peer = _peer(tmp_path / "file" / "ledger")
    assert not peer._build_agent_card().capabilities.extensions
    assert _peer(tmp_path / "ok")._build_agent_card().capabilities.extensions
