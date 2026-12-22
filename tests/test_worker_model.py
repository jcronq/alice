"""speaking.worker_model selects the background-worker model."""
from types import SimpleNamespace

import pytest

from alice_speaking.daemon import SpeakingDaemon


def _d(speaking_cfg: dict, backend: str = "subscription", model: str = "claude-opus-5-6"):
    d = SpeakingDaemon.__new__(SpeakingDaemon)
    d.cfg = SimpleNamespace(speaking=speaking_cfg)
    d.turn_runner = SimpleNamespace(_model=model)
    d._model_config = SimpleNamespace(speaking=SimpleNamespace(backend=backend))
    return d


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("ALICE_MODEL_ALIAS_OFFLINE", "1")


def test_unset_inherits_speaking_model():
    assert _d({})._worker_model() == "claude-opus-5-6"


def test_alias_resolves_on_claude_backend():
    assert _d({"worker_model": "sonnet-latest"})._worker_model() == "claude-sonnet-5-6"


def test_exact_pin_passes_through():
    assert _d({"worker_model": "claude-sonnet-5-5"})._worker_model() == "claude-sonnet-5-5"


def test_non_claude_backend_ignores_worker_model():
    d = _d({"worker_model": "sonnet-latest"}, backend="pi", model="llm-proxy/x")
    assert d._worker_model() == "llm-proxy/x"
