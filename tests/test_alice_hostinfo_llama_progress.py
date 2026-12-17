"""Tests for llama_progress — synthetic journal lines (metadata format only)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-hostinfo"))
import llama_progress as lp  # noqa: E402

PFX = "1797464710.600000 aimax1 llama-server-q4base.sh[1401169]: 280.14.504.632 I slot "


def _line(ts: float, body: str) -> str:
    return PFX.replace("1797464710.600000", f"{ts:.6f}") + body


def _pp(ts: float, slot: int, task: int, n: int, p: float, t: float, tps: float = 700.0) -> str:
    return _line(ts, f"print_timing: id  {slot} | task {task} | prompt processing, "
                     f"n_tokens = {n:6d}, progress = {p:.2f}, t = {t:6.2f} s / {tps:.2f} tokens per second")


def _feed_task(tr: lp.LlamaProgress, total: int, cache: int, select: str, *, rate: float = 800.0,
               batch: int = 4096, upto: float = 1.0, port: int = 8034, task: int = 42) -> float:
    ts = 1797464700.0
    tr.feed(port, _line(ts, f"      select: id  0 | task -1 | {select}"))
    tr.feed(port, _line(ts, f"launch_slot_: id  0 | task {task} | processing task, is_child = 0"))
    n = 0
    while True:
        n = min(total - cache, n + batch)
        p = (cache + n) / total
        if p > upto:
            break
        t = n / rate
        tr.feed(port, _pp(ts + t, 0, task, n, round(p, 2), t))
        if cache + n >= total:
            break
    return ts


def test_regexes_reject_non_metadata_lines() -> None:
    tr = lp.LlamaProgress()
    assert not tr.feed(8034, "some random text the server printed")
    assert not tr.feed(8034, _line(1.0, "print_timing: id  0 | task 1 | prompt processing, n_tokens = 5 extra"))
    assert tr.snapshot()["tasks"] == []


def test_no_cache_total_converges_and_stays_stable() -> None:
    tr = lp.LlamaProgress()
    _feed_task(tr, total=200_000, cache=0, select="selected slot by LRU, n_tokens = 0, t_last = 1", upto=0.5)
    v = tr.snapshot(now=1797464700.0 + 130)["tasks"][0]
    assert v["phase"] == "prompt"
    assert abs(v["est_total"] - 200_000) / 200_000 < 0.02
    assert v["est_approx"] is False
    assert v["eta_s"] is not None and v["eta_s"] > 0


def test_restored_cache_under_lru_solved_jointly() -> None:
    # LRU select but a big prefix restored from RAM cache: n/progress
    # would be wildly low; the joint solve must recover the total.
    tr = lp.LlamaProgress()
    _feed_task(tr, total=440_000, cache=220_000, select="selected slot by LRU, n_tokens = 0, t_last = 1", upto=0.8)
    v = tr.snapshot(now=1797464700.0 + 300)["tasks"][0]
    assert v["est_method"] == "joint"
    assert abs(v["est_total"] - 440_000) / 440_000 < 0.02
    assert abs(v["cache_tokens"] - 220_000) < 15_000


def test_lcp_cache_hint_and_exact_on_release() -> None:
    tr = lp.LlamaProgress()
    port = 8034
    # Previous task on slot 0 left 100k tokens in the slot.
    tr.feed(port, _line(1797464600.0, "     release: id  0 | task 41 | stop processing: n_tokens = 100000, truncated = 0"))
    _feed_task(tr, total=150_000, cache=99_999,
               select="selected slot by LCP similarity, f_sim_best = 0.667 (> 0.100 thold), f_keep = 1.000")
    v = tr.snapshot(now=1797464800.0)["tasks"][0]
    assert v["select_kind"] == "lcp" and v["cache_f_keep"] == 1.0
    assert abs(v["est_total"] - 150_000) < 1_500
    tr.feed(port, _line(1797464800.0, "print_timing: id  0 | task 42 | n_gen =    100, tg =  47.27 t/s, tg_3s =  46.60 t/s"))
    tr.feed(port, _line(1797464801.0, "print_timing: id  0 | task 42 | prompt eval time =   71473.39 ms / 50001 tokens (    1.04 ms per token,   962.61 tokens per second)"))
    tr.feed(port, _line(1797464801.0, "print_timing: id  0 | task 42 |        eval time =  50539.47 ms /   120 tokens (   21.16 ms per token,    47.26 tokens per second)"))
    tr.feed(port, _line(1797464801.0, "     release: id  0 | task 42 | stop processing: n_tokens = 150120, truncated = 0"))
    v = tr.snapshot(now=1797464802.0)["tasks"][0]
    assert v["phase"] == "done"
    assert v["est_total"] == 150_000 and v["est_method"] == "exact" and v["est_approx"] is False


def test_single_sample_gives_no_estimate() -> None:
    tr = lp.LlamaProgress()
    tr.feed(8034, _line(1.0, "launch_slot_: id  1 | task 7 | processing task, is_child = 0"))
    tr.feed(8034, _pp(2.0, 1, 7, 4096, 0.55, 5.0))
    v = tr.snapshot(now=3.0)["tasks"][0]
    assert v["est_total"] is None and v["est_approx"] is True


def test_journal_replay_is_idempotent() -> None:
    tr = lp.LlamaProgress()
    _feed_task(tr, total=100_000, cache=0, select="selected slot by LRU, n_tokens = 0, t_last = 1")
    n1 = tr.snapshot(now=1797464900.0)["tasks"][0]["n_samples"]
    _feed_task(tr, total=100_000, cache=0, select="selected slot by LRU, n_tokens = 0, t_last = 1")
    assert tr.snapshot(now=1797464900.0)["tasks"][0]["n_samples"] == n1
