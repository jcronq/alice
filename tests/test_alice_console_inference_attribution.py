"""alice-console Inference tab — slot-task tracking + LiteLLM attribution.

Pure-function tests over synthetic metadata (ids + token counts only —
no message content exists anywhere in these fixtures).
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

SRV = {"name": "q4", "port": 8034, "service": "x"}
T0 = 1_800_000_000.0


def _row(rid, start, end, pt, ct=50, ip="10.20.30.199", port=8034, ua="OpenAI/Python 2.54.0"):
    return {
        "user_agent": ua,
        "request_id": rid,
        "start_ts": start,
        "end_ts": end,
        "first_token_ts": None,
        "port": port,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "requester_ip_address": ip,
        "model_group": "m",
        "status": "success",
    }


@pytest.fixture(autouse=True)
def _reset():
    main._SLOT_TASKS_ACTIVE.clear()
    main._SLOT_TASKS_FINISHED.clear()
    main._SPENDLOG_CACHE.update(ts=0.0, rows=[], error=None, fetched_at=T0)
    yield


def test_client_name_map():
    assert main._client_name("10.20.30.199") == "Bazzite"
    assert main._client_name("10.20.30.199", "OpenAI/Python 2.54.0") == "Bazzite / Hermes"
    assert main._client_name("10.20.30.199", "AsyncOpenAI/Python 2.54.0") == "Bazzite / Hermes"
    assert main._client_name("10.20.30.199", "OpenAI/JS 6.26.0") == "Bazzite Alice"
    assert main._client_name("10.20.30.199", "curl/8.18.0") == "Bazzite"
    assert main._client_name("172.18.0.5") == "alice container"
    assert main._client_name("127.0.0.1") == "aimax-local"
    assert main._client_name("10.9.9.9") == "10.9.9.9"
    assert main._client_name(None) == "unknown"


def test_port_and_time_parsing():
    assert main._port_of("http://10.20.30.177:8034/v1") == 8034
    assert main._port_of("http://10.20.30.177:8034/v1/") == 8034
    assert main._parse_utc("2026-12-16T19:03:40.231") == pytest.approx(
        main._parse_utc("2026-12-16T19:03:40.231+00:00")
    )


def test_track_tasks_finishes_on_idle_and_on_task_change():
    def busy(tid, n):
        return {
            "id": 0,
            "id_task": tid,
            "is_processing": True,
            "n_prompt_tokens": n,
            "next_token": {"n_decoded": 3},
        }

    main._track_slot_tasks(SRV, [busy(1, 100)], T0)
    main._track_slot_tasks(SRV, [busy(2, 200)], T0 + 2)
    assert [t["task_id"] for t in main._SLOT_TASKS_FINISHED] == [1]
    main._track_slot_tasks(
        SRV, [{"id": 0, "id_task": 2, "is_processing": False}], T0 + 4
    )
    assert [t["task_id"] for t in main._SLOT_TASKS_FINISHED] == [1, 2]
    assert not main._SLOT_TASKS_ACTIVE


def test_prompt_size_lower_bound_until_generation_then_exact():
    def st(n, dec):
        return {
            "id": 1,
            "id_task": 7,
            "is_processing": True,
            "n_prompt_tokens": n,
            "next_token": {"n_decoded": dec},
        }

    main._track_slot_tasks(SRV, [st(8192, 0)], T0)
    t = main._SLOT_TASKS_ACTIVE[("q4", 1)]
    assert (t["n_prompt"], t["prompt_exact"]) == (8192, False)
    main._track_slot_tasks(SRV, [st(225679 + 5, 5)], T0 + 2)
    assert (t["n_prompt"], t["prompt_exact"]) == (225679, True)


def test_finished_task_matches_row_with_identical_prompt_tokens():
    task = {
        "port": 8034,
        "n_prompt": 237076,
        "prompt_exact": True,
        "last_seen": T0 + 10,
    }
    rows = [_row("a", T0, T0 + 12, 237075), _row("b", T0, T0 + 11, 237076)]
    m = main._match_task_to_row(task, rows)
    assert m and m["row"]["request_id"] == "b"
    assert main._match_task_to_row({**task, "last_seen": T0 + 60}, rows) is None
    # Never saw generation → prompt size is only a lower bound → no match.
    assert main._match_task_to_row({**task, "prompt_exact": False}, rows) is None


def test_active_slot_attribution_is_heuristic_nearest_size():
    rows = [
        _row("big", T0 - 30, T0 - 20, 236000),
        _row("other", T0 - 30, T0 - 25, 5000, ip="172.18.0.4"),
    ]
    task = {"port": 8034, "n_prompt": 237000, "prompt_exact": True}
    a = main._attribute_active_slot(task, rows, T0)
    assert a["kind"] == "heuristic" and a["client"] == "Bazzite / Hermes"
    a = main._attribute_active_slot(
        {"port": 8034, "n_prompt": 90000, "prompt_exact": True}, rows, T0
    )
    assert a["kind"] == "unknown"


def test_recent_requests_pairs_small_companion_as_auxiliary():
    main._SPENDLOG_CACHE["rows"] = [
        _row("aux", T0, T0 + 3, 892),
        _row("main", T0 + 3.3, T0 + 9, 237076),
        _row("later", T0 + 60, T0 + 70, 238000),
    ]
    main._SLOT_TASKS_FINISHED.append(
        {
            "server": "q4",
            "port": 8034,
            "slot_id": 1,
            "task_id": 42,
            "n_prompt": 237076,
            "prompt_exact": True,
            "last_seen": T0 + 10,
        }
    )
    v = main._recent_requests_view(T0 + 100)
    by = {r["request_id"]: r for r in v["rows"]}
    assert by["aux"]["role"] == "auxiliary (small, paired)"
    assert by["main"]["role"] == "main"
    assert by["aux"]["group"] == by["main"]["group"] != by["later"]["group"]
    assert by["later"]["role"] is None
    assert by["main"]["slot_match"]["task_id"] == 42
    assert v["rows"][0]["request_id"] == "later"  # newest first


def test_spendlog_keep_has_no_content_columns():
    for c in ("messages", "response", "proxy_server_request", "metadata"):
        assert c not in main._SPENDLOG_KEEP


def test_without_an_address_there_are_no_links():
    """Both come from the host's console.env; nobody else's page points at the author's network."""
    if not os.environ.get("ALICE_CONSOLE_LITELLM_UI_URL"):
        assert main.LITELLM_UI_LOGS_URL == ""
    if not os.environ.get("ALICE_CONSOLE_LLM_PROXY_PUBLIC_URL"):
        assert main._proxy_viewer_url("r1") is None


def test_recent_requests_carries_litellm_logs_url(monkeypatch):
    monkeypatch.setattr(main, "LITELLM_UI_LOGS_URL", "http://litellm.example:4000/ui/?page=logs")
    main._SPENDLOG_CACHE["rows"] = [_row("r1", T0, T0 + 5, 1000)]
    v = main._recent_requests_view(T0 + 10)
    url = v["litellm_logs_url"]
    assert url == main.LITELLM_UI_LOGS_URL


def _finished(slot_id=1, task_id=42, n=237076, last=T0 + 10):
    return {"server": "q4", "port": 8034, "slot_id": slot_id, "task_id": task_id,
            "n_prompt": n, "prompt_exact": True, "first_seen": T0, "last_seen": last}


def test_inflight_slot_tile_links_logs_without_request_id():
    main._SPENDLOG_CACHE["rows"] = [_row("done", T0 - 30, T0 - 20, 237076)]
    main._SLOT_TASKS_ACTIVE[("q4", 0)] = {**_finished(slot_id=0), "last_seen": T0 - 20}
    v = main._slot_task_view("q4", 0, T0)
    assert v["litellm"]["logs_url"] == main.LITELLM_UI_LOGS_URL
    # In flight → never an exact id, even if an identical-size row exists.
    assert v["litellm"]["request_id"] is None
    assert main._slot_last_task_view("q4", 0, T0) is None


def test_finished_slot_tile_gets_request_id_once_logged():
    main._SLOT_TASKS_FINISHED.append(_finished())
    lt = main._slot_last_task_view("q4", 1, T0 + 12)
    assert lt["task_id"] == 42 and lt["litellm"]["request_id"] is None
    assert lt["litellm"]["logs_url"] == main.LITELLM_UI_LOGS_URL
    main._SPENDLOG_CACHE["rows"] = [_row("other", T0, T0 + 11, 237075), _row("b", T0, T0 + 11, 237076)]
    lt = main._slot_last_task_view("q4", 1, T0 + 20)
    assert lt["litellm"]["request_id"] == "b"
    assert lt["litellm"]["client"] == "Bazzite / Hermes"
    # Different slot / too old → no tile.
    assert main._slot_last_task_view("q4", 2, T0 + 20) is None
    assert main._slot_last_task_view("q4", 1, T0 + 10 + main.SPENDLOG_CLIENT_LOOKBACK_S + 1) is None


def test_row_client_prefers_proxy_label_then_ua():
    r = _row("p", T0, T0 + 1, 10, ua=None)
    r["_proxy"] = {"client_name": "Bazzite Alice"}
    assert main._row_client(r) == "Bazzite Alice"
    assert main._row_client(_row("l", T0, T0 + 1, 10, ua="OpenAI/JS 6.26.0")) == "Bazzite Alice"
    assert main._row_client(_row("h", T0, T0 + 1, 10)) == "Bazzite / Hermes"


def test_recent_requests_splits_two_callers_on_one_ip():
    """Hermes and Bazzite Alice share 10.20.30.199: each row keeps its own
    label and they don't merge into one main/auxiliary group."""
    main._SPENDLOG_CACHE["rows"] = [
        _row("hermes", T0, T0 + 3, 200000),
        _row("alice", T0 + 1, T0 + 4, 900, ua="OpenAI/JS 6.26.0"),
    ]
    v = main._recent_requests_view(T0 + 10)
    by = {r["request_id"]: r for r in v["rows"]}
    assert by["hermes"]["client"] == "Bazzite / Hermes"
    assert by["alice"]["client"] == "Bazzite Alice"
    assert by["hermes"]["group"] != by["alice"]["group"]
    assert by["alice"]["role"] is None


def test_only_client_on_port_counts_callers_not_ips():
    rows = [
        _row("hermes", T0 - 30, T0 - 20, 1000),
        _row("alice", T0 - 30, T0 - 25, 2000, ua="OpenAI/JS 6.26.0"),
    ]
    a = main._attribute_active_slot({"port": 8034, "n_prompt": 0, "prompt_exact": False}, rows, T0)
    assert a["kind"] == "unknown"
    a = main._attribute_active_slot({"port": 8034, "n_prompt": 0, "prompt_exact": False}, rows[1:], T0)
    assert a["client"] == "Bazzite Alice"
