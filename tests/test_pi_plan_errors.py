"""When the ChatGPT plan is the problem, Alice says so in plain words."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.turn_runner import TurnRunner
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.pi.kernel import PiKernel
from kernels.pi.plan_errors import classify

from tests.pi_fake_openai import FakeOpenAI, install, real_pi

needs_pi = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")
NOW = dt.datetime(2026, 12, 23, 22, 0)


@pytest.mark.parametrize(
    "error, kind",
    [
        ("You have hit your ChatGPT usage limit (plus plan). Try again in ~95 min.", "limit"),
        ("OpenAI API error (429): subscription_sharing_usage_limit_exceeded", "limit"),
        ("subscription_sharing_workplace_individual_usage_limit_exceeded", "limit"),
        ("pi exited 1: No API key found for openai.\n\nUse /login", "login"),
        ("No API key for provider: openai-codex", "login"),
        ('OAuth refresh failed for openai: OpenAI OAuth token request failed (400): {"error":"invalid_grant"}', "login"),
        ("OpenAI API error (401): token_expired", "login"),
        # Not the plan's fault: say nothing misleading.
        ("OAuth refresh failed for openai: fetch failed", None),
        ("pi exited 1: No session found matching 'x'", None),
        ("429 rate limited by local proxy", None),
        ("stalled", None),
        ("", None),
        (None, None),
    ],
)
def test_classify(error, kind) -> None:
    problem = classify(error)
    assert (problem.kind if problem else None) == kind


def test_reset_time_is_a_clock_time() -> None:
    def text(minutes: int) -> str:
        return classify(f"ChatGPT usage limit. Try again in ~{minutes} min.").message(NOW)

    assert "at about 11:35 PM." in text(95)
    assert "tomorrow at about 1:00 AM." in text(180)
    assert "on Sunday, December 27 at about 10:00 PM." in text(4 * 24 * 60)
    assert "Settings > Usage" in classify("usage_limit_reached").message(NOW)


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_not_signed_in(tmp_path, monkeypatch) -> None:
    install(monkeypatch, tmp_path, "http://127.0.0.1:9/v1")
    result = await PiKernel(CapturingEmitter()).run(
        "hi", KernelSpec(model="openai/gpt-6.2-sol", cwd=tmp_path, max_seconds=60)
    )
    assert result.is_error and classify(result.error).kind == "login"


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_passes_the_limit_error_through(tmp_path, monkeypatch) -> None:
    error = {"code": "subscription_sharing_usage_limit_exceeded",
             "message": "subscription_sharing_usage_limit_exceeded"}
    with FakeOpenAI([{"status": 429, "error": error}] * 6) as api:
        install(monkeypatch, tmp_path, api.url)
        result = await PiKernel(CapturingEmitter()).run(
            "hi", KernelSpec(model="fake/m", cwd=tmp_path, max_seconds=60)
        )
        assert classify(result.error).kind == "limit"
        assert len(api.requests) == 1  # no point asking again


def _runner(harness: str, sent: list) -> SimpleNamespace:
    async def notify(text, **kw):
        sent.append((text, kw))

    return SimpleNamespace(
        _backend=SimpleNamespace(harness=harness),
        _turn_aborted_notifier=notify,
        _events=CapturingEmitter(),
    )


@pytest.mark.asyncio
async def test_owner_is_told_once_and_other_errors_stay_quiet() -> None:
    sent: list = []
    runner = _runner("pi-mono", sent)
    await TurnRunner._notify_plan_problem(runner, "t", "usage_limit_reached")
    await TurnRunner._notify_plan_problem(runner, "t", "connection reset")
    assert len(sent) == 1
    assert "allowance is used up" in sent[0][0] and sent[0][1] == {"owner_only": True}


@pytest.mark.asyncio
async def test_groups_do_not_hear_about_the_owners_plan() -> None:
    sent: list = []

    async def send(_to, text):
        sent.append(text)

    daemon = SimpleNamespace(_current_group_acl=object(), _send_message=send)
    await SpeakingDaemon._notify_turn_aborted(daemon, "plan", owner_only=True)
    assert sent == []
    await SpeakingDaemon._notify_turn_aborted(daemon, "stuck")
    daemon._current_group_acl = None
    await SpeakingDaemon._notify_turn_aborted(daemon, "plan", owner_only=True)
    assert sent == ["stuck", "plan"]


@pytest.mark.parametrize(
    "backend, wanted, expected",
    [
        ("pi", "openai/gpt-6-luna", "openai/gpt-6-luna"),
        ("pi", "opus-latest", "openai/gpt-6.2-sol"),
        ("pi", "", "openai/gpt-6.2-sol"),
    ],
)
def test_worker_model_on_pi(backend, wanted, expected) -> None:
    daemon = SimpleNamespace(
        turn_runner=SimpleNamespace(_model="openai/gpt-6.2-sol"),
        cfg=SimpleNamespace(speaking={"worker_model": wanted}),
        _model_config=SimpleNamespace(speaking=SimpleNamespace(backend=backend)),
    )
    assert SpeakingDaemon._worker_model(daemon) == expected
