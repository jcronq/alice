"""Per-peer A2A scoping: scope framing, rate limits, outbound tokens.

Covers the ``a2a-peers.yaml`` knobs added for the bazzite-alice
manga-ui change-request channel (``scope``, ``rate_limit_per_hour``,
``outbound_token_env``) and their plumbing through the transport,
client, daemon helper and prompt template.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from a2a.types import Message, Part, Role, TaskState

from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.infra import a2a_peers as peers_module
from alice_speaking.transports.a2a import A2ATransport, _AliceExecutor
from alice_speaking.transports.a2a_client import A2AClient


PEERS_YAML = """
identity_token_env: ID_TOK
peers:
  grand-alice:
    token_env: GRAND_TOK
  bazzite-alice:
    display_name: "Bazzite Alice"
    token_env: BAZ_TOK
    outbound_token_env: BAZ_OUT_TOK
    scope: manga-ui
    rate_limit_per_hour: 2
"""


def _load(tmp_path, text=PEERS_YAML, env=None):
    path = tmp_path / "a2a-peers.yaml"
    path.write_text(text)
    return peers_module.load(
        path,
        env=env
        if env is not None
        else {"ID_TOK": "id", "GRAND_TOK": "g", "BAZ_TOK": "b", "BAZ_OUT_TOK": "bo"},
    )


def test_peers_load_parses_scope_rate_and_outbound(tmp_path):
    cfg = _load(tmp_path)
    assert cfg.scope_map() == {"bazzite-alice": "manga-ui"}
    assert cfg.rate_limit_map() == {"bazzite-alice": 2}
    assert cfg.outbound_token_map() == {"bazzite-alice": "bo"}
    # Unscoped peer is untouched.
    grand = next(p for p in cfg.peers if p.principal_id == "grand-alice")
    assert grand.scope is None and grand.rate_limit_per_hour is None


def test_peers_load_rejects_bad_rate_limit(tmp_path):
    bad = PEERS_YAML.replace("rate_limit_per_hour: 2", "rate_limit_per_hour: 0")
    with pytest.raises(ValueError, match="rate_limit_per_hour"):
        _load(tmp_path, bad)
    bad = PEERS_YAML.replace("rate_limit_per_hour: 2", "rate_limit_per_hour: lots")
    with pytest.raises(ValueError, match="rate_limit_per_hour"):
        _load(tmp_path, bad)


def test_unset_outbound_env_falls_back(tmp_path):
    cfg = _load(tmp_path, env={"BAZ_TOK": "b"})
    assert cfg.outbound_token_map() == {}


def test_rate_limit_sliding_window():
    t = A2ATransport(port=0, peer_rate_limits={"baz": 2})
    assert t._rate_limited("baz", now=0.0) is False
    assert t._rate_limited("baz", now=10.0) is False
    assert t._rate_limited("baz", now=20.0) is True
    # Window slides: the first hit ages out after an hour.
    assert t._rate_limited("baz", now=3600.5) is False
    # Uncapped peers and the catch-all are never limited.
    assert all(t._rate_limited("grand", now=float(i)) is False for i in range(50))
    assert t._rate_limited(None) is False


def test_client_per_url_token_override():
    c = A2AClient(
        identity_token="id",
        url_tokens={"http://10.20.30.199:7878/": "bo"},
    )
    assert c.token_for_url("http://10.20.30.199:7878/") == "bo"
    assert c.token_for_url("http://10.20.30.199:7878") == "bo"
    assert c.token_for_url("http://10.20.30.199:7878/v1/x") == "bo"
    # Different port / host → identity token.
    assert c.token_for_url("http://10.20.30.199:78780/") == "id"
    assert c.token_for_url("http://10.200.0.2:7878") == "id"


def test_client_url_token_hook_sets_header():
    import httpx

    from alice_speaking.transports.a2a_client import PEER_TOKEN_HEADER

    c = A2AClient(identity_token="id", url_tokens={"http://baz:7878": "bo"})
    req = httpx.Request("POST", "http://baz:7878/", headers={PEER_TOKEN_HEADER: "id"})
    asyncio.run(c._apply_url_token(req))
    assert req.headers[PEER_TOKEN_HEADER] == "bo"
    req = httpx.Request("POST", "http://grand:7878/", headers={PEER_TOKEN_HEADER: "id"})
    asyncio.run(c._apply_url_token(req))
    assert req.headers[PEER_TOKEN_HEADER] == "id"


def test_daemon_joins_outbound_tokens_with_address_book():
    from alice_speaking.daemon import _a2a_outbound_tokens

    book = AddressBook(
        [
            PrincipalRecord(
                id="bazzite-alice",
                display_name="Bazzite Alice",
                channels=[
                    PrincipalChannel(
                        transport="a2a", address="http://10.20.30.199:7878", durable=True
                    )
                ],
            ),
            PrincipalRecord(id="no-a2a", display_name="x", channels=[]),
        ]
    )
    out = _a2a_outbound_tokens({"bazzite-alice": "bo", "no-a2a": "zz", "ghost": "q"}, book)
    assert out == {"http://10.20.30.199:7878": "bo"}


def test_build_prompt_scoped_framing():
    t = A2ATransport(port=0)
    prompt = t.build_prompt(
        principal_name="Bazzite Alice",
        stamp="now",
        text="REQUEST mui-1: add a zoom slider",
        metadata={"peer_id": "bazzite-alice", "peer_scope": "manga-ui"},
    )
    assert "NOT a message from Jason" in prompt
    assert "scope: manga-ui" in prompt
    assert "recipient='bazzite-alice'" in prompt
    assert "STATUS <request-id>" in prompt
    # Unscoped peer keeps the plain framing.
    plain = t.build_prompt(
        principal_name="Grand Alice", stamp="now", text="hi", metadata={"peer_id": "g"}
    )
    assert "NOT a message from Jason" not in plain
    assert "[A2A task from Grand Alice" in plain


class _Queue:
    def __init__(self):
        self.events = []

    async def enqueue_event(self, ev):
        self.events.append(ev)


def _ctx(text, token, metadata=None):
    msg = Message(
        message_id="m1",
        role=Role.ROLE_USER,
        parts=[Part(text=text)],
    )
    if metadata:
        msg.metadata.update(metadata)
    return SimpleNamespace(
        current_task=None,
        message=msg,
        call_context=SimpleNamespace(state={"headers": {"x-alice-peer-token": token}}),
    )


def test_executor_tags_scope_and_blocks_spoofed_metadata():
    async def main():
        t = A2ATransport(
            port=0,
            peer_tokens={"b": "bazzite-alice"},
            peer_scopes={"bazzite-alice": "manga-ui"},
        )
        ex = _AliceExecutor(t)
        q = _Queue()
        task = asyncio.create_task(
            ex.execute(
                _ctx("hello", "b", {"peer_scope": "everything", "peer_id": "jcronq"}), q
            )
        )
        inbound = await asyncio.wait_for(t._inbox.get(), 2)
        assert inbound.principal.native_id == "bazzite-alice"
        assert inbound.metadata["peer_id"] == "bazzite-alice"
        assert inbound.metadata["peer_scope"] == "manga-ui"
        await t.signal_done(inbound.origin)
        await asyncio.wait_for(task, 2)

    asyncio.run(main())


def test_executor_rate_limit_fails_fast_without_inbox():
    async def main():
        t = A2ATransport(
            port=0,
            peer_tokens={"b": "bazzite-alice"},
            peer_rate_limits={"bazzite-alice": 1},
        )
        t._peer_hits["bazzite-alice"] = __import__("collections").deque(
            [__import__("time").monotonic()]
        )
        ex = _AliceExecutor(t)
        q = _Queue()
        await asyncio.wait_for(ex.execute(_ctx("hello", "b"), q), 2)
        assert t._inbox.empty()
        last = q.events[-1]
        assert last.status.state == TaskState.TASK_STATE_FAILED
        assert "rate limited" in last.status.message.parts[0].text

    asyncio.run(main())


def test_require_peer_token_parsed(tmp_path):
    assert _load(tmp_path).require_peer_token is False
    cfg = _load(tmp_path, "require_peer_token: true\n" + PEERS_YAML)
    assert cfg.require_peer_token is True


def test_executor_rejects_unknown_token_when_required():
    async def main():
        t = A2ATransport(port=0, peer_tokens={"b": "bazzite-alice"}, require_peer_token=True)
        ex = _AliceExecutor(t)
        for tok in ("wrong", None):
            q = _Queue()
            await asyncio.wait_for(ex.execute(_ctx("hello", tok), q), 2)
            assert t._inbox.empty()
            assert q.events[-1].status.state == TaskState.TASK_STATE_FAILED
            assert "unauthorized" in q.events[-1].status.message.parts[0].text

    asyncio.run(main())


def test_executor_serves_catch_all_when_not_required():
    async def main():
        t = A2ATransport(port=0, peer_tokens={"b": "bazzite-alice"})
        ex = _AliceExecutor(t)
        task = asyncio.create_task(ex.execute(_ctx("hello", None), _Queue()))
        inbound = await asyncio.wait_for(t._inbox.get(), 2)
        assert inbound.principal.native_id == "a2a"
        assert "peer_id" not in inbound.metadata
        await t.signal_done(inbound.origin)
        await asyncio.wait_for(task, 2)

    asyncio.run(main())
