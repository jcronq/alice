"""Chat-tab "Send now": a queued message jumps into the running turn.

Jason 2026-12-21: a correction ("bible") sat queued behind the turn it was
correcting. Tapping Send now on the queued bubble must deliver it through
the same mid-turn injection path Signal follow-ups use, framed as a
correction, and must never drop it:

* status-site ``/api/chat/send-now`` writes the request next to the
  waiting ``status-chat`` surface;
* the surface watcher tick (:func:`chat_inject.process_requests`) hands it
  to ``SpeakingDaemon.inject_chat_message``;
* the PostToolUse hook / pi steer inbox drains it (delivered → surface
  archived, bubble's Queued cleared);
* no turn / replied / undrained → the surface runs as its own next turn.

Fakes only: stub daemon objects bound to the real methods, a real
asyncio.Lock for "turn in flight", tmp dirs. No live LLM, no live site.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.internal import chat_inject
from alice_speaking.internal.mid_turn_store import MidTurnStore
from alice_speaking.transports.base import ChannelRef
from kernels.pi.steer import PiSteerInbox
from status_site import chat_claim
from status_site import chat_status as cs
from status_site import server as ss
from status_site.server import Config, ReplyError

AT = "2026-12-21T15:09:30.000000+00:00"
SURFACE = "2026-12-21T15-09-30-status-chat.md"


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **kw: Any) -> None:
        self.emitted.append((kind, kw))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.emitted]


class _Runner:
    def __init__(self, status_dir) -> None:
        self.status_dir = status_dir
        self.chat_status = None
        self.chat_trace = None

    def mark_chat_read(self, message_at: str) -> None:
        cs.ChatStatusWriter(self.status_dir, "injected").read(message_at)

    def begin_chat_status(self, *a):
        pass

    def end_chat_status(self, *a):
        pass


class _Stub:
    _channel_key = staticmethod(SpeakingDaemon._channel_key)
    inject_chat_message = SpeakingDaemon.inject_chat_message
    _chat_inject_delivered = SpeakingDaemon._chat_inject_delivered
    _flush_chat_injects = SpeakingDaemon._flush_chat_injects
    _posttooluse_hook = SpeakingDaemon._posttooluse_hook
    _mid_turn_delivered = SpeakingDaemon._mid_turn_delivered
    _format_mid_turn_block = SpeakingDaemon._format_mid_turn_block
    _push_pi_steer = SpeakingDaemon._push_pi_steer
    _open_pi_steer = SpeakingDaemon._open_pi_steer
    _on_pi_steer_delivered = SpeakingDaemon._on_pi_steer_delivered
    _on_pi_steer_closed = SpeakingDaemon._on_pi_steer_closed
    _flush_mid_turn_inbox = SpeakingDaemon._flush_mid_turn_inbox

    def __init__(self, tmp_path) -> None:
        self.events = _Events()
        self._turn_lock = asyncio.Lock()
        self._current_turn_kind = None
        self._current_reply_channel = None
        self._current_principal_display_name = None
        self._current_turn_replied = False
        self._mid_turn_inbox: dict[str, list] = {}
        self._mid_turn_store = MidTurnStore(tmp_path / "mid-turn-inbox")
        self._pi_steer = None
        self.cli_transport = None
        self.signal_transport = None
        self._queue = SimpleNamespace(items=[], put_nowait=lambda e: self._queue.items.append(e))
        self.turn_runner = _Runner(tmp_path / "status")
        self.cfg = SimpleNamespace(state_dir=tmp_path / "state")


def _cfg(tmp_path) -> Config:
    cfg = Config(
        status_dir=tmp_path / "status",
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads",
        key="k",
    )
    cfg.status_dir.mkdir(parents=True, exist_ok=True)
    cfg.surface_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def _seed(cfg, *, text="bible", frm="jason", files=None):
    rows = [
        {"id": "a0", "from": "alice", "at": "2026-12-21T15:08:00+00:00", "text": "on it"},
        {"id": "j0", "from": "jason", "at": "2026-12-21T15:08:30+00:00",
         "text": "can you make the style bubble into a dynamic tab"},
        {"id": "j1", "from": frm, "at": AT, "text": text, "client_id": "c1",
         "queued": True, **({"attachments": files} if files else {})},
    ]
    cfg.chat_log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    (cfg.surface_dir / SURFACE).write_text(
        f"---\ntype: status-chat\nmessage_at: {AT}\n---\n\n"
        f"# Jason sent a message on the Chat tab\n\nHis new message:\n{text}\n"
    )


def _in_turn(stub: _Stub, kind: str, fn):
    """Run ``fn(stub)`` while ``stub`` holds the turn lock (a turn in flight)."""

    async def go():
        async with stub._turn_lock:
            stub._current_turn_kind = kind
            stub._live_turns = 1  # inside a live (non-silent) _run_turn
            try:
                return await fn(stub)
            finally:
                stub._current_turn_kind = None
                stub._live_turns = 0

    return asyncio.run(go())


def _post(stub):
    return stub._posttooluse_hook({"tool_name": "Bash", "tool_input": {}}, "t1", None)


# ── status-site endpoint ───────────────────────────────────────────────


def test_send_now_writes_request_next_to_surface(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    out = ss.handle_chat_send_now(cfg, {"key": "k", "target": {"client_id": "c1"}})
    assert out == {"ok": True, "requested": True}
    req = chat_claim.inject_request_path(cfg.surface_dir, AT)
    data = json.loads(req.read_text())
    assert data["message_at"] == AT and data["surface"] == SURFACE and data["text"] == "bible"
    assert req.name.startswith(".inject-") and not req.name.endswith(".md")
    # Nothing claimed yet: Edit can still take it back.
    assert chat_claim.claimed_as(cfg.surface_dir, AT) is None


def test_send_now_auth_owner_and_missing(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, frm="alice")
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_send_now(cfg, {"key": "bad", "target": {"id": "j1"}})
    assert e.value.code == 403
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_send_now(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 403
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_send_now(cfg, {"key": "k", "target": {"id": "nope"}})
    assert e.value.code == 404
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_send_now(cfg, {"key": "k", "target": {}})
    assert e.value.code == 400


@pytest.mark.parametrize("how", ["read", "claimed", "no-surface"])
def test_send_now_after_delivery_is_409(tmp_path, how):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    if how == "read":
        cs.ChatStatusWriter(cfg.status_dir, "t1").read(AT)
    elif how == "claimed":
        chat_claim.claim(cfg.surface_dir, AT, chat_claim.DELIVERED)
    else:
        (cfg.surface_dir / SURFACE).unlink()
    with pytest.raises(ReplyError) as e:
        ss.handle_chat_send_now(cfg, {"key": "k", "target": {"id": "j1"}})
    assert e.value.code == 409
    assert not chat_claim.inject_request_path(cfg.surface_dir, AT).exists()


# ── daemon: inject_chat_message ────────────────────────────────────────


def _inj(cfg, text="bible"):
    return chat_inject.ChatInject(message_at=AT, surface=cfg.surface_dir / SURFACE, text=text)


def test_no_turn_in_flight_falls_back_to_next_turn(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)
    assert stub.inject_chat_message(_inj(cfg)) == "next-turn"
    assert stub._mid_turn_inbox == {}
    assert chat_claim.claimed_as(cfg.surface_dir, AT) is None
    assert (cfg.surface_dir / SURFACE).exists()
    assert ("chat_inject_fallback", {"message_at": AT, "reason": "no-turn"}) in stub.events.emitted


def test_injected_into_chat_surface_turn_reaches_model_as_correction(tmp_path):
    """The reported case: a status-chat surface turn (no reply channel) is
    running; the correction lands after her next tool call."""
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        assert s.inject_chat_message(_inj(cfg)) == "injected"
        assert chat_claim.claimed_as(cfg.surface_dir, AT) == "delivered"
        return await _post(s)

    out = _in_turn(stub, "surface", turn)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "mid-turn correction from the Chat tab" in ctx
    assert "Jason: bible" in ctx
    assert "status-chat" in ctx
    # Delivered: the surface is retired, so its queued event does nothing …
    assert not (cfg.surface_dir / SURFACE).exists()
    (archived,) = (cfg.surface_dir / ".handled").rglob("*.md")
    assert "Send now" in archived.read_text()
    # … and the bubble stops reading "Queued".
    rows = cs.read_status_rows(cfg.status_dir)
    assert AT in cs.read_message_ats(rows)
    msgs = cs.apply_queued([{"from": "jason", "at": AT, "queued": True}], rows, now=0)
    assert "queued" not in msgs[0]
    # Durable until the turn ends, then retired.
    assert [r["channel"] for r in stub._mid_turn_store.load_all()] == [chat_inject.INJECT_KEY]
    stub._flush_chat_injects()
    assert stub._mid_turn_store.load_all() == []
    assert "chat_inject_delivered" in stub.events.kinds()


def test_signal_turn_gets_both_its_follow_up_and_the_chat_correction(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)
    ch = ChannelRef(transport="signal", address="+15551234567", durable=True)

    async def turn(s):
        s._current_reply_channel = ch
        s._current_principal_display_name = "Jason"
        s._mid_turn_inbox["signal:+15551234567"] = [("also this", object(), "e0")]
        assert s.inject_chat_message(_inj(cfg)) == "injected"
        return await _post(s)

    out = _in_turn(stub, "signal", turn)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "Jason: also this" in ctx and "Jason: bible" in ctx
    assert stub._mid_turn_inbox == {}


def test_replied_turn_falls_back(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        s._current_turn_replied = True
        return s.inject_chat_message(_inj(cfg))

    assert _in_turn(stub, "signal", turn) == "next-turn"
    assert chat_claim.claimed_as(cfg.surface_dir, AT) is None
    assert (cfg.surface_dir / SURFACE).exists()


def test_idle_flush_turn_never_takes_a_correction(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        return s.inject_chat_message(_inj(cfg))

    assert _in_turn(stub, "idle_flush", turn) == "next-turn"


def test_background_completion_turn_without_kind_takes_it(tmp_path):
    """A worker completion for surface-origin work runs with no turn kind
    and no channel — still a live turn Jason may be correcting."""
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        s._current_turn_kind = None
        assert s.inject_chat_message(_inj(cfg)) == "injected"
        return await _post(s)

    out = _in_turn(stub, None, turn)
    assert "Jason: bible" in out["hookSpecificOutput"]["additionalContext"]


def test_live_turn_counter_tracks_non_silent_runs(tmp_path):
    seen = {}

    class _TR:
        async def run_turn(self, prompt, **kw):
            seen[kw["silent"]] = stub._live_turns
            return ""

    stub = SimpleNamespace(turn_runner=_TR(), _current_turn_kind=None)
    run = SpeakingDaemon._run_turn.__get__(stub)
    asyncio.run(run("p", turn_id="t", outbound_recipient=None))
    asyncio.run(run("p", turn_id="t", outbound_recipient=None, silent=True))
    assert seen == {False: 1, True: 0}
    assert stub._live_turns == 0


def test_its_own_turn_already_claimed_it(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    chat_claim.claim(cfg.surface_dir, AT, chat_claim.CANCELLED)  # Edit won
    stub = _Stub(tmp_path)

    async def turn(s):
        return s.inject_chat_message(_inj(cfg))

    assert _in_turn(stub, "surface", turn) == "gone"
    assert stub._mid_turn_inbox == {}


def test_undrained_injection_falls_back_and_is_never_dropped(tmp_path):
    """Tool-less turn: the turn ends before another tool call. The claim is
    released (Edit works again) and the surface runs as its own turn."""
    from alice_speaking._dispatch import handle_surface

    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        assert s.inject_chat_message(_inj(cfg)) == "injected"

    _in_turn(stub, "surface", turn)
    stub._flush_chat_injects()  # consumer, under the lock, at turn end
    assert stub._mid_turn_inbox == {}
    assert chat_claim.claimed_as(cfg.surface_dir, AT) is None
    assert (cfg.surface_dir / SURFACE).exists()
    assert ("chat_inject_fallback", {"count": 1, "reason": "turn-ended"}) in stub.events.emitted
    # Its own queued surface event then runs as the next turn.
    seen: list = []
    asyncio.run(handle_surface(_surface_ctx(seen, tmp_path), SimpleNamespace(path=cfg.surface_dir / SURFACE)))
    assert len(seen) == 1 and "bible" in seen[0]


def test_own_delivered_claim_still_runs_surface_if_release_failed(tmp_path):
    from alice_speaking._dispatch import handle_surface

    cfg = _cfg(tmp_path)
    _seed(cfg)
    assert chat_claim.claim(cfg.surface_dir, AT, chat_claim.DELIVERED)
    seen: list = []
    asyncio.run(handle_surface(_surface_ctx(seen, tmp_path), SimpleNamespace(path=cfg.surface_dir / SURFACE)))
    assert len(seen) == 1


def test_delivered_injection_makes_queued_surface_event_a_noop(tmp_path):
    from alice_speaking._dispatch import handle_surface

    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        s.inject_chat_message(_inj(cfg))
        await _post(s)

    _in_turn(stub, "surface", turn)
    seen: list = []
    asyncio.run(handle_surface(_surface_ctx(seen, tmp_path), SimpleNamespace(path=cfg.surface_dir / SURFACE)))
    assert seen == []


def test_pi_steer_turn_gets_the_correction_block(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)

    async def turn(s):
        # Injected before the kernel launched: the steer inbox opening
        # hands it over; injected after: pushed straight in.
        assert s.inject_chat_message(_inj(cfg)) == "injected"
        inbox = s._open_pi_steer("turn1")
        files = sorted((tmp_path / "state" / "pi-steer" / "turn1").iterdir())
        texts = [f.read_text() for f in files]
        inbox.close()
        return texts

    texts = _in_turn(stub, "surface", turn)
    assert any("mid-turn correction" in t and "Jason: bible" in t for t in texts)


def test_pi_claimed_steer_at_turn_end_counts_as_delivered(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    stub = _Stub(tmp_path)
    steer = PiSteerInbox(tmp_path / "steer").open()
    stub._pi_steer = steer

    async def turn(s):
        assert s.inject_chat_message(_inj(cfg)) == "injected"

    _in_turn(stub, "surface", turn)
    (eid,) = [e for _t, _e, e in stub._mid_turn_inbox[chat_inject.INJECT_KEY]]
    # pi's extension claimed the file (rename) but its receipt hasn't landed.
    (f,) = [p for p in (tmp_path / "steer").iterdir()]
    f.rename(f.with_name(f.name + ".claimed"))
    stub._flush_chat_injects()
    assert not (cfg.surface_dir / SURFACE).exists(), "treated as delivered"
    assert eid


# ── watcher tick: request file → daemon ────────────────────────────────


def test_process_requests_end_to_end(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    ss.handle_chat_send_now(cfg, {"key": "k", "target": {"id": "j1"}})
    stub = _Stub(tmp_path)

    async def turn(s):
        n = chat_inject.process_requests(s, cfg.surface_dir)
        return n, await _post(s)

    n, out = _in_turn(stub, "surface", turn)
    assert n == 1
    assert "Jason: bible" in out["hookSpecificOutput"]["additionalContext"]
    assert not list(cfg.surface_dir.glob(".inject-*"))


def test_process_requests_consumes_stale_and_bad_requests(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    ss.handle_chat_send_now(cfg, {"key": "k", "target": {"id": "j1"}})
    (cfg.surface_dir / SURFACE).unlink()  # delivered by its own turn meanwhile
    (cfg.surface_dir / ".inject-bad.json").write_text("{nope")
    stub = _Stub(tmp_path)
    assert chat_inject.process_requests(stub, cfg.surface_dir) == 0
    assert not list(cfg.surface_dir.glob(".inject-*"))
    assert {"chat_inject_gone", "chat_inject_bad_request"} <= set(stub.events.kinds())


def test_request_with_mismatched_surface_is_ignored(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    chat_claim.inject_request_path(cfg.surface_dir, "other-at").write_text(
        json.dumps({"message_at": "other-at", "surface": SURFACE, "text": "x"})
    )
    stub = _Stub(tmp_path)
    assert chat_inject.process_requests(stub, cfg.surface_dir) == 0
    assert (cfg.surface_dir / SURFACE).exists()


# helpers


def _surface_ctx(seen, tmp_path):
    async def run_turn(prompt, turn_id, outbound_recipient, **kw):
        seen.append(prompt)

    return SimpleNamespace(
        events=_Events(),
        _current_turn_kind=None,
        turn_runner=_Runner(tmp_path / "status"),
        _run_turn=run_turn,
        _surface_watcher=SimpleNamespace(settle_unresolved=lambda p, **kw: "archived"),
    )


def test_the_block_names_this_installs_owner(monkeypatch):
    from alice_speaking.internal import chat_inject

    monkeypatch.setenv("ALICE_OWNER_NAME", "Robin")
    block = chat_inject.format_block(["wait"])
    assert "Robin sent a mid-turn correction" in block and "Robin: wait" in block
    assert "Jason" not in block
    monkeypatch.delenv("ALICE_OWNER_NAME")
    assert "Jason: wait" in chat_inject.format_block(["wait"])
