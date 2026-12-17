"""Tests for llama_cache — synthetic journal lines (metadata format only)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-hostinfo"))
import llama_cache as lc  # noqa: E402
import llama_progress as lp  # noqa: E402

HOST = "aimax1 llama-server-q4base.sh[1401169]: 280.14.504.632"


def L(ts: float, lvl: str, who: str, body: str) -> str:
    return f"{ts:.6f} {HOST} {lvl} {who} {body}"


def _task(tr: lp.LlamaProgress, ts: float, slot: int, task: int, select: str, total: int,
          reprocessed: int, gen: int, port: int = 8034) -> None:
    tr.feed(port, L(ts, "I", "slot", f"      select: id  {slot} | task -1 | {select}"))
    tr.feed(port, L(ts, "I", "slot", f"launch_slot_: id  {slot} | task {task} | processing task, is_child = 0"))
    tr.feed(port, L(ts + 5, "I", "slot", f"print_timing: id  {slot} | task {task} | prompt eval time =   5000.00 ms / {reprocessed} tokens (    1.00 ms per token,   900.00 tokens per second)"))
    tr.feed(port, L(ts + 9, "I", "slot", f"print_timing: id  {slot} | task {task} |        eval time =   4000.00 ms /   {gen} tokens (   21.16 ms per token,    47.26 tokens per second)"))
    tr.feed(port, L(ts + 9, "I", "slot", f"     release: id  {slot} | task {task} | stop processing: n_tokens = {total + gen - 1}, truncated = 0"))


LRU0 = "selected slot by LRU, n_tokens = 0, t_last = 1"


def test_cache_lines_parsed_numbers_only() -> None:
    tr = lp.LlamaProgress()
    lines = [
        L(100.0, "W", "srv", "        alloc:  - making room for prompt cache entry, removing oldest entry (size = 512.500 MiB)"),
        L(101.0, "W", "srv", "        alloc:  - prompt state size 13000.250 MiB exceeds cache size limit 12288.000 MiB, skipping"),
        L(102.0, "W", "srv", " try_clear_id: purging slot 0 with 428632 tokens"),
        L(103.0, "W", "slot", " prompt_load: id  1 | task -1 | failed to load prompt from cache"),
        L(104.0, "W", "srv", "       decode: failed to find free space in the KV cache, retrying with smaller batch size, off = 0, n_batch = 4096, ret = 1"),
        L(105.0, "E", "srv", "   send_error: task id = 9, error: Context size has been exceeded."),
    ]
    assert all(tr.feed(8034, x) for x in lines)
    # Content-shaped lines are rejected (anchored regexes).
    assert not tr.feed(8034, L(106.0, "E", "srv", "   send_error: task id = 9, error: something else entirely"))
    assert not tr.feed(8034, "random text with cache and MiB in it")
    v = tr.cache_snapshot(now=200.0)["ports"]["8034"]
    rc = v["ram_cache"]
    assert rc["evictions_1h"] == 1 and rc["evicted_mib_1h"] == 512.5
    assert rc["limit_mib"] == 12288.0 and rc["totals_exposed"] is False
    assert rc["restore_failures"][0]["slot"] == 1
    assert v["slots"]["0"]["tokens"] == 0 and v["slots"]["0"]["source"] == "purged"
    assert v["kv_pressure_1h"] == 1 and v["errors_1h"] == 1


def test_exact_split_and_big_miss_causes() -> None:
    tr = lp.LlamaProgress()
    tr.feed(8034, L(50.0, "W", "srv", "        alloc:  - making room for prompt cache entry, removing oldest entry (size = 900.000 MiB)"))
    # Full reprocess of a 143,277-token prompt from an empty slot.
    _task(tr, 100.0, 0, 7, LRU0, total=143_277, reprocessed=143_277, gen=120)
    # LCP follow-up: mostly cached.
    _task(tr, 200.0, 0, 8,
          "selected slot by LCP similarity, f_sim_best = 0.992 (> 0.100 thold), f_keep = 1.000",
          total=144_511, reprocessed=1_115, gen=697)
    # Restored from the RAM cache after the slot was cleared.
    _task(tr, 300.0, 1, 9, LRU0, total=146_151, reprocessed=1_644, gen=375)
    v = tr.cache_snapshot(now=400.0)["ports"]["8034"]
    rows = {r["task"]: r for r in v["tasks"]}
    a, b, c = rows[7], rows[8], rows[9]
    assert a["exact"] and a["total"] == 143_277 and a["cached"] == 0 and a["big_miss"]
    causes = [x["cause"] for x in a["causes"]]
    assert "no prefix match (LRU)" in causes and "RAM cache evicting" in causes
    assert b["cached"] == 144_511 - 1_115 and not b["big_miss"] and b["cache_source"] == "slot"
    assert c["cache_source"] == "ram" and not c["big_miss"]
    assert a["prompt_ms"] == 5000.0
    assert v["slots"]["1"]["tokens"] == 146_151 + 375 - 1


def test_restart_clears_slots_and_is_a_cause() -> None:
    tr = lp.LlamaProgress()
    _task(tr, 100.0, 0, 7, LRU0, total=30_000, reprocessed=30_000, gen=10)
    tr.feed(8034, L(150.0, "I", "srv", " server_run_i: model loaded"))
    assert tr.cache_snapshot(now=151.0)["ports"]["8034"]["slots"] == {}
    _task(tr, 160.0, 0, 1, LRU0, total=30_000, reprocessed=30_000, gen=10)
    row = next(r for r in tr.cache_snapshot(now=200.0)["ports"]["8034"]["tasks"] if r["task"] == 1)
    assert row["causes"][0]["cause"] == "server restart"


def test_replay_does_not_duplicate() -> None:
    tr = lp.LlamaProgress()
    ev = L(100.0, "W", "srv", "        alloc:  - making room for prompt cache entry, removing oldest entry (size = 1.000 MiB)")
    for _ in range(2):
        tr.feed(8034, ev)
        _task(tr, 100.0, 0, 7, LRU0, total=30_000, reprocessed=30_000, gen=10)
    v = tr.cache_snapshot(now=200.0)["ports"]["8034"]
    assert v["ram_cache"]["evictions_total_seen"] == 1
    assert len(v["tasks"]) == 1


def test_select_by_id_recognised() -> None:
    m = lp.RE_SELECT.match(L(1.0, "I", "slot", "      select: id  0 | task -1 | selected slot by id (0)"))
    assert m is not None
    assert lc.match("plain text") is None
