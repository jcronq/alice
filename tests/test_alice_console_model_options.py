"""alice-console — /api/model-options (per-backend model dropdown)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_CONSOLE_DIR = _ROOT / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(main, "MODEL_ALIASES_PY",
                        _ROOT / "src/core/config/model_aliases.py")
    main._MODEL_OPTS_CACHE.clear()
    pi = tmp_path / "pi-models.json"
    pi.write_text(json.dumps({"providers": {"litellm": {"models": [{"id": "qwen-local"}]}}}))
    monkeypatch.setattr(main, "PI_MODELS_JSON", pi)

    async def fake_ids(base_url, key):
        if base_url == main.LITELLM_URL:
            return ["swift-qwen4", "qwen-local"], None
        return ["swift-qwen4", "proxy-only"], None

    monkeypatch.setattr(main, "_openai_model_ids", fake_ids)
    yield
    main._MODEL_OPTS_CACHE.clear()


def _opts(backend, current=""):
    return asyncio.run(main._model_options(backend, current))


@pytest.mark.parametrize("backend", ["subscription", "api", "bedrock"])
def test_claude_backends_list_aliases_then_ids(backend) -> None:
    r = _opts(backend, "claude-opus-5-5")
    assert r["kind"] == "claude" and r["current_in_list"]
    vals = [o["value"] for o in r["options"]]
    assert vals[:4] == ["opus-latest", "sonnet-latest", "haiku-latest", "fable-latest"]
    assert r["options"][0]["label"] == "Opus (latest) → claude-opus-5-5"
    assert "claude-sonnet-5-5" in vals and "claude-opus-4-7" in vals


def test_local_backend_lists_litellm_proxy_and_pi_models() -> None:
    r = _opts("pi", "litellm/qwen-local")
    assert r["kind"] == "local" and r["current_in_list"]
    vals = [o["value"] for o in r["options"]]
    # LiteLLM ids keep the "litellm/" provider; proxy ids use the pi provider
    # "llm-proxy/" (renamed at the 2026-12-17 cutover), so they no longer merge.
    assert vals == ["litellm/swift-qwen4", "litellm/qwen-local",
                    "llm-proxy/swift-qwen4", "llm-proxy/proxy-only"]
    assert r["options"][1]["label"].endswith("also pi-models.json")
    assert r["options"][2]["group"].startswith("alice-llm-proxy")


def test_proxy_provider_in_pi_models_dedupes_with_proxy_list(tmp_path, monkeypatch) -> None:
    pi = tmp_path / "pi-models-proxy.json"
    pi.write_text(json.dumps({"providers": {"llm-proxy": {"models": [{"id": "proxy-only"}]}}}))
    monkeypatch.setattr(main, "PI_MODELS_JSON", pi)
    main._MODEL_OPTS_CACHE.clear()
    r = _opts("pi", "llm-proxy/proxy-only")
    assert r["current_in_list"]
    o = next(o for o in r["options"] if o["value"] == "llm-proxy/proxy-only")
    assert o["group"].startswith("alice-llm-proxy") and o["label"].endswith("also pi-models.json")


def test_current_value_not_in_list_flagged() -> None:
    assert _opts("subscription", "claude-made-up-9")["current_in_list"] is False
    assert _opts("pi", "litellm/gone")["current_in_list"] is False


def test_unknown_backend_is_free_text() -> None:
    r = _opts("codex", "gpt-5.3-codex")
    assert r["kind"] == "free" and r["options"] == []


def test_missing_catalogue_degrades(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(main, "MODEL_ALIASES_PY", tmp_path / "nope.py")
    r = _opts("subscription", "claude-opus-5-5")
    assert r["options"] == [] and r["errors"]


def test_frontend_fetches_options_per_backend() -> None:
    js = (_CONSOLE_DIR / "frontend" / "app.js").read_text()
    assert "/api/model-options?" in js
    assert "(not in list)" in js and "Custom…" in js


def test_http_route_is_reachable() -> None:
    """Guard against the ``/api/config/{name}`` catch-all shadowing it."""
    from fastapi.testclient import TestClient

    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t"}
    try:
        r = TestClient(main.app).get(
            "/api/model-options", params={"backend": "pi", "current": "litellm/qwen-local"})
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "local" and r.json()["current_in_list"]
