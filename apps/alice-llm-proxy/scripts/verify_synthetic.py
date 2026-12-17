#!/usr/bin/env python3
"""Smoke-test a running alice-llm-proxy with SYNTHETIC prompts only.

Prints metadata (status, ids, timings, token counts, slot) — never
response text. Usage:
  verify_synthetic.py [--base http://127.0.0.1:4100] [--model qwen-local]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

SYN = "You are a synthetic test fixture for alice-llm-proxy. "


def chat_body(model: str, stream: bool, max_tokens: int = 8) -> dict:
    return {
        "model": model,
        "stream": stream,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {"role": "system", "content": SYN * 20},
            {"role": "user", "content": "Synthetic probe. Reply with: ok"},
        ],
    }


def meta(base: str, rid: str) -> dict:
    for _ in range(50):
        m = httpx.get(f"{base}/api/v1/requests/{rid}/meta").json()
        if m.get("phase") == "done":
            break
        time.sleep(0.1)
    keep = (
        "status",
        "http_status",
        "alias",
        "backend",
        "backend_port",
        "slot",
        "affinity",
        "prompt_tokens",
        "cached_tokens",
        "completion_tokens",
        "ttft_s",
        "duration_s",
        "client_name",
        "error",
    )
    return {k: m.get(k) for k in keep}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:4100")
    ap.add_argument("--model", default="qwen-local")
    ap.add_argument(
        "--key", default=os.environ.get("ALICE_LLM_PROXY_MASTER_KEY", "sk-alice-local")
    )
    a = ap.parse_args()
    h = {"Authorization": f"Bearer {a.key}"}
    ok = True

    r = httpx.get(f"{a.base}/v1/models", headers=h)
    print("models", r.status_code, [m["id"] for m in r.json().get("data", [])])
    print("models-noauth", httpx.get(f"{a.base}/v1/models").status_code)

    r = httpx.post(
        f"{a.base}/v1/chat/completions",
        json=chat_body(a.model, False),
        headers=h,
        timeout=120,
    )
    rid = r.headers.get("x-request-id")
    m = meta(a.base, rid)
    print("nonstream", r.status_code, rid, m)
    ok &= r.status_code == 200 and m["status"] == "ok"

    t0 = time.time()
    chunks, first = 0, None
    with httpx.stream(
        "POST",
        f"{a.base}/v1/chat/completions",
        json=chat_body(a.model, True),
        headers=h,
        timeout=120,
    ) as r:
        rid = r.headers.get("x-request-id")
        for line in r.iter_lines():
            if line.startswith("data:") and "[DONE]" not in line:
                chunks += 1
                first = first or time.time() - t0
    m = meta(a.base, rid)
    print(
        "stream",
        r.status_code,
        rid,
        "sse_events",
        chunks,
        "client_ttfb_s",
        round(first or -1, 3),
        m,
    )
    ok &= r.status_code == 200 and m["status"] == "ok"

    # Disconnect mid-generation → upstream slot must stop.
    body = chat_body(a.model, True, max_tokens=2000)
    body["messages"][-1]["content"] = "Synthetic probe. Count upward from 1 forever."
    with httpx.stream(
        "POST", f"{a.base}/v1/chat/completions", json=body, headers=h, timeout=120
    ) as r:
        rid = r.headers.get("x-request-id")
        n = 0
        for line in r.iter_lines():
            if line.startswith("data:"):
                n += 1
            if n >= 10:
                break
    time.sleep(1.5)
    m = meta(a.base, rid)
    slots = httpx.get(f"{a.base}/api/v1/slots").json()["backends"]
    port_slots = {
        b: [
            (t["slot"], (t["llama"] or {}).get("is_processing"), t["request_ids"])
            for t in v["slots"]
        ]
        for b, v in slots.items()
    }
    print("disconnect", rid, m, "slots_after", json.dumps(port_slots))
    ok &= m["status"] == "cancelled"
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
