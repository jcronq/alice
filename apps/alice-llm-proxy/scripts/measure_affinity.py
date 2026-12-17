#!/usr/bin/env python3
"""Measure slot affinity with SYNTHETIC conversations.

Scenario, run twice (affinity off = llama picks the slot, like LiteLLM
today; affinity on = proxy pins):
  a long conversation (~N-token system prompt, growing each turn), and
  after every main turn two auxiliary calls with unrelated prompts
  (think: title generation + memory classifier).

Reports, per main turn after the first, cached/prompt tokens (llama's
cache_n via the proxy's metadata) and time-to-first-token. Prints
metadata only.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

COLORS = ["red", "blue", "green", "amber", "violet", "teal", "grey", "gold"]
THINGS = ["lamp", "valve", "crate", "pylon", "relay", "gear", "lens", "spool"]


def filler(tag: str, lines: int) -> str:
    return "\n".join(
        f"Synthetic fact {tag}-{i}: the {COLORS[i % 8]} {THINGS[(i * 3) % 8]} "
        f"number {i} sits beside value {(i * 7) % 101}."
        for i in range(lines)
    )


def call(base, h, model, messages, affinity_on):
    hdr = dict(h)
    if not affinity_on:
        hdr["X-Alice-Affinity"] = "off"
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": 8,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    r = httpx.post(f"{base}/v1/chat/completions", json=body, headers=hdr, timeout=900)
    r.raise_for_status()
    rid = r.headers["x-request-id"]
    m = httpx.get(f"{base}/api/v1/requests/{rid}/meta").json()
    return m


def scenario(
    base, h, model, affinity_on, turns, main_lines, aux_lines, n_aux, concurrent
):
    salt = uuid.uuid4().hex[:6]
    msgs = [
        {
            "role": "system",
            "content": f"[{salt}] Synthetic agent.\n" + filler(salt, main_lines),
        },
        {"role": "user", "content": "Synthetic turn 0: reply ok."},
    ]
    rows = []

    def aux_msgs(t, k):
        return [
            {
                "role": "system",
                "content": f"[{salt}-aux{t}-{k}] Synthetic helper.\n"
                + filler(f"{salt}a{t}-{k}", aux_lines),
            },
            {"role": "user", "content": "Synthetic aux: reply ok."},
        ]

    for t in range(turns):
        if concurrent:
            # aux calls land while the main turn is in flight (Hermes-style
            # title/summary/classifier side calls)
            out = {}
            th = threading.Thread(
                target=lambda: out.setdefault(
                    "m", call(base, h, model, list(msgs), affinity_on)
                )
            )
            th.start()
            time.sleep(0.3)
            with ThreadPoolExecutor(n_aux) as ex:
                list(
                    ex.map(
                        lambda k: call(base, h, model, aux_msgs(t, k), affinity_on),
                        range(n_aux),
                    )
                )
            th.join()
            rows.append(out["m"])
        else:
            rows.append(call(base, h, model, msgs, affinity_on))
            for k in range(n_aux):
                call(base, h, model, aux_msgs(t, k), affinity_on)
        msgs += [
            {"role": "assistant", "content": f"Synthetic ack {t}."},
            {"role": "user", "content": f"Synthetic turn {t + 1}: reply ok."},
        ]
    return rows


def summarize(label, rows):
    later = rows[1:]
    ratios = [
        (r["cached_tokens"] or 0) / max(1, r["prompt_tokens"] or 1) for r in later
    ]
    ttft = [r["ttft_s"] for r in later if r.get("ttft_s") is not None]
    print(f"\n== {label}")
    for i, r in enumerate(rows):
        print(
            f"  turn {i}: slot={r['slot']} affinity={r['affinity']} "
            f"prompt={r['prompt_tokens']} cached={r['cached_tokens']} ttft_s={r['ttft_s']}"
        )
    print(
        f"  turns 1..: mean cache hit {statistics.mean(ratios):.1%}, "
        f"median TTFT {statistics.median(ttft):.2f}s"
    )
    return statistics.mean(ratios), statistics.median(ttft)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:4100")
    ap.add_argument("--model", default="swift-qwen4-35b-a3b-q5")
    ap.add_argument("--key", default="sk-alice-local")
    ap.add_argument("--turns", type=int, default=4)
    ap.add_argument("--main-lines", type=int, default=500)
    ap.add_argument("--aux-lines", type=int, default=60)
    ap.add_argument("--aux", type=int, default=2, help="aux calls per main turn")
    ap.add_argument(
        "--concurrent", action="store_true", help="aux calls overlap the main turn"
    )
    a = ap.parse_args()
    h = {"Authorization": f"Bearer {a.key}"}
    t0 = time.time()
    off = scenario(
        a.base,
        h,
        a.model,
        False,
        a.turns,
        a.main_lines,
        a.aux_lines,
        a.aux,
        a.concurrent,
    )
    on = scenario(
        a.base,
        h,
        a.model,
        True,
        a.turns,
        a.main_lines,
        a.aux_lines,
        a.aux,
        a.concurrent,
    )
    r_off = summarize("affinity OFF (server picks slot)", off)
    r_on = summarize("affinity ON (proxy pins slot)", on)
    print(
        f"\nRESULT cache_hit off={r_off[0]:.1%} on={r_on[0]:.1%} | "
        f"median_ttft off={r_off[1]:.2f}s on={r_on[1]:.2f}s | wall {time.time() - t0:.0f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
