"""alice-console Inference tab — KV & prompt-cache panel view builder.

Synthetic numbers only (no message content anywhere in these fixtures).
"""

from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
    ic = importlib.import_module("backend.inference_cache")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

NOW = time.time()
SRV = {"name": "q4", "port": 8034, "service": "x"}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(main, "LLAMA_SERVERS", [SRV])
    monkeypatch.setattr(main, "_LLAMA_PROGRESS_CACHE", {})
    monkeypatch.setattr(main, "_INFERENCE_SLOTS_SNAPSHOT", {})
    monkeypatch.setattr(main, "_SLOT_TASKS_ACTIVE", {})
    monkeypatch.setattr(main, "_SPENDLOG_CACHE", {"ts": 0.0, "rows": [], "error": None, "fetched_at": None})
    monkeypatch.setattr(ic, "_CACHE", {})
    yield


def _hostinfo(tasks, slots=None, ram=None):
    ic._CACHE["127.0.0.1"] = {"ports": {8034: ic._clean_port({
        "slots": slots or {}, "tasks": tasks, "ram_cache": ram or {}, "restarts": []})},
        "fetched_at": NOW, "error": None, "ts": NOW}


def test_occupancy_uses_slots_and_sums_pool():
    main._INFERENCE_SLOTS_SNAPSHOT["q4"] = {"ts": NOW, "unreachable": None, "slots": [
        {"id": 0, "n_ctx": 524288, "is_processing": True, "id_task": 5, "n_prompt_tokens": 165_572,
         "n_prompt_tokens_processed": 1_123, "n_prompt_tokens_cache": 163_579,
         "next_token": {"n_decoded": 870}},
        {"id": 1, "n_ctx": 524288, "is_processing": False, "id_task": 4, "n_prompt_tokens": 423,
         "n_prompt_tokens_processed": 0, "n_prompt_tokens_cache": 0, "next_token": {"n_decoded": 0}},
    ]}
    _hostinfo([])
    v = ic.build_view(main, NOW)["servers"][0]
    assert v["pool_tokens"] == 524288
    assert [s["held_tokens"] for s in v["slots"]] == [165_572, 423]
    assert v["slots"][0]["state"] == "generating" and v["slots"][0]["cached_prefix_tokens"] == 163_579
    assert v["used_tokens"] == 165_995 and v["free_tokens"] == 524288 - 165_995
    assert v["ram_cache"]["limit_mib"] == 12288 and v["ram_cache"]["limit_source"].startswith("configured")


def test_task_owner_match_and_compression_cause():
    main._SPENDLOG_CACHE["rows"] = [
        {"port": 8034, "end_ts": NOW - 600, "prompt_tokens": 300_000, "requester_ip_address": "10.20.30.199", "user_agent": "OpenAI/Python 2.54.0",
         "request_id": "r-old"},
        {"port": 8034, "end_ts": NOW - 5, "prompt_tokens": 60_000, "requester_ip_address": "10.20.30.199", "user_agent": "OpenAI/Python 2.54.0",
         "request_id": "r-new"},
    ]
    _hostinfo([{
        "port": 8034, "slot": 0, "task": 9, "phase": "done", "exact": True, "total": 60_000,
        "cached": 0, "reprocessed": 60_000, "started_ts": NOW - 100, "done_ts": NOW - 4,
        "big_miss": True, "select_kind": "lru",
        "causes": [{"cause": "no prefix match (LRU)", "basis": "x"}, {"cause": "bogus", "basis": "y"}],
        "message": "must be dropped",
    }])
    t = ic.build_view(main, NOW)["servers"][0]["tasks"][0]
    assert "message" not in t
    assert t["owner"]["client"] == "Bazzite / Hermes" and t["owner"]["kind"] == "matched"
    assert "row" not in t["owner"]
    assert [c["cause"] for c in t["causes"]] == ["new prefix", "no prefix match (LRU)"]


def test_clean_task_rejects_strings_outside_vocab():
    t = ic._clean_task({"slot": 0, "task": 1, "phase": "secret text", "total": "12", "error": "x"})
    assert t["phase"] is None and "total" not in t and t["error"] is None
