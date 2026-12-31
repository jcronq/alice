"""alice-console Inference tab ↔ alice-llm-proxy: exact slot/request
links. Synthetic metadata only (ids, ports, slots, token counts)."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:  # pragma: no cover
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

T0 = 1_800_000_000.0


def _px(rid, slot, start, end=None, phase="done", port=8034, ip="10.20.30.199"):
    return {
        "request_id": rid,
        "client_ip": ip,
        "client_name": "Bazzite / Hermes",
        "alias": "qwen4-35b-a3b-abliterated",
        "backend": "abliterated",
        "backend_port": port,
        "slot": slot,
        "start_ts": start,
        "end_ts": end,
        "first_token_ts": None,
        "prompt_tokens": 1000 if end else None,
        "completion_tokens": 10 if end else None,
        "status": "ok" if end else "in_flight",
        "phase": phase,
        "viewer_url": main._proxy_viewer_url(rid),
    }


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(main, "LLM_PROXY_PUBLIC_URL", "http://proxy.example:4100")
    monkeypatch.setitem(main._PROXY_CACHE, "rows", [])
    monkeypatch.setitem(main._PROXY_CACHE, "error", None)
    monkeypatch.setitem(main._SPENDLOG_CACHE, "rows", [])
    monkeypatch.setattr(main, "_SLOT_TASKS_FINISHED", main.deque(maxlen=10))
    yield


def test_in_flight_slot_gets_exact_request_link():
    main._PROXY_CACHE["rows"] = [
        _px("a" * 32, 0, T0, phase="prompt"),
        _px("b" * 32, 1, T0 - 50, T0 - 40),
    ]
    got = main._proxy_request_on_slot(8034, 0, in_flight=True)
    assert got["request_id"] == "a" * 32
    assert got["viewer_url"].endswith("/requests/" + "a" * 32)
    assert got["client"] == "Bazzite / Hermes"
    assert main._proxy_request_on_slot(8034, 1, in_flight=True) is None
    assert main._proxy_request_on_slot(8033, 0, in_flight=True) is None


def test_finished_slot_matches_by_end_time():
    main._PROXY_CACHE["rows"] = [_px("c" * 32, 1, T0 - 50, T0 - 40)]
    hit = main._proxy_request_on_slot(8034, 1, in_flight=False, near_ts=T0 - 38)
    assert hit["request_id"] == "c" * 32
    far = main._proxy_request_on_slot(8034, 1, in_flight=False, near_ts=T0 + 100)
    assert far is None


def test_recent_rows_merge_proxy_with_exact_slot_and_link():
    main._PROXY_CACHE["rows"] = [
        _px("d" * 32, 0, T0, phase="generating"),
        _px("e" * 32, 1, T0 - 30, T0 - 20),
    ]
    main._SPENDLOG_CACHE["rows"] = [
        {
            "request_id": "litellm-1",
            "start_ts": T0 - 60,
            "end_ts": T0 - 55,
            "first_token_ts": None,
            "model_group": "qwen-local",
            "requester_ip_address": "172.18.0.5",
            "prompt_tokens": 50,
            "completion_tokens": 5,
            "status": "success",
            "port": 8033,
        }
    ]
    view = main._recent_requests_view(T0 + 1)
    rows = {r["request_id"]: r for r in view["rows"]}
    live = rows["d" * 32]
    assert live["source"] == "proxy" and live["phase"] == "generating"
    assert live["slot_match"] == {
        "server": "abliterated",
        "slot_id": 0,
        "task_id": None,
        "exact": True,
    }
    assert live["viewer_url"].endswith("/requests/" + "d" * 32)
    assert rows["litellm-1"]["source"] == "litellm"
    assert rows["litellm-1"]["viewer_url"] is None
    assert view["proxy"]["ok"] is True
    # newest first
    assert view["rows"][0]["request_id"] == "d" * 32
