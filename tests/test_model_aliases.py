"""``<family>-latest`` alias resolution in model.yml (core.config.model_aliases)."""

from __future__ import annotations

import json
import logging

import pytest

from core.config import model_aliases as ma
from core.config.model import from_mapping

API = [
    {"id": "claude-opus-5-5", "created_at": "2026-10-01T00:00:00Z"},
    {"id": "claude-opus-6-0", "created_at": "2026-12-01T00:00:00Z"},
    {"id": "claude-sonnet-5-5", "created_at": "2026-10-01T00:00:00Z"},
    {"id": "claude-haiku-5-5", "created_at": "2026-09-01T00:00:00Z"},
    {"id": "claude-haiku-5-5-20260901", "created_at": "2026-09-01T00:00:00Z"},
]


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("HOME", str(tmp_path))  # no real OAuth token
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    ma._reset_for_tests()
    yield
    ma._reset_for_tests()


def test_static_fallback_when_offline(monkeypatch) -> None:
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")
    assert ma.resolve_alias("opus-latest") == ("claude-opus-5-5", "static")
    assert ma.resolve_alias("Fable-Latest")[0] == "claude-fable-5-2"
    for fam, mid in ma.STATIC_LATEST.items():
        assert ma.resolve_alias(f"{fam}-latest") == (mid, "static")


def test_api_newest_of_family_wins() -> None:
    calls = []
    ma._fetcher_override = lambda: calls.append(1) or API
    assert ma.resolve_alias("opus-latest") == ("claude-opus-6-0", "api")
    # tie on created_at → undated id
    assert ma.resolve_alias("haiku-latest")[0] == "claude-haiku-5-5"
    # family missing from API → static table
    assert ma.resolve_alias("fable-latest") == ("claude-fable-5-2", "static")
    assert len(calls) == 1  # cached in-process


def test_api_failure_falls_back_and_is_negatively_cached() -> None:
    calls = []

    def boom():
        calls.append(1)
        raise OSError("unreachable")

    ma._fetcher_override = boom
    assert ma.resolve_alias("sonnet-latest") == ("claude-sonnet-5-5", "static")
    assert ma.resolve_alias("opus-latest") == ("claude-opus-5-5", "static")
    assert len(calls) == 1


def test_disk_cache_is_used(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")
    p = ma._cache_path()
    p.parent.mkdir(parents=True)
    import time

    p.write_text(json.dumps({"ts": time.time(), "models": API}))
    assert ma.resolve_alias("opus-latest") == ("claude-opus-6-0", "api")


def test_expired_oauth_token_is_skipped(tmp_path) -> None:
    d = tmp_path / ".claude"
    d.mkdir()
    (d / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "t", "expiresAt": 1000}}))
    assert ma._auth_headers() is None
    (d / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "t", "expiresAt": 9e15}}))
    assert ma._auth_headers()["Authorization"] == "Bearer t"


def test_loader_resolves_aliases_and_keeps_pins(monkeypatch, caplog) -> None:
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")
    caplog.set_level(logging.INFO, logger="core.config.model_aliases")
    cfg = from_mapping({
        "speaking": {"backend": "subscription", "model": "claude-opus-5-5"},
        "thinking": {"harness": "pi", "backend": "pi", "model": "opus-latest"},
        "viewer": {"backend": "api", "model": "haiku-latest",
                   "stages": {"active": {"model": "sonnet-latest"}}},
    })
    assert cfg.speaking.model == "claude-opus-5-5"  # exact pin untouched
    assert cfg.thinking.model == "opus-latest"  # non-Claude backend untouched
    assert cfg.viewer.model == "claude-haiku-5-5"
    assert cfg.stages[("viewer", "active")].model == "claude-sonnet-5-5"
    assert "haiku-latest [viewer] -> claude-haiku-5-5 (source=static)" in caplog.text


def test_catalogue_lists_aliases_first_and_static_ids(monkeypatch) -> None:
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")
    cat = ma.claude_catalogue()
    assert [a["alias"] for a in cat["aliases"]] == list(ma.ALIASES)
    assert cat["models"][:4] == ["claude-opus-5-5", "claude-sonnet-5-5",
                                 "claude-haiku-5-5", "claude-fable-5-2"]
