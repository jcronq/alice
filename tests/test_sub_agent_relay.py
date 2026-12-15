"""Tests for the sub-agent parent-relay endpoint.

Covers the three contracts the production endpoint has to hold:

- Auth: missing / bad / mismatched tokens return 401. The server
  never leaks which part of auth failed — one uniform 401.
- Surface write: a 202 means the surface markdown actually hit the
  filesystem under ``inner/surface/`` with sane frontmatter.
- Rate limit: the sliding window lets 20 posts through and rejects
  the 21st with 429.

The CLI client (``core.parent_relay``) gets a minimal env-gating
test here too — the "default off when env unset" contract matters
for every sub-Alice deployment that doesn't want to escalate yet.
"""

from __future__ import annotations

import json
import pathlib
from unittest import mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core import parent_relay
from core.sub_agents import SubAgentEntry, SubAgentsConfig, load as load_sub_agents
from viewer.sub_agent_relay import (
    RATE_LIMIT_MAX,
    SubAgentRelayDeps,
    _RateLimiter,
    handle_relay,
    make_deps,
)


def _make_app(deps: SubAgentRelayDeps) -> FastAPI:
    """Minimal FastAPI app wrapping the handler, so we exercise the
    real FastAPI/starlette plumbing rather than calling handle_relay
    with a fabricated Request object."""
    app = FastAPI()

    @app.post("/api/sub-agent/relay")
    async def relay(request: Request):
        return await handle_relay(request, deps)

    return app


def _deps_with_instance(
    mind_dir: pathlib.Path, instance_id: str, token: str
) -> SubAgentRelayDeps:
    cfg = SubAgentsConfig(
        instances=[
            SubAgentEntry(
                instance_id=instance_id,
                token=token,
                display_name="Test Instance",
                token_env=None,
            )
        ]
    )
    # Fresh rate limiter per test — no cross-test contamination.
    return SubAgentRelayDeps(
        config=cfg, mind_dir=mind_dir, rate_limiter=_RateLimiter()
    )


# ---------------------------------------------------------------------------
# Config loader

def test_load_missing_file_returns_empty(tmp_path: pathlib.Path) -> None:
    cfg = load_sub_agents(tmp_path / "nope.yaml")
    assert cfg.token_map() == {}


def test_load_resolves_token_env(tmp_path: pathlib.Path) -> None:
    yaml_path = tmp_path / "sub_agents.yaml"
    yaml_path.write_text(
        "instances:\n"
        "  exp-bazz:\n"
        "    display_name: 'Experimental'\n"
        "    token_env: TEST_TOKEN_EXP_BAZZ\n"
    )
    cfg = load_sub_agents(yaml_path, env={"TEST_TOKEN_EXP_BAZZ": "sekrit"})
    assert cfg.token_map() == {"sekrit": "exp-bazz"}
    assert cfg.display_name("exp-bazz") == "Experimental"


def test_load_drops_unresolved_token(tmp_path: pathlib.Path) -> None:
    """An instance whose env var is unset is loaded but excluded from
    the token map — requests from it get a uniform 401. That's the
    "graceful partial config" behaviour from the design."""
    yaml_path = tmp_path / "sub_agents.yaml"
    yaml_path.write_text(
        "instances:\n"
        "  live:\n"
        "    token_env: SET_ME\n"
        "  stub:\n"
        "    token_env: NEVER_SET\n"
    )
    cfg = load_sub_agents(yaml_path, env={"SET_ME": "yep"})
    assert cfg.token_map() == {"yep": "live"}


def test_load_literal_token_fallback(tmp_path: pathlib.Path) -> None:
    yaml_path = tmp_path / "sub_agents.yaml"
    yaml_path.write_text(
        "instances:\n"
        "  lit:\n"
        "    token: direct-value\n"
    )
    cfg = load_sub_agents(yaml_path, env={})
    assert cfg.token_map() == {"direct-value": "lit"}


def test_load_malformed_yaml_raises(tmp_path: pathlib.Path) -> None:
    yaml_path = tmp_path / "sub_agents.yaml"
    yaml_path.write_text("instances: not-a-mapping\n")
    with pytest.raises(ValueError):
        load_sub_agents(yaml_path)


# ---------------------------------------------------------------------------
# make_deps smoke

def test_make_deps_tolerates_missing_yaml(tmp_path: pathlib.Path) -> None:
    deps = make_deps(tmp_path, env={})
    assert deps.config.token_map() == {}
    assert deps.mind_dir == tmp_path


def test_make_deps_tolerates_malformed_yaml(tmp_path: pathlib.Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "sub_agents.yaml").write_text("instances: [1,2,3]\n")
    # Malformed yaml should NOT raise into app startup — the loader
    # logs and returns an empty config so the endpoint can still
    # answer 401 instead of the whole viewer failing to boot.
    deps = make_deps(tmp_path, env={})
    assert deps.config.token_map() == {}


# ---------------------------------------------------------------------------
# Endpoint — auth

def test_relay_rejects_missing_authorization(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        json={"instance_id": "exp", "kind": "message", "title": "t", "body": "b"},
    )
    assert r.status_code == 401
    # Surface file must NOT have been written on a rejected post.
    assert not (tmp_path / "inner" / "surface").exists() or not list(
        (tmp_path / "inner" / "surface").iterdir()
    )


def test_relay_rejects_bad_token(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer wrong-token"},
        json={"instance_id": "exp", "kind": "message", "title": "t", "body": "b"},
    )
    assert r.status_code == 401


def test_relay_rejects_wrong_scheme(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Basic sekrit"},
        json={"instance_id": "exp", "kind": "message", "title": "t", "body": "b"},
    )
    assert r.status_code == 401


def test_relay_rejects_instance_mismatch(tmp_path: pathlib.Path) -> None:
    """Token resolves to 'exp' but body claims 'other' — one instance's
    token must never let it impersonate another."""
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer sekrit"},
        json={
            "instance_id": "other",
            "kind": "message",
            "title": "t",
            "body": "b",
        },
    )
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# Endpoint — surface write

def test_relay_writes_surface_and_event(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "experimental-bazzite", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer sekrit"},
        json={
            "instance_id": "experimental-bazzite",
            "kind": "observation",
            "title": "hello from the sandbox",
            "body": "Found an interesting pattern in the thinking log.",
        },
    )
    assert r.status_code == 202
    payload = r.json()
    assert payload["ok"] is True
    surface_name = payload["surface"]

    surface_dir = tmp_path / "inner" / "surface"
    files = sorted(surface_dir.iterdir())
    assert len(files) == 1
    assert files[0].name == surface_name
    body = files[0].read_text()
    # Frontmatter carries the auth fields so Speaking can route +
    # attribute without re-decoding the JSON from the request.
    assert "action: sub-agent-relay" in body
    assert "from: experimental-bazzite" in body
    assert "kind: observation" in body
    assert "hello from the sandbox" in body
    assert "Found an interesting pattern" in body

    # Audit event appended.
    events_path = tmp_path / "memory" / "events.jsonl"
    assert events_path.exists()
    lines = [
        json.loads(line)
        for line in events_path.read_text().splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["type"] == "sub_agent_relay"
    assert lines[0]["subject"] == "experimental-bazzite"
    assert lines[0]["data"]["kind"] == "observation"


def test_relay_rejects_bad_kind(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer sekrit"},
        json={"instance_id": "exp", "kind": "command", "title": "t", "body": "b"},
    )
    assert r.status_code == 400


def test_relay_rejects_missing_title(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer sekrit"},
        json={"instance_id": "exp", "kind": "message", "title": "", "body": "b"},
    )
    assert r.status_code == 400


def test_relay_rejects_oversized_body(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={"Authorization": "Bearer sekrit"},
        json={
            "instance_id": "exp",
            "kind": "message",
            "title": "t",
            "body": "x" * 100_000,
        },
    )
    assert r.status_code == 400


def test_relay_rejects_non_json_body(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    r = client.post(
        "/api/sub-agent/relay",
        headers={
            "Authorization": "Bearer sekrit",
            "Content-Type": "application/json",
        },
        content=b"not-json",
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Endpoint — rate limit

def test_relay_rate_limit(tmp_path: pathlib.Path) -> None:
    deps = _deps_with_instance(tmp_path, "exp", "sekrit")
    client = TestClient(_make_app(deps))
    headers = {"Authorization": "Bearer sekrit"}
    payload = {
        "instance_id": "exp",
        "kind": "message",
        "title": "spam",
        "body": "burst",
    }
    accepted = 0
    throttled = 0
    for _ in range(RATE_LIMIT_MAX + 5):
        r = client.post("/api/sub-agent/relay", headers=headers, json=payload)
        if r.status_code == 202:
            accepted += 1
        elif r.status_code == 429:
            throttled += 1
    assert accepted == RATE_LIMIT_MAX
    assert throttled == 5


# ---------------------------------------------------------------------------
# Client CLI / send()

def test_send_noop_when_env_unset() -> None:
    assert parent_relay.send(
        kind="message",
        title="t",
        body="b",
        env={},
    ) is False


def test_send_noop_when_url_only() -> None:
    assert parent_relay.send(
        kind="message",
        title="t",
        body="b",
        env={"ALICE_PARENT_RELAY_URL": "http://x"},
    ) is False


def test_send_refuses_bad_kind() -> None:
    assert parent_relay.send(
        kind="wat",
        title="t",
        body="b",
        env={
            "ALICE_PARENT_RELAY_URL": "http://x",
            "ALICE_PARENT_RELAY_TOKEN": "y",
        },
    ) is False


def test_send_posts_and_returns_true_on_202() -> None:
    """Patch urlopen; verify we POST with the right header + body."""
    import urllib.request

    sent = {}

    class _FakeResp:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _n=0):
            return b""

    def _fake_urlopen(req, timeout):  # noqa: ARG001
        sent["url"] = req.full_url
        sent["headers"] = dict(req.headers)
        sent["data"] = req.data
        sent["method"] = req.get_method()
        return _FakeResp()

    with mock.patch.object(urllib.request, "urlopen", _fake_urlopen):
        ok = parent_relay.send(
            kind="message",
            title="hi",
            body="hello parent",
            env={
                "ALICE_PARENT_RELAY_URL": "http://parent/api/sub-agent/relay",
                "ALICE_PARENT_RELAY_TOKEN": "sekrit",
                "ALICE_INSTANCE_ID": "experimental-bazzite",
            },
        )
    assert ok is True
    assert sent["method"] == "POST"
    assert sent["url"] == "http://parent/api/sub-agent/relay"
    assert sent["headers"].get("Authorization") == "Bearer sekrit"
    body = json.loads(sent["data"].decode("utf-8"))
    assert body == {
        "instance_id": "experimental-bazzite",
        "kind": "message",
        "title": "hi",
        "body": "hello parent",
    }


def test_send_returns_false_on_http_error() -> None:
    import urllib.error
    import urllib.request

    def _fake_urlopen(req, timeout):  # noqa: ARG001
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, None  # type: ignore[arg-type]
        )

    with mock.patch.object(urllib.request, "urlopen", _fake_urlopen):
        ok = parent_relay.send(
            kind="message",
            title="hi",
            body="x",
            env={
                "ALICE_PARENT_RELAY_URL": "http://parent/x",
                "ALICE_PARENT_RELAY_TOKEN": "s",
                "ALICE_INSTANCE_ID": "i",
            },
        )
    assert ok is False
