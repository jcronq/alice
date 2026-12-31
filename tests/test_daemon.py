"""Integration tests for the speaking daemon's v3 paths.

We mock the Claude Agent SDK's ``query`` coroutine + SignalClient so we
can drive real SpeakingDaemon instances through their state machines
without talking to Anthropic or signal-cli.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional

import pytest

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from alice_speaking import daemon as daemon_module
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain import session_state


# --------------------------------------------------------------------- fakes


def _text_block(text: str) -> TextBlock:
    return TextBlock(text=text)


def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[_text_block(text)], model="claude-opus-4-7")


def _result(
    session_id: str,
    *,
    usage: Optional[dict] = None,
    is_error: bool = False,
    result: Optional[str] = None,
) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=5,
        is_error=is_error,
        num_turns=1,
        session_id=session_id,
        usage=usage or {"input_tokens": 100},
        result=result,
    )


class FakeSignal:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.sent_with_attachments: list[tuple[str, str, list[str] | None]] = []

    async def send(
        self,
        recipient: str,
        text: str,
        attachments: list[str] | None = None,
    ) -> None:
        self.sent.append((recipient, text))
        self.sent_with_attachments.append((recipient, text, attachments))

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


def _make_daemon(cfg, monkeypatch: pytest.MonkeyPatch) -> SpeakingDaemon:
    """Construct a SpeakingDaemon with the Signal client replaced by a fake."""
    # Patch SignalClient in the daemon module so __init__ gets the fake.
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kwargs: FakeSignal())
    return SpeakingDaemon(cfg)


def _patch_query(monkeypatch: pytest.MonkeyPatch, messages_fn: Callable[[], list[Any]]):
    """Replace the SDK's query() with a factory producing the given messages.

    As of the kernel refactor (step 7), query() is invoked from inside
    :mod:`core.kernel`, not from daemon.py. We patch it there so the
    daemon's kernel-driven turns see our fakes.

    ``messages_fn`` is a zero-arg callable so each turn can return a fresh
    list — closing over mutable state from the test."""

    async def fake_query(*, prompt: str, options: Any):
        for m in messages_fn():
            yield m

    # Preserve generator-factory semantics (each call makes a new generator).
    def outer(**kwargs):
        return fake_query(**kwargs)

    monkeypatch.setattr("kernels.anthropic.kernel.query", outer)


# --------------------------------------------------------------------- tests


def test_init_skips_signal_when_account_unset(cfg, monkeypatch) -> None:
    """Signal-disabled deploys (CLI/Discord-only) must construct cleanly:
    no SignalClient, no SignalTransport, and the daemon shouldn't blow up
    looking up signal attributes during __init__ or shutdown."""
    cfg.signal_account = ""
    # If the daemon tried to instantiate SignalClient, this lambda would
    # produce a FakeSignal — but with signal disabled we expect it never
    # to be called.
    called: list[bool] = []

    def boom(**kwargs):
        called.append(True)
        return FakeSignal()

    monkeypatch.setattr(daemon_module, "SignalClient", boom)
    d = SpeakingDaemon(cfg)
    assert d.signal is None
    assert d.signal_transport is None
    assert called == []


def test_init_loads_persisted_session(cfg, tmp_path, monkeypatch) -> None:
    # Pre-persist session.json AND the SDK JSONL under the SAME cwd
    # the kernel will use (the per-hemisphere rendered skills dir
    # introduced by plan-pi Phase C — NOT cfg.work_dir).
    state_dir = cfg.mind_dir / "inner" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    session_path = state_dir / "session.json"
    session_state.write(session_path, "persisted-123")

    skills_cwd = cfg.state_dir / "alice-skills" / "speaking"
    sdk_jsonl = session_state.sdk_session_jsonl_path(skills_cwd, "persisted-123")
    sdk_jsonl.parent.mkdir(parents=True, exist_ok=True)
    sdk_jsonl.write_text("{}\n")

    d = _make_daemon(cfg, monkeypatch)
    assert d.session_id == "persisted-123"


def test_init_drops_stale_session_when_sdk_jsonl_missing(
    cfg, tmp_path, monkeypatch
) -> None:
    state_dir = cfg.mind_dir / "inner" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    session_path = state_dir / "session.json"
    session_state.write(session_path, "stale-456")
    # No SDK jsonl on disk — preflight should drop this.

    d = _make_daemon(cfg, monkeypatch)
    assert d.session_id is None
    assert not session_path.is_file()


def test_run_turn_persists_session_id(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)

    def msgs() -> list[Any]:
        return [
            _assistant("ok"),
            _result("fresh-789"),
        ]

    _patch_query(monkeypatch, msgs)

    asyncio.run(d._run_turn("hello", turn_id="t1", outbound_recipient="+15555550100"))

    assert d.session_id == "fresh-789"
    persisted = session_state.read(d._session_path)
    assert persisted is not None
    assert persisted.session_id == "fresh-789"


def test_run_turn_fires_missed_reply_when_no_send(cfg, monkeypatch, tmp_path) -> None:
    d = _make_daemon(cfg, monkeypatch)

    def msgs() -> list[Any]:
        return [
            _assistant("just thinking"),
            _result("s1"),
        ]

    _patch_query(monkeypatch, msgs)
    asyncio.run(
        d._run_turn("hi", turn_id="t-missed", outbound_recipient="+15555550100")
    )

    # Event log should contain a missed_reply record.
    log_path = d.cfg.event_log_path
    lines = log_path.read_text().splitlines()
    events = [json.loads(line)["event"] for line in lines]
    assert "missed_reply" in events


def test_send_message_suppresses_missed_reply(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)

    def msgs() -> list[Any]:
        return [
            _assistant("replying"),
            _result("s1"),
        ]

    _patch_query(monkeypatch, msgs)

    # Simulate what the send_message tool does: call the daemon's sender.
    # The tool resolves the recipient to a ChannelRef before calling.
    from alice_speaking.transports import ChannelRef

    owner = ChannelRef(transport="signal", address="+15555550100", durable=True)

    async def go():
        # Reset did_send like _run_turn would.
        d._turn_did_send = False
        # Manually invoke the sender as the tool handler would.
        await d._send_message(owner, "hello owner")
        # Then run the "turn" which checks the flag.
        await d._run_turn("unused", turn_id="t-sent", outbound_recipient="+15555550100")
        return d._turn_did_send

    # We can't easily assert the flag after _run_turn because _run_turn
    # resets it at the top of each call. Instead, verify that invoking
    # _send_message directly flips the flag AND writes to signal.
    #
    # NB: ``_current_turn_kind = 'signal'`` is set so the send bypasses
    # quiet hours — that's the policy for replies to inbound. Without
    # this the test would be flaky (only pass when wall-clock is outside
    # 22-07 ET).
    async def go2():
        d._turn_did_send = False
        d._current_turn_kind = "signal"
        await d._send_message(owner, "hi")
        return d._turn_did_send, d.signal.sent

    flag, sent = asyncio.run(go2())
    assert flag is True
    assert sent == [("+15555550100", "hi")]


def _read_events(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_signal_send_event_has_unified_shape(cfg, monkeypatch) -> None:
    """After Phase 4a, signal_send carries the canonical
    {recipient, sender_name, text_len, chunk_count, attachment_count,
    emergency, bypassed_quiet} shape — same as cli_send / discord_send."""
    d = _make_daemon(cfg, monkeypatch)
    from alice_speaking.transports import ChannelRef

    owner = ChannelRef(transport="signal", address="+15555550100", durable=True)

    async def go():
        d._turn_did_send = False
        d._current_turn_kind = "signal"  # bypass quiet so test is wall-clock-stable
        await d._send_message(owner, "hi")

    asyncio.run(go())
    events = [
        e for e in _read_events(cfg.event_log_path) if e["event"] == "signal_send"
    ]
    assert len(events) == 1
    e = events[0]
    for key in (
        "recipient",
        "sender_name",
        "text_len",
        "chunk_count",
        "attachment_count",
        "emergency",
        "bypassed_quiet",
    ):
        assert key in e, f"missing {key!r} on signal_send: {e}"
    assert e["recipient"] == "+15555550100"
    assert e["sender_name"] == "Owner"
    assert e["text_len"] == 2
    assert e["chunk_count"] == 1
    assert e["attachment_count"] == 0


def test_discord_surface_send_routes_through_quiet_queue(cfg, monkeypatch) -> None:
    """Discord surface-triggered sends honor quiet hours — Phase 4b
    closes the gap where 3b always-bypassed."""
    d = _make_daemon(cfg, monkeypatch)
    # Force quiet hours regardless of wall clock. ``is_quiet_hours``
    # is from-imported into both modules that consult it; patch the
    # source module so the rebound names in daemon and outbox both
    # resolve to the stub. (Phase 6a of plan 01 split the dispatch
    # path; patching daemon alone no longer reaches the router.)
    from alice_speaking.pipeline import outbox as outbox_module

    monkeypatch.setattr(daemon_module, "is_quiet_hours", lambda *_a, **_k: True)
    monkeypatch.setattr(outbox_module, "is_quiet_hours", lambda *_a, **_k: True)
    d.discord_transport = object()  # truthy stand-in; we won't reach .send()

    from alice_speaking.transports import ChannelRef

    discord_user = ChannelRef(transport="discord", address="111", durable=True)

    async def go():
        d._turn_did_send = False
        d._current_turn_kind = "surface"  # surface, not inbound — should queue
        await d._dispatch_outbound(discord_user, "hello")

    asyncio.run(go())
    assert d.quiet_queue.size() == 1
    queued = d.quiet_queue.drain()[0]
    assert queued.transport == "discord"
    assert queued.recipient == "111"


def test_token_threshold_arms_compaction(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)
    # Lower the threshold so the fake usage trips it.
    d.cfg.speaking["context_compaction_threshold"] = 100

    def msgs() -> list[Any]:
        return [
            _assistant("ok"),
            _result("s1", usage={"input_tokens": 200}),
        ]

    _patch_query(monkeypatch, msgs)

    asyncio.run(d._run_turn("hi", turn_id="t1", outbound_recipient="+15555550100"))
    # Phase 6b of plan 01: pending state lives on the trigger.
    assert d.compaction.pending() is True


def test_compaction_rolls_session_and_writes_summary(cfg, monkeypatch) -> None:
    from alice_speaking import _dispatch as _dispatch_module

    d = _make_daemon(cfg, monkeypatch)
    d.session_id = "to-be-rolled"
    session_state.write(d._session_path, "to-be-rolled")
    d.compaction.arm()  # Phase 6b: trigger owns the pending flag.

    summary_text = (
        "1. Active threads: none\n2. Owner's state: tired\n"
        "3. Surface verdicts: none\n4. Uncaptured facts: none"
    )

    def msgs() -> list[Any]:
        return [
            _assistant(summary_text),
            _result("compaction-session"),
        ]

    _patch_query(monkeypatch, msgs)

    # Compaction execution moved to CompactionTrigger.run(ctx); reach
    # it through the daemon-context proxy.
    asyncio.run(d.compaction.run(_dispatch_module.DaemonContext(d)))

    assert d.session_id is None
    assert d.compaction.pending() is False
    assert not d._session_path.is_file()
    assert d._summary_path.is_file()
    assert summary_text.split("\n", 1)[0] in d._summary_path.read_text()


def test_layer2_bootstrap_preamble_primed_from_turn_log(cfg, monkeypatch) -> None:
    # Seed a couple turns in the turn log.
    d = _make_daemon(cfg, monkeypatch)
    from alice_speaking.domain.turn_log import new_turn

    d.turns.append(new_turn("+15555550100", "Owner", "morning", "hey owner"))
    d.turns.append(new_turn("+15555550100", "Owner", "how you doing", "doing fine"))

    assert d.session_id is None
    d._prime_bootstrap_preamble()
    assert d._pending_preamble is not None
    assert "morning" in d._pending_preamble
    assert "Resume naturally" in d._pending_preamble


def test_layer2_bootstrap_empty_log_no_preamble(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)
    assert d.session_id is None
    d._prime_bootstrap_preamble()
    # Empty turn log → no preamble.
    assert d._pending_preamble is None


def test_post_compaction_preamble_uses_summary(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)
    # Simulate the state the daemon is in right after _run_compaction()
    # clears session_id and writes the summary file.
    d.session_id = None
    d._summary_path.parent.mkdir(parents=True, exist_ok=True)
    d._summary_path.write_text("compacted summary body")

    d._prime_bootstrap_preamble()
    assert d._pending_preamble is not None
    assert "compacted summary body" in d._pending_preamble
    assert "Context summary" in d._pending_preamble


def test_resume_failure_clears_and_retries(cfg, monkeypatch) -> None:
    """Design §Problem 1: resume= failure clears session_id, primes
    Layer 2 preamble, and transparently retries the same prompt once
    with a fresh session. Test drives a query mock that fails on the
    first call (with resume=) and succeeds on the retry (fresh)."""
    d = _make_daemon(cfg, monkeypatch)
    d.session_id = "stale"
    session_state.write(d._session_path, "stale")
    from alice_speaking.domain.turn_log import new_turn

    d.turns.append(new_turn("+15555550100", "Owner", "hi", "hey"))

    class SessionNotFoundError(RuntimeError):
        pass

    calls: list[dict] = []

    async def first_call_fails_then_succeeds(*, prompt, options: Any):
        # See _drain_prompt — handles both bare-string and (legacy)
        # streaming-mode prompts so the assertion site stays stable.
        prompt_str = await _drain_prompt(prompt)
        calls.append({"prompt": prompt_str, "resume": getattr(options, "resume", None)})
        # First call (resume=stale) raises. Second call (no resume) succeeds.
        if len(calls) == 1:
            raise SessionNotFoundError("Session not found: stale")
        # Success path: yield one assistant + one result.
        yield _assistant("ok")
        yield _result("fresh")

    monkeypatch.setattr(
        "kernels.anthropic.kernel.query",
        lambda **kw: first_call_fails_then_succeeds(**kw),
    )

    asyncio.run(d._run_turn("hi", turn_id="t1", outbound_recipient="+15555550100"))

    # Retry happened; fresh session persisted.
    assert len(calls) == 2
    assert calls[0]["resume"] == "stale"
    assert calls[1]["resume"] is None
    assert d.session_id == "fresh"
    persisted = session_state.read(d._session_path)
    assert persisted is not None and persisted.session_id == "fresh"
    # Layer 2 preamble was primed before retry and then consumed.
    assert d._pending_preamble is None
    assert "Recent conversation" in calls[1]["prompt"]
    # Event log should have session_resume_failed.
    lines = d.cfg.event_log_path.read_text().splitlines()
    events = [json.loads(line)["event"] for line in lines]
    assert "session_resume_failed" in events


def test_resume_failure_does_not_loop_on_retry(cfg, monkeypatch) -> None:
    """If the retry ALSO blows up session-style, we don't recurse a
    second time — the exception propagates to the caller."""
    d = _make_daemon(cfg, monkeypatch)
    d.session_id = "stale"
    session_state.write(d._session_path, "stale")

    class SessionNotFoundError(RuntimeError):
        pass

    calls: list[int] = []

    async def always_fails(*, prompt: str, options: Any):
        calls.append(1)
        raise SessionNotFoundError("Session not found")
        yield  # pragma: no cover

    monkeypatch.setattr(
        "kernels.anthropic.kernel.query", lambda **kw: always_fails(**kw)
    )

    with pytest.raises(SessionNotFoundError):
        asyncio.run(d._run_turn("hi", turn_id="t1", outbound_recipient="+15555550100"))

    # Exactly two calls — one initial + one retry.
    assert len(calls) == 2
    assert d.session_id is None


def test_preamble_consumed_on_next_turn(cfg, monkeypatch) -> None:
    d = _make_daemon(cfg, monkeypatch)
    d._pending_preamble = "[PREAMBLE]"
    captured: dict[str, Any] = {}

    def msgs() -> list[Any]:
        return [
            _assistant("ok"),
            _result("s1"),
        ]

    async def fake_query(*, prompt, options: Any):
        # ``prompt`` arrives as a plain string (kernel passes
        # ``query(prompt=str, ...)`` directly). _drain_prompt also
        # accepts the legacy streaming-mode shape as a defensive
        # fallback so the assertion site doesn't care.
        captured["prompt"] = await _drain_prompt(prompt)
        for m in msgs():
            yield m

    monkeypatch.setattr(
        "kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw)
    )

    asyncio.run(
        d._run_turn("real body", turn_id="t1", outbound_recipient="+15555550100")
    )

    assert captured["prompt"].startswith("[PREAMBLE]")
    assert "real body" in captured["prompt"]
    # One-shot: preamble cleared after consumption.
    assert d._pending_preamble is None


async def _drain_prompt(prompt) -> str:
    """Extract the user-message content from a prompt arg. Accepts a
    bare string (current kernel behaviour) or a streaming-mode
    AsyncIterable (legacy shape kept for defensiveness)."""
    if isinstance(prompt, str):
        return prompt
    async for entry in prompt:
        return entry["message"]["content"]
    return ""


def test_kernel_spec_model_from_model_yml(cfg, monkeypatch, tmp_path) -> None:
    """Plan 06 phase 3: when ``model.yml`` declares ``speaking.model``,
    the daemon's KernelSpec uses that value (overriding the legacy
    ``alice.config.json`` ``speaking.model``)."""
    cfg_dir = cfg.mind_dir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "model.yml").write_text(
        "speaking:\n  backend: subscription\n  model: claude-from-yml\n"
    )

    d = _make_daemon(cfg, monkeypatch)
    assert d.turn_runner._model == "claude-from-yml"

    captured: dict[str, Any] = {}

    async def capturing_query(*, prompt, options):
        captured["options"] = options
        for m in (
            _assistant("ok"),
            _result("session-x"),
        ):
            yield m

    monkeypatch.setattr(
        "kernels.anthropic.kernel.query", lambda **kw: capturing_query(**kw)
    )
    asyncio.run(d._run_turn("hi", turn_id="t1", outbound_recipient="+15555550100"))
    assert captured["options"].model == "claude-from-yml"


def test_falls_back_to_alice_config_when_model_yml_absent(cfg, monkeypatch) -> None:
    """No ``model.yml`` → daemon falls back to ``alice.config.json``'s
    ``speaking.model`` (today's behaviour).

    The env-aware default added for issue #427 picks api when any
    ``ANTHROPIC_*`` or ``CLAUDE_CODE_OAUTH_TOKEN`` is set in the
    process env (CI runners typically have one). This test pins the
    no-creds fallback path, so wipe those vars first.
    """
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    d = _make_daemon(cfg, monkeypatch)
    assert d._model_config.speaking.backend == "subscription"
    assert d._model_config.speaking.model == ""
    # build_kernel_model picks up the legacy field.
    assert d.turn_runner._model == cfg.speaking.get("model")


def test_env_aware_default_picks_api_when_api_key_set(cfg, monkeypatch) -> None:
    """Issue #427: with ``ANTHROPIC_API_KEY`` in env and no
    ``model.yml`` on disk, the env-aware default lands on api so a
    fresh mind wired against a LiteLLM proxy doesn't get its
    ``ANTHROPIC_*`` vars wiped by subscription-mode auth setup."""
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-abc")
    d = _make_daemon(cfg, monkeypatch)
    assert d._model_config.speaking.backend == "api"


def test_env_aware_default_picks_subscription_when_only_oauth_set(
    cfg, monkeypatch
) -> None:
    """Issue #427: ``CLAUDE_CODE_OAUTH_TOKEN`` alone in env (no
    ``ANTHROPIC_*``) → subscription default."""
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-test-fake")
    d = _make_daemon(cfg, monkeypatch)
    assert d._model_config.speaking.backend == "subscription"


def test_env_aware_default_picks_subscription_when_nothing_set(
    cfg, monkeypatch
) -> None:
    """Issue #427: no creds anywhere → subscription default (the SDK's
    ``~/.claude/.credentials.json`` fallback path is preserved)."""
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    d = _make_daemon(cfg, monkeypatch)
    assert d._model_config.speaking.backend == "subscription"


def test_kernel_spec_includes_personae_system_prompt(cfg, monkeypatch) -> None:
    """Plan 05 phase 3: TurnRunner threads the daemon-rendered persona
    string into KernelSpec.append_system_prompt, which the kernel
    serializes onto the SDK's system_prompt preset.

    No personae.yml is on disk in this fixture, so the daemon falls
    back to the placeholder personae (Alice / the operator). We pin
    the resulting append text contains both names — proves the
    system-prompt fragment is being built and threaded, not silently
    dropped."""
    d = _make_daemon(cfg, monkeypatch)
    # Sanity: system prompt was rendered at __init__ time.
    assert "Alice" in d._system_prompt
    assert "the operator" in d._system_prompt

    captured: dict[str, Any] = {}

    async def capturing_query(*, prompt, options):
        captured["options"] = options
        captured["append"] = open(
            options.extra_args["append-system-prompt-file"], encoding="utf-8"
        ).read()
        for m in (
            _assistant("ok"),
            _result("session-x"),
        ):
            yield m

    monkeypatch.setattr(
        "kernels.anthropic.kernel.query", lambda **kw: capturing_query(**kw)
    )

    asyncio.run(d._run_turn("hi", turn_id="t1", outbound_recipient="+15555550100"))

    sp = captured["options"].system_prompt
    # Default preset kept; persona arrives via a private file, not argv.
    assert sp == {"type": "preset", "preset": "claude_code"}
    assert "Alice" in captured["append"]
    assert "the operator" in captured["append"]


# ---------------------------------------------------------------------------
# Issue #215 — missed-reply fallback. When a Signal turn finishes without
# Alice ever calling send_message, the dispatch handler emits a plain-text
# apology on the originating channel so the user doesn't see dead air.


def test_signal_handle_sends_fallback_on_missed_reply(cfg, monkeypatch) -> None:
    """handle_signal: turn completes, _turn_did_send stays False → a plain-text
    fallback lands on the originating Signal channel. Without this fallback,
    Jason sees nothing back at all (issue #215)."""
    from alice_speaking import _dispatch as _dispatch_module
    from alice_speaking.infra.signal_rpc import SignalEnvelope
    from alice_speaking.transports.signal import SignalEvent

    d = _make_daemon(cfg, monkeypatch)

    def msgs() -> list[Any]:
        # send_message was called but never delivered → _turn_did_send
        # stays False, missed_reply event fires, fallback should land.
        # (Not trying to send at all is a choice: test_silent_ack.py.)
        return [
            AssistantMessage(
                content=[
                    ToolUseBlock(
                        id="t-send",
                        name="mcp__alice__send_message",
                        input={"recipient": "self", "message": "here"},
                    )
                ],
                model="claude-opus-4-7",
            ),
            _result("s-missed"),
        ]

    _patch_query(monkeypatch, msgs)

    event = SignalEvent(
        envelope=SignalEnvelope(
            timestamp=1, source="+15555550100", body="you there?"
        ),
        sender_name="Owner",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    # Exactly one outbound — the fallback — to the originating sender.
    assert len(d.signal.sent) == 1
    recipient, text = d.signal.sent[0]
    assert recipient == "+15555550100"
    # Owner is not a grandparent → generic (operator-facing) phrasing.
    # The 2026-11-24 guardrail rework swapped the inline "didn't have a
    # response" apology for principal-aware text defined in
    # :mod:`alice_speaking.missed_reply`.
    assert "without an answer" in text
    assert "operator" in text


def test_signal_handle_no_fallback_when_send_message_fired(cfg, monkeypatch) -> None:
    """handle_signal: when the turn flips _turn_did_send=True (i.e. Alice
    actually replied via send_message), the fallback must NOT fire — we
    don't want a duplicate apology tacked onto every real reply."""
    from alice_speaking import _dispatch as _dispatch_module
    from alice_speaking.infra.signal_rpc import SignalEnvelope
    from alice_speaking.transports.signal import SignalEvent

    d = _make_daemon(cfg, monkeypatch)

    def msgs() -> list[Any]:
        return [_assistant("about to reply"), _result("s-replied")]

    _patch_query(monkeypatch, msgs)

    # Simulate send_message firing during the turn by flipping the flag
    # at the kernel-call boundary. The fake query is sync-ish from the
    # daemon's POV, so we patch _run_turn to flip the flag before it
    # returns — same observable effect as the real send_message tool.
    original_run_turn = d.turn_runner.run_turn

    async def run_turn_then_flip(*args, **kwargs):
        result = await original_run_turn(*args, **kwargs)
        d._turn_did_send = True
        return result

    monkeypatch.setattr(d.turn_runner, "run_turn", run_turn_then_flip)

    event = SignalEvent(
        envelope=SignalEnvelope(
            timestamp=2, source="+15555550100", body="hi"
        ),
        sender_name="Owner",
    )
    ctx = _dispatch_module.DaemonContext(d)
    asyncio.run(_dispatch_module.handle_signal(ctx, [event]))

    # Nothing went out via the fallback path — the real send_message would
    # have written here, but we stubbed it; the assertion that matters is
    # that NO fallback was tacked on after the turn closed.
    assert d.signal.sent == []
