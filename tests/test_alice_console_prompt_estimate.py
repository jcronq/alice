"""alice-console Inference tab — prompt-total estimate from alice-hostinfo.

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
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

SRV = {"name": "q4", "port": 8034, "service": "x"}
NOW = time.time()  # _server_snapshot reads the wall clock


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(main, "_systemctl_status", lambda svc: {"status": "active", "uptime_s": 1})
    monkeypatch.setattr(main, "_LLAMA_PROGRESS_CACHE", {})
    monkeypatch.setattr(main, "_INFERENCE_SLOTS_SNAPSHOT", {})
    monkeypatch.setattr(main, "_SLOT_TASKS_ACTIVE", {})
    yield


def _slots(proc=12_288, queued=16_384, task=77, decoded=0):
    main._INFERENCE_SLOTS_SNAPSHOT[SRV["name"]] = {"ts": NOW, "unreachable": None, "slots": [{
        "id": 0, "n_ctx": 524288, "is_processing": True, "id_task": task,
        "n_prompt_tokens": queued, "n_prompt_tokens_processed": proc,
        "n_prompt_tokens_cache": 0, "next_token": {"n_decoded": decoded, "n_remain": -1},
    }]}


def _progress_row(**kw):
    row = {"port": 8034, "slot": 0, "task": 77, "phase": "prompt", "n_tokens": 12_288,
           "progress": 0.06, "done_tokens": 12_288, "est_total": 200_000,
           "est_total_lo": 198_000, "est_total_hi": 202_000, "est_approx": True,
           "cache_tokens": 0, "pp_tps_recent": 800.0, "eta_s": 235.0, "n_samples": 3, "age_s": 1.0}
    row.update(kw)
    main._LLAMA_PROGRESS_CACHE["127.0.0.1"] = {
        "rows": {(row["port"], row["slot"], row["task"]): row}, "fetched_at": time.time() - 2, "error": None,
    }


def test_estimate_replaces_queued_total() -> None:
    _slots()
    _progress_row()
    s = main._server_snapshot(SRV, {"total_slots": 1})["slots"][0]
    assert s["state"] == "prompt_processing"
    assert s["n_prompt_tokens_total"] == 200_000
    assert s["prompt_total_known"] is True
    pe = s["prompt_estimate"]
    assert pe["total"] == 200_000 and pe["approx"] is True
    assert pe["done_tokens"] == 12_288
    assert pe["progress_pct"] == pytest.approx(6.1, abs=0.1)
    assert pe["eta_s"] == pytest.approx(233.0, abs=1.0)  # minus fetch age


def test_falls_back_when_endpoint_unavailable() -> None:
    _slots()
    s = main._server_snapshot(SRV, {"total_slots": 1})["slots"][0]
    assert s["prompt_estimate"] is None
    assert s["prompt_total_known"] is False
    assert s["n_prompt_tokens_total"] == 16_384  # /slots lower bound, as before


def test_mismatched_task_or_stale_ignored() -> None:
    _slots(task=78)
    _progress_row()
    assert main._server_snapshot(SRV, {"total_slots": 1})["slots"][0]["prompt_estimate"] is None
    _slots()
    _progress_row()
    main._LLAMA_PROGRESS_CACHE["127.0.0.1"]["fetched_at"] = NOW - 999
    assert main._prompt_estimate_for(SRV, 0, 77, 12_288, time.time()) is None


def test_generating_total_excludes_decoded() -> None:
    _slots(proc=200_000, queued=200_050, decoded=50)
    s = main._server_snapshot(SRV, {"total_slots": 1})["slots"][0]
    assert s["state"] == "generating"
    assert s["n_prompt_tokens_total"] == 200_000
    assert s["prompt_progress_pct"] == 100.0


def test_attribution_uses_estimate_while_loading() -> None:
    task = {"port": 8034, "n_prompt": 16_384, "prompt_exact": False, "n_prompt_est": 200_000}
    rows = [
        {"port": 8034, "end_ts": NOW - 60, "prompt_tokens": 199_000, "request_id": "r-a",
         "requester_ip_address": "10.20.30.199"},
        {"port": 8034, "end_ts": NOW - 30, "prompt_tokens": 5_000, "request_id": "r-b",
         "requester_ip_address": "172.18.0.5"},
    ]
    a = main._attribute_active_slot(task, rows, NOW)
    assert a["kind"] == "heuristic" and a["request_id"] == "r-a"
    assert a["basis"].startswith("estimated prompt size")
    del task["n_prompt_est"]
    assert main._attribute_active_slot(task, rows, NOW)["kind"] == "unknown"
