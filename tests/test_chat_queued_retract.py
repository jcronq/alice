"""Edit on a queued chat message takes it out of the queue (Jason 2026-12-21).

Covers the server half on every host:

* speaking daemon ``retract_queued`` (Bazzite / podman-exec: the message is a
  CLI event in the mid-turn inbox, the pi steer dir, or the dispatcher queue);
* :mod:`status_site.chat_claim` + status-site ``/api/chat/cancel-queued``
  (aimax1: the message is a waiting ``status-chat`` surface) and Speaking's
  surface handler losing the claim;
* the delivered race: once Alice has it, cancel fails cleanly (409).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.transports.base import ChannelRef
from alice_speaking.transports.cli import CLIEvent
from kernels.pi.steer import PiSteerInbox
from status_site import chat_claim
from status_site import chat_status as cs
from status_site import server as ss
from status_site.server import Config, ReplyError


# ── daemon: retract_queued ─────────────────────────────────────────────


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **kw: Any) -> None:
        self.emitted.append((kind, kw))


class _CLI:
    def __init__(self) -> None:
        self.retracted: list[str] = []

    async def signal_retracted(self, channel: ChannelRef) -> None:
        self.retracted.append(channel.address)


class _Store:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def remove(self, ids) -> None:
        self.removed.extend(ids)


class _Stub:
    _retract_queued = SpeakingDaemon._retract_queued
    _finish_retracted = SpeakingDaemon._finish_retracted
    _take_retracted = SpeakingDaemon._take_retracted

    def __init__(self) -> None:
        self.events = _Events()
        self.cli_transport = _CLI()
        self._mid_turn_inbox: dict[str, list] = {}
        self._mid_turn_store = _Store()
        self._pi_steer = None
        self._queue = asyncio.Queue()
        self._retracted_events: list = []
        self._consumer_waiting = None


def _cli_event(text: str, addr: str = "conn-2") -> CLIEvent:
    origin = ChannelRef(transport="cli", address=addr, durable=False)
    return CLIEvent(message=SimpleNamespace(text=text, origin=origin))


def _run(stub: _Stub, payload: dict):
    async def go():
        out = stub._retract_queued(payload)
        await asyncio.sleep(0)  # let the retracted ack task run
        return out

    return asyncio.run(go())


def test_retract_from_mid_turn_inbox_drops_entry_and_releases_client():
    stub = _Stub()
    ev = _cli_event("fix the typo")
    stub._mid_turn_inbox["cli:conv"] = [("fix the typo", ev, "e1")]
    status, body = _run(stub, {"action": "retract_queued", "text": "fix the typo\n"})
    assert status == 200 and body["retracted"] and body["where"] == "mid-turn"
    assert stub._mid_turn_inbox == {}
    assert stub._mid_turn_store.removed == ["e1"]
    assert stub.cli_transport.retracted == ["conn-2"]
    assert [k for k, _ in stub.events.emitted] == ["mid_turn_inbound_retracted"]


def test_retract_unknown_text_is_delivered_409():
    stub = _Stub()
    stub._mid_turn_inbox["cli:conv"] = [("other", _cli_event("other"), "e1")]
    status, body = _run(stub, {"action": "retract_queued", "text": "not there"})
    assert status == 409 and body["delivered"] is True
    assert len(stub._mid_turn_inbox["cli:conv"]) == 1
    assert stub.cli_transport.retracted == []


def test_retract_requires_text():
    status, _ = _run(_Stub(), {"action": "retract_queued"})
    assert status == 400


def test_retract_never_touches_signal_entries():
    stub = _Stub()
    sig = SimpleNamespace(envelope=None)  # not a CLIEvent
    stub._mid_turn_inbox["signal:+1"] = [("same text", sig, "e1")]
    status, _ = _run(stub, {"action": "retract_queued", "text": "same text"})
    assert status == 409
    assert stub._mid_turn_inbox["signal:+1"]


def test_retract_pi_steer_unclaimed_file_wins(tmp_path):
    stub = _Stub()
    steer = PiSteerInbox(tmp_path / "steer").open()
    steer.push("e1", "block for: hello")
    stub._pi_steer = steer
    stub._mid_turn_inbox["cli:conv"] = [("hello", _cli_event("hello"), "e1")]
    status, _ = _run(stub, {"action": "retract_queued", "text": "hello"})
    assert status == 200
    assert list((tmp_path / "steer").iterdir()) == []
    assert not steer.has_pending("e1")


def test_retract_pi_steer_already_claimed_is_delivered(tmp_path):
    """Race: pi's extension renamed the file (claimed) just before Edit."""
    stub = _Stub()
    steer = PiSteerInbox(tmp_path / "steer").open()
    steer.push("e1", "block for: hello")
    (f,) = (tmp_path / "steer").glob("*-e1.json")
    f.rename(f.with_name(f.name + ".claimed"))
    stub._pi_steer = steer
    stub._mid_turn_inbox["cli:conv"] = [("hello", _cli_event("hello"), "e1")]
    status, body = _run(stub, {"action": "retract_queued", "text": "hello"})
    assert status == 409 and body["delivered"]
    assert stub._mid_turn_inbox["cli:conv"], (
        "a delivered message stays for the turn-end bookkeeping"
    )
    assert stub.cli_transport.retracted == []


def test_retract_rolled_over_event_on_queue_is_skipped_by_consumer():
    stub = _Stub()
    ev = _cli_event("next turn please")
    stub._queue.put_nowait(ev)
    status, body = _run(stub, {"action": "retract_queued", "text": "next turn please"})
    assert status == 200 and body["where"] == "queue"
    assert stub._take_retracted(ev) is True
    assert stub._take_retracted(ev) is False
    # Retracting twice: the second call finds nothing left to take back.
    stub._retracted_events.append(ev)
    assert (
        _run(stub, {"action": "retract_queued", "text": "next turn please"})[0] == 409
    )


def test_retract_event_waiting_for_turn_lock():
    stub = _Stub()
    ev = _cli_event("waiting")
    stub._consumer_waiting = ev
    assert _run(stub, {"action": "retract_queued", "text": "waiting"})[0] == 200
    assert stub._take_retracted(ev)


def test_context_request_routes_retract_before_rewind():
    stub = _Stub()
    stub._mid_turn_inbox["cli:conv"] = [("x", _cli_event("x"), "e1")]
    handler = SpeakingDaemon._handle_context_request.__get__(stub)

    async def go():
        return await handler({"action": "retract_queued", "text": "x"})

    assert asyncio.run(go())[0] == 200


# ── pi steer retract ───────────────────────────────────────────────────


def test_pi_steer_retract_unknown_id_is_false(tmp_path):
    steer = PiSteerInbox(tmp_path / "s").open()
    assert steer.retract("nope") is False


# ── status-site claim + cancel endpoint ────────────────────────────────


def _cfg(tmp_path) -> Config:
    cfg = Config(
        status_dir=tmp_path / "status",
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads",
        key="k",
    )
    cfg.status_dir.mkdir(parents=True)
    cfg.surface_dir.mkdir(parents=True)
    return cfg


AT = "2026-12-21T13:01:00.000000+00:00"


def _seed(cfg, *, frm="jason", at=AT, surface=True):
    rows = [
        {"id": "a0", "from": "alice", "at": "2026-12-21T13:00:00+00:00", "text": "hi"},
        {
            "id": "j1",
            "from": frm,
            "at": at,
            "text": "edit me",
            "client_id": "c1",
            "queued": True,
        },
    ]
    cfg.chat_log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if surface:
        (cfg.surface_dir / "2026-12-21T13-01-00-status-chat.md").write_text(
            f"---\ntype: status-chat\nmessage_at: {at}\n---\n\nedit me\n"
        )


def test_claim_is_exclusive(tmp_path):
    assert chat_claim.claim(tmp_path, AT, chat_claim.CANCELLED) is True
    assert chat_claim.claim(tmp_path, AT, chat_claim.DELIVERED) is False
    assert chat_claim.claimed_as(tmp_path, AT) == "cancelled"
    assert not list(tmp_path.glob("*.md")), "claim files must not look like surfaces"


def test_cancel_queued_archives_surface_and_drops_row(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    out = ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"client_id": "c1"}})
    assert out["cancelled"] and out["row"]["id"] == "j1"
    assert [json.loads(x)["id"] for x in cfg.chat_log.read_text().splitlines()] == [
        "a0"
    ]
    assert not list(cfg.surface_dir.glob("*.md"))
    (archived,) = (cfg.surface_dir / ".handled").rglob("*.md")
    assert "cancelled" in archived.read_text()
    assert chat_claim.claimed_as(cfg.surface_dir, AT) == "cancelled"


def test_cancel_queued_bad_key_and_not_owner(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, frm="alice")
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "nope", "target": {"id": "j1"}})
    assert e.value.code == 403
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 403 and "own" in e.value.msg
    assert len(cfg.chat_log.read_text().splitlines()) == 2


def test_cancel_queued_missing_row_404(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"id": "zzz"}})
    assert e.value.code == 404


def test_cancel_after_read_row_is_409(tmp_path):
    """Speaking's turn already loaded it (``read`` row): too late."""
    cfg = _cfg(tmp_path)
    _seed(cfg)
    cs.ChatStatusWriter(cfg.status_dir, "t1").read(AT)
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 409
    assert len(cfg.chat_log.read_text().splitlines()) == 2


def test_cancel_loses_to_speaking_claim_409(tmp_path):
    """Race: Speaking claimed it for its turn a moment before Edit."""
    cfg = _cfg(tmp_path)
    _seed(cfg)
    assert chat_claim.claim(cfg.surface_dir, AT, chat_claim.DELIVERED)
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 409
    assert list(cfg.surface_dir.glob("*.md")), "the surface stays for its turn"


def _surface_ctx(seen):
    class _Runner:
        chat_status = None
        chat_trace = None

        def begin_chat_status(self, *a):
            pass

        def end_chat_status(self, *a):
            pass

    async def run_turn(prompt, turn_id, outbound_recipient, **kw):
        seen.append(prompt)

    return SimpleNamespace(
        events=_Events(),
        _current_turn_kind=None,
        turn_runner=_Runner(),
        _run_turn=run_turn,
        _surface_watcher=SimpleNamespace(settle_unresolved=lambda p, **kw: "archived"),
    )


def test_speaking_skips_surface_its_sender_took_back(tmp_path):
    from alice_speaking._dispatch import handle_surface

    cfg = _cfg(tmp_path)
    _seed(cfg)
    (path,) = cfg.surface_dir.glob("*.md")
    assert chat_claim.claim(cfg.surface_dir, AT, chat_claim.CANCELLED)
    seen: list = []
    ctx = _surface_ctx(seen)
    asyncio.run(handle_surface(ctx, SimpleNamespace(path=path)))
    assert seen == []
    assert ("surface_chat_retracted", {"surface_id": path.name}) in ctx.events.emitted


def test_speaking_claims_then_cancel_fails(tmp_path):
    from alice_speaking._dispatch import handle_surface

    cfg = _cfg(tmp_path)
    _seed(cfg)
    (path,) = cfg.surface_dir.glob("*.md")
    seen: list = []
    asyncio.run(handle_surface(_surface_ctx(seen), SimpleNamespace(path=path)))
    assert len(seen) == 1
    assert chat_claim.claimed_as(cfg.surface_dir, AT) == "delivered"
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_cancel_queued(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 409


def test_speaking_handles_surface_vanishing_before_read(tmp_path):
    from alice_speaking._dispatch import handle_surface

    seen: list = []
    # is_file() True, then read_text() raises: cancel moved it in between.
    p = SimpleNamespace(
        is_file=lambda: True,
        name="x.md",
        read_text=lambda: (_ for _ in ()).throw(FileNotFoundError()),
    )
    asyncio.run(handle_surface(_surface_ctx(seen), SimpleNamespace(path=p)))
    assert seen == []
