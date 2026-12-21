"""alice-console Claude-plan usage: token choice, backoff, stale-serve, single-flight.

Fake upstream only (httpx.MockTransport) — never api.anthropic.com.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))
from backend import nav  # noqa: E402

NOW_MS = 1_800_000_000_000
GOOD = {"five_hour": {"utilization": 12.0, "resets_at": None},
        "seven_day": {"utilization": 41.0, "resets_at": "2026-12-28T01:00:00+00:00"}}


def _creds(path: Path, token: str, expires_at: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    oauth = {"accessToken": token}
    if expires_at is not None:
        oauth["expiresAt"] = expires_at
    path.write_text(json.dumps({"claudeAiOauth": oauth}))


# ─── token selection ───

def test_tokens_skip_expired_and_keep_order(tmp_path):
    _creds(tmp_path / ".alice-claude/.credentials.json", "tok-alice", NOW_MS - 1)
    _creds(tmp_path / ".claude/.credentials.json", "tok-host", NOW_MS + 60_000)
    usable, expired = nav.usage_tokens(tmp_path, env={}, now_ms=NOW_MS)
    assert usable == [(str(tmp_path / ".claude/.credentials.json"), "tok-host")]
    assert expired == [str(tmp_path / ".alice-claude/.credentials.json")]


def test_tokens_first_fresh_file_wins_then_env_file(tmp_path):
    _creds(tmp_path / ".alice-claude/.credentials.json", "tok-alice", NOW_MS + 1)
    _creds(tmp_path / ".claude/.credentials.json", "tok-host", None)  # no expiry → assumed live
    (tmp_path / ".config/alice").mkdir(parents=True)
    (tmp_path / ".config/alice/alice.env").write_text("FOO=1\nCLAUDE_CODE_OAUTH_TOKEN='tok-env'\n")
    usable, _ = nav.usage_tokens(tmp_path, env={}, now_ms=NOW_MS)
    assert [t for _, t in usable] == ["tok-alice", "tok-host", "tok-env"]
    assert usable[-1][0] == "CLAUDE_CODE_OAUTH_TOKEN"  # label, never the token


def test_tokens_paths_env_var_and_process_env(tmp_path):
    _creds(tmp_path / "a.json", "tok-a", NOW_MS + 1)
    _creds(tmp_path / ".claude/.credentials.json", "tok-host", NOW_MS + 1)
    env = {"ALICE_CONSOLE_CLAUDE_CREDENTIALS": f"{tmp_path}/a.json:{tmp_path}/missing.json",
           "CLAUDE_CODE_OAUTH_TOKEN": "tok-proc"}
    usable, _ = nav.usage_tokens(tmp_path, env=env, now_ms=NOW_MS)
    assert [t for _, t in usable] == ["tok-a", "tok-proc"]


# ─── endpoint behaviour ───

class Upstream:
    """Scripted fake of /api/oauth/usage."""

    def __init__(self):
        self.calls: list[str] = []
        self.replies: list[httpx.Response] = []
        self.gate: asyncio.Event | None = None

    async def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["anthropic-beta"] == "oauth-2025-04-20"
        self.calls.append(req.headers["authorization"].removeprefix("Bearer "))
        if self.gate:
            await self.gate.wait()
        return self.replies.pop(0) if self.replies else httpx.Response(200, json=GOOD)


@pytest.fixture
def env(monkeypatch, tmp_path):
    nav._usage_reset()
    up = Upstream()
    real = httpx.AsyncClient
    monkeypatch.setattr(nav.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(up.handler), **kw))
    clock = {"t": 1000.0}
    monkeypatch.setattr(nav, "_now", lambda: clock["t"])
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ALICE_CONSOLE_CLAUDE_CREDENTIALS", raising=False)
    monkeypatch.setenv("ALICE_CONSOLE_ENV_FILE", str(tmp_path / "none.env"))
    _creds(tmp_path / ".claude/.credentials.json", "tok-host", None)
    yield up, clock, tmp_path
    nav._usage_reset()


def run(coro):
    return asyncio.run(coro)


def test_success_cached_for_ttl(env):
    up, clock, home = env
    d = run(nav.get_usage(home))
    assert d["available"] and d["stale"] is False and d["seven_day"]["used_pct"] == 41.0
    clock["t"] += nav.USAGE_TTL_S - 1
    run(nav.get_usage(home))
    assert len(up.calls) == 1
    clock["t"] += 2
    run(nav.get_usage(home))
    assert len(up.calls) == 2


def test_failure_backs_off_exponentially_and_serves_stale(env):
    up, clock, home = env
    good = run(nav.get_usage(home))
    clock["t"] += nav.USAGE_TTL_S + 1
    up.replies = [httpx.Response(500)] * 10
    d = run(nav.get_usage(home))
    assert d["stale"] is True and d["available"] and d["fetched_at"] == good["fetched_at"]
    assert d["seven_day"] == good["seven_day"] and "500" in d["reason"]
    assert len(up.calls) == 2
    # within the 5-min window: no upstream call, still stale
    clock["t"] += 299
    assert run(nav.get_usage(home))["stale"] is True
    assert len(up.calls) == 2
    expected = [600, 1200, 2400, 3600, 3600]  # after the first 300 s: doubling, capped at 1 h
    clock["t"] += 1
    for delay in expected:
        n = len(up.calls)
        run(nav.get_usage(home))
        assert len(up.calls) == n + 1
        clock["t"] += delay - 1
        run(nav.get_usage(home))
        assert len(up.calls) == n + 1, f"called again before {delay}s"
        clock["t"] += 1
    # recovery clears the backoff and the stale flag
    up.replies = []
    d = run(nav.get_usage(home))
    assert d["stale"] is False and "reason" not in d


def test_429_honors_retry_after(env):
    up, clock, home = env
    up.replies = [httpx.Response(429, headers={"retry-after": "1800"},
                                 json={"error": {"type": "rate_limit_error"}})]
    d = run(nav.get_usage(home))
    assert d == {"available": False, "reason": "Anthropic is rate-limiting the usage check"}
    clock["t"] += 1799
    run(nav.get_usage(home))
    assert len(up.calls) == 1
    clock["t"] += 1
    assert run(nav.get_usage(home))["available"] is True
    assert len(up.calls) == 2


@pytest.mark.parametrize("reply", [None, 429, 500])
def test_50_concurrent_requests_make_exactly_one_upstream_call(env, reply):
    up, clock, home = env
    if reply:
        up.replies = [httpx.Response(reply)]

    async def go():
        up.gate = asyncio.Event()
        tasks = [asyncio.create_task(nav.get_usage(home)) for _ in range(50)]
        await asyncio.sleep(0.05)
        up.gate.set()
        return await asyncio.gather(*tasks)

    results = run(go())
    assert len(up.calls) == 1
    assert len({json.dumps(r, sort_keys=True) for r in results}) == 1
    # and nothing more for the rest of the 5 minutes, success or failure
    clock["t"] += nav.USAGE_TTL_S - 1

    async def burst():
        return await asyncio.gather(*[nav.get_usage(home) for _ in range(50)])

    run(burst())
    assert len(up.calls) == 1


def test_short_retry_after_never_beats_five_minute_floor(env):
    up, clock, home = env
    up.replies = [httpx.Response(429, headers={"retry-after": "5"})]
    run(nav.get_usage(home))
    clock["t"] += nav.USAGE_TTL_S - 1
    run(nav.get_usage(home))
    assert len(up.calls) == 1
    clock["t"] += 1
    run(nav.get_usage(home))
    assert len(up.calls) == 2


def test_attempt_stamped_before_request(env):
    up, clock, home = env

    async def slow():
        up.gate = asyncio.Event()
        t = asyncio.create_task(nav.get_usage(home))
        await asyncio.sleep(0.01)
        clock["t"] += 100  # request takes 100 s to come back
        up.gate.set()
        await t

    run(slow())
    up.gate = None
    clock["t"] += nav.USAGE_TTL_S - 100  # 5 min after SENDING, not after the reply
    run(nav.get_usage(home))
    assert len(up.calls) == 2


def test_rejected_token_moves_to_next_on_next_window(env):
    up, clock, home = env
    _creds(home / ".alice-claude/.credentials.json", "tok-alice", None)
    up.replies = [httpx.Response(401)]
    d = run(nav.get_usage(home))
    assert d["available"] is False and "expired" in d["reason"]
    assert up.calls == ["tok-alice"]  # one call per attempt, no same-round fall-through
    clock["t"] += nav.USAGE_TTL_S
    assert run(nav.get_usage(home))["available"] is True
    assert up.calls == ["tok-alice", "tok-host"]


def test_rejected_token_not_retried_until_file_refreshes(env):
    up, clock, home = env
    up.replies = [httpx.Response(401)]
    run(nav.get_usage(home))
    clock["t"] += nav.USAGE_TTL_S + 100
    assert run(nav.get_usage(home)) == {"available": False, "reason": "Claude login on this host expired"}
    assert len(up.calls) == 1  # same rejected token: no request
    _creds(home / ".claude/.credentials.json", "tok-host-refreshed", None)
    assert run(nav.get_usage(home))["available"] is True
    assert up.calls == ["tok-host", "tok-host-refreshed"]


def test_all_expired_says_login_expired_without_calling(env):
    up, _clock, home = env
    _creds(home / ".claude/.credentials.json", "tok-host", 1)
    d = run(nav.get_usage(home))
    assert d == {"available": False, "reason": "Claude login on this host expired"}
    assert up.calls == []


def test_all_rejected_says_login_expired(env):
    up, _clock, home = env
    up.replies = [httpx.Response(401)]
    d = run(nav.get_usage(home))
    assert d == {"available": False, "reason": "Claude login on this host expired"}
    assert "tok-host" not in json.dumps(d)


def test_token_never_logged(env, caplog):
    up, _clock, home = env
    up.replies = [httpx.Response(429), httpx.Response(401)]
    with caplog.at_level("DEBUG"):
        run(nav.get_usage(home))
    assert "tok-host" not in caplog.text and "HTTP 429" in caplog.text
