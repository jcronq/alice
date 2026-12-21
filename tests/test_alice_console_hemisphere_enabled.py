"""alice-console — per-hemisphere ``enabled`` toggle persistence.

Regression for 2026-12-16: the Config-tab checkbox only mutated
in-memory card state and never POSTed, so a reload reset it. The
frontend now saves an enabled-only patch on change; these tests pin
the backend half of that contract (enabled-only patch round-trips,
leaves everything else alone, write errors come back structured) and
that the frontend handler actually calls the apply endpoint.
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import pytest
import yaml

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

MODEL_YML = """\
# top comment
speaking:
  harness: claude-code
  backend: subscription
  model: claude-opus-4-7

thinking:
  enabled: false  # Jason: background services off
  harness: pi
  backend: pi
  model: litellm/qwen  # keep me

viewer:
  backend: pi
  model: litellm/qwen
"""


@pytest.fixture
def model_yml(tmp_path, monkeypatch):
    p = tmp_path / "model.yml"
    p.write_text(MODEL_YML)
    monkeypatch.setattr(main, "MODEL_YML", p)
    monkeypatch.setattr(main, "SKIP_BOUNCE", True)
    # Hermetic pi registry (thinking is pi-backed; apply checks its model).
    pi = tmp_path / "pi-models.json"
    pi.write_text('{"providers": {"litellm": {"models": [{"id": "qwen"}]}}}')
    monkeypatch.setattr(main, "PI_MODELS_JSON", pi)
    return p


def _enabled(hemi: str) -> bool:
    return main._structured_model_yml()["hemispheres"][hemi]["enabled"]


def test_get_reflects_disk(model_yml) -> None:
    assert _enabled("thinking") is False
    assert _enabled("speaking") is True  # absent → default true
    assert _enabled("viewer") is True


def test_enabled_only_patch_round_trips(model_yml) -> None:
    r = main._apply_hemisphere("speaking", {"enabled": False})
    assert r["ok"], r
    assert _enabled("speaking") is False
    r = main._apply_hemisphere("speaking", {"enabled": True})
    assert r["ok"], r
    assert _enabled("speaking") is True


def test_enabled_only_patch_leaves_rest_untouched(model_yml) -> None:
    before = yaml.safe_load(model_yml.read_text())
    # viewer has no harness — the card's Apply button is disabled for
    # it, so the toggle's own save path is the only way to persist.
    assert main._apply_hemisphere("viewer", {"enabled": False})["ok"]
    after_text = model_yml.read_text()
    after = yaml.safe_load(after_text)
    assert after["viewer"] == {**before["viewer"], "enabled": False}
    assert after["thinking"] == before["thinking"]
    assert after["speaking"] == before["speaking"]
    # Hand-written comments (incl. Jason's on thinking.enabled) survive.
    assert "# Jason: background services off" in after_text
    assert "# keep me" in after_text
    assert "# top comment" in after_text


def test_write_error_is_structured(model_yml, monkeypatch) -> None:
    def boom(self, *a, **kw):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "write_text", boom)
    r = main._apply_hemisphere("thinking", {"enabled": True})
    assert r["ok"] is False
    assert r["stage"] == "write"
    assert "Permission denied" in r["error"]


def test_frontend_toggle_saves_on_change() -> None:
    js = (_CONSOLE_DIR / "frontend" / "app.js").read_text()
    m = re.search(
        r"enabledCheckbox\.addEventListener\(\"change\",(.*?)\n    \}\);",
        js,
        re.S,
    )
    assert m, "enabled checkbox change handler not found"
    handler = m.group(1)
    assert "/api/config/model-yml/apply-hemisphere" in handler
    assert "enabled: want" in handler
    # Failure path must revert + render the error.
    assert "enabledCheckbox.checked = prev" in handler
    assert "Not saved" in handler


# ── pi-backed hemispheres: model must be registered in pi-models.json ──
# 2026-12-21 16:02:46: thinking was set to llm-proxy/swift-qwen4-35b-a3b-q5,
# which pi-models.json didn't register → every wake crashed (~1.4 relaunch/s).


@pytest.fixture
def pi_models(tmp_path, monkeypatch):
    import json as _json
    p = tmp_path / "pi-models.json"
    p.write_text(_json.dumps({"providers": {
        "litellm": {"models": [{"id": "qwen"}]},
        "llm-proxy": {"models": [{"id": "qwen-ok"}]},
    }}))
    monkeypatch.setattr(main, "PI_MODELS_JSON", p)
    return p


def test_apply_rejects_unregistered_pi_model(model_yml, pi_models) -> None:
    before = model_yml.read_text()
    r = main._apply_hemisphere("thinking", {
        "harness": "pi", "backend": "pi", "model": "llm-proxy/swift-qwen4-35b-a3b-q5"})
    assert r["ok"] is False and r["stage"] == "validate"
    assert "isn't registered in pi-models.json" in r["error"]
    assert model_yml.read_text() == before
    assert not list(model_yml.parent.glob("model.yml.bak-pre-apply-*"))


def test_apply_accepts_registered_pi_model(model_yml, pi_models) -> None:
    r = main._apply_hemisphere("thinking", {"model": "llm-proxy/qwen-ok"})
    assert r["ok"], r
    assert yaml.safe_load(model_yml.read_text())["thinking"]["model"] == "llm-proxy/qwen-ok"


def test_apply_pi_builtin_provider_not_gated(model_yml, pi_models) -> None:
    r = main._apply_hemisphere("thinking", {"model": "openai-codex/gpt-5.3-codex"})
    assert r["ok"], r


def test_apply_non_pi_hemisphere_not_gated(model_yml, pi_models) -> None:
    r = main._apply_hemisphere("speaking", {"model": "llm-proxy/whatever"})
    assert r["ok"], r


def test_disable_only_save_never_blocked(model_yml, pi_models) -> None:
    model_yml.write_text(MODEL_YML.replace("litellm/qwen  # keep me", "llm-proxy/gone"))
    assert main._apply_hemisphere("thinking", {"enabled": False})["ok"]
    r = main._apply_hemisphere("thinking", {"enabled": True})
    assert r["ok"] is False and r["stage"] == "validate"


def test_http_apply_rejects_unregistered(model_yml, pi_models) -> None:
    from fastapi.testclient import TestClient

    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t"}
    try:
        r = TestClient(main.app).post("/api/config/model-yml/apply-hemisphere", json={
            "hemisphere": "thinking", "data": {"model": "llm-proxy/nope"}})
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "llm-proxy/nope" in r.json()["error"]
