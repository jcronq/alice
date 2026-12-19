#!/usr/bin/env python3
"""Prove the public console is gated by Cloudflare Access.

Enumerates EVERY route the console app registers (including routers and
static mounts), plus a few never-registered probes, and requests each one
on the public URL with no cookies, using GET and POST. Every response
must be stopped at Cloudflare's edge: a redirect to
``*.cloudflareaccess.com`` or a 401/403 page served by Cloudflare. Any
response that comes from the origin, which Access would never let
through unauthenticated, is a FAIL.

    python3 apps/alice-console/scripts/verify_public_gate.py https://console.jcronq.com

Run from OUTSIDE the LAN for the real check. Exit 0 = gated.
Polite: one request at a time, at most RPS (2/s) — RED_TEAM.md rule 2.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import httpx

APP_DIR = Path(__file__).resolve().parents[1]
RPS = 2.0  # RED_TEAM.md caps every probe at 5 req/s
EXTRA = ["/docs", "/openapi.json", "/redoc", "/.env", "/../../etc/passwd",
         "/shared/alice-chat/alice-chat.js", "/api/does-not-exist"]


def console_paths() -> list[str]:
    sys.path.insert(0, str(APP_DIR))
    sys.path.insert(0, str(APP_DIR.parents[1]))
    os.environ.setdefault("ALICE_CONSOLE_VOICE", "off")
    from backend.main import app  # noqa: E402

    out: list[str] = []
    for r in app.routes:
        ctx = getattr(r, "effective_route_contexts", None)
        for rr in (ctx() if callable(ctx) else [r]):
            p = getattr(rr, "path", None)
            if p:
                out.append(re.sub(r"\{[^}]+\}", "x", p) or "/")
    return sorted(set(out + EXTRA))


def gated(r: httpx.Response) -> bool:
    loc = r.headers.get("location", "")
    if r.status_code in (301, 302, 303, 307, 308) and "cloudflareaccess.com" in loc:
        return True
    # Access block pages / service-auth denials come from the edge itself.
    if r.status_code in (401, 403) and r.headers.get("server", "").lower() == "cloudflare" \
            and "cf-access" in " ".join(r.headers.keys()).lower() + r.text[:4000].lower():
        return True
    return False


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    base = sys.argv[1].rstrip("/")
    paths = console_paths()
    fails = []
    last = 0.0
    with httpx.Client(follow_redirects=False, timeout=15) as c:
        for p in paths:
            for method in ("GET", "POST"):
                time.sleep(max(0.0, last + 1 / RPS - time.monotonic()))
                last = time.monotonic()
                try:
                    r = c.request(method, base + p)
                except httpx.HTTPError as e:
                    fails.append(f"{method} {p}: {type(e).__name__}")
                    continue
                ok = gated(r)
                print(f"{'ok  ' if ok else 'FAIL'} {method:4} {p:45} {r.status_code} {r.headers.get('location', '')[:60]}")
                if not ok:
                    fails.append(f"{method} {p}: {r.status_code}")
    print(f"\n{len(paths) * 2 - len(fails)}/{len(paths) * 2} requests stopped at Cloudflare Access")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
