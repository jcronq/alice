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
    r = _opts("litellm", "litellm/qwen-local")
    assert r["kind"] == "local" and r["current_in_list"]
    vals = [o["value"] for o in r["options"]]
    # LiteLLM ids keep the "litellm/" provider; proxy ids use the pi provider
    # "llm-proxy/" (renamed at the 2026-12-17 cutover), so they no longer merge.
    assert vals == ["litellm/swift-qwen4", "litellm/qwen-local",
                    "llm-proxy/swift-qwen4", "llm-proxy/proxy-only"]
    assert r["options"][1]["label"].endswith("also pi-models.json")
    assert r["options"][2]["group"].startswith("alice-llm-proxy")
    assert not any(o.get("unavailable") for o in r["options"])  # not pi-backed


def test_pi_backend_marks_unregistered_live_models_unavailable() -> None:
    """2026-12-21: thinking (pi) was offered llm-proxy/swift-qwen4-35b-a3b-q5
    from the proxy's live /v1/models although pi-models.json lacked it."""
    r = _opts("pi", "litellm/qwen-local")
    assert r["current_in_list"] and not r["current_unavailable"]
    ok = [o["value"] for o in r["options"] if not o.get("unavailable")]
    bad = [o for o in r["options"] if o.get("unavailable")]
    assert ok == ["litellm/qwen-local"]
    assert [o["value"] for o in bad] == ["litellm/swift-qwen4", "llm-proxy/swift-qwen4",
                                         "llm-proxy/proxy-only"]
    assert all(o["group"] == main.PI_UNREGISTERED_GROUP for o in bad)
    assert all("not registered" in o["label"] for o in bad)
    # registered options sort first
    assert r["options"][0]["value"] == "litellm/qwen-local"


def test_pi_harness_alone_makes_card_pi_backed() -> None:
    r = asyncio.run(main._model_options("litellm", "", harness="pi"))
    assert [o["value"] for o in r["options"] if not o.get("unavailable")] == ["litellm/qwen-local"]


def test_pi_current_unregistered_flagged_with_reason() -> None:
    r = _opts("pi", "llm-proxy/proxy-only")
    assert r["current_unavailable"] and not r["current_in_list"]
    assert "isn't registered in pi-models.json" in r["errors"][0]
    assert "provider 'llm-proxy' isn't defined" in r["errors"][0]


@pytest.mark.parametrize("model,bad", [
    ("litellm/qwen-local", False),
    ("litellm/qwen-missing", True),        # provider defined, model not
    ("llm-proxy/swift-qwen4-35b-a3b-q5", True),  # provider not defined
    ("openai-codex/gpt-5.3-codex", False),  # pi built-in provider
    ("gpt-5.3-codex", False),               # bare id → openai-codex
    ("", False),
])
def test_pi_model_problem(model, bad) -> None:
    assert bool(main._pi_model_problem(model)) is bad


def test_pi_model_problem_unreadable_registry(tmp_path, monkeypatch) -> None:
    bad = tmp_path / "broken.json"
    bad.write_text("{not json")
    monkeypatch.setattr(main, "PI_MODELS_JSON", bad)
    assert "can't verify" in main._pi_model_problem("llm-proxy/x")
    assert main._pi_model_problem("openai-codex/gpt-5") is None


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
    assert "harness: state.harness" in js  # pi-ness needs the harness too
    assert "o.unavailable" in js and "opt.disabled = true" in js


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
