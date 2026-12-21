#!/usr/bin/env python3
"""Post-deploy live check of ONE deployed alice-console (read-mostly).

  python3 scripts/verify_live.py --host bazzite --out /tmp/shots [--ping]

* mints a short-lived session cookie ON the host (the session key never
  leaves it) via the same ssh route deploy.sh uses
* full-page screenshot of every tab; the Inference tab must show server
  cards with live slot rows and GPU pills
* ``--ping``: sends ONE short "ping" chat to the live Alice and checks it
  shows exactly once — before and after a reload — and that a reply lands.
  This is the only chat a live check may send (no e2e on live Alices).
"""
from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _nav import open_tab  # noqa: E402

HOSTS = {  # keep in step with scripts/deploy.sh
    "aimax1": (["ssh", "aimax1"], "http://10.20.30.177:8089"),
    "bazzite": (["ssh", "aimax1", "ssh", "cronqj@10.20.30.199"], "http://10.20.30.199:8189"),
}
TABS = ["chat", "tasks", "activity", "config", "services", "inference", "models", "credentials", "account"]

MINT = r'''
import base64, hashlib, hmac, json, os, re, secrets, time
env = os.path.expanduser("~/.config/alice-console/console.env")
auth = os.path.expanduser("~/.config/alice-console/auth.json")
if os.path.exists(env):
    for line in open(env):
        m = re.match(r"ALICE_CONSOLE_AUTH=(.*)", line.strip())
        if m: auth = m.group(1).strip("'\"")
a = json.load(open(auth))
k = base64.urlsafe_b64decode(a["session_key"] + "=" * (-len(a["session_key"]) % 4))
p = {"u": a["username"], "iat": int(time.time()), "exp": int(time.time()) + 900,
     "nonce": secrets.token_urlsafe(8)}
b = base64.urlsafe_b64encode(json.dumps(p, sort_keys=True, separators=(",", ":")).encode()).rstrip(b"=")
mac = base64.urlsafe_b64encode(hmac.new(k, b, hashlib.sha256).digest()).rstrip(b"=")
print(b.decode() + "." + mac.decode())
'''


def mint_cookie(rsh: list[str]) -> str:
    r = subprocess.run([*rsh, "python3", "-"], input=MINT, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise SystemExit(f"cookie mint failed: {r.stderr.strip()}")
    return r.stdout.strip()


async def run(host: str, out: Path, ping: bool) -> list[str]:
    from playwright.async_api import async_playwright

    rsh, base = HOSTS[host]
    cookie = mint_cookie(rsh)
    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(viewport={"width": 1400, "height": 900})
        await ctx.add_cookies([{"name": "alice_console_session", "value": cookie, "url": base}])
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto(base + "/")
        await page.wait_for_selector("#profileBtn", timeout=15000)
        chat = page.locator("alice-chat")

        async def counts() -> tuple[int, int]:
            await page.wait_for_timeout(2500)
            mine = await chat.locator(".chat-bubble.jason", has_text="ping").count()
            alice = await chat.locator(".chat-bubble:not(.jason)").count()
            return mine, alice

        if ping:
            await chat.locator("textarea").wait_for(timeout=15000)
            await page.wait_for_timeout(3000)
            mine0, alice0 = await counts()
            await chat.locator("textarea").fill("ping")
            await chat.locator('form.chat-composer button[type="submit"]').click()
            deadline = time.time() + 240
            while time.time() < deadline:
                mine1, alice1 = await counts()
                if alice1 > alice0:
                    break
            else:
                fails.append("no reply from Alice within 240s")
            await page.screenshot(path=str(out / f"{host}-chat-after-ping.png"), full_page=True)
            mine1, alice1 = await counts()
            if mine1 - mine0 != 1:
                fails.append(f"before reload: 'ping' bubbles +{mine1 - mine0} (want +1)")
            await page.reload()
            await page.wait_for_selector("#profileBtn", timeout=15000)
            await chat.locator(".chat-bubble").first.wait_for(timeout=15000)
            mine2, alice2 = await counts()
            if mine2 - mine0 != 1:
                fails.append(f"after reload: 'ping' bubbles +{mine2 - mine0} (want +1)")
            # History is a sliding window (status-site serves the last ~150
            # rows), so raw bubble totals can shrink on reload. Check the
            # newest reply itself is shown exactly once instead.
            last = (await chat.locator(".chat-bubble:not(.jason) .body").last.inner_text()).strip()
            n_last = await chat.locator(".chat-bubble:not(.jason) .body", has_text=last[:60]).count()
            if n_last != 1:
                fails.append(f"after reload: newest reply shown {n_last}× (want 1)")
            print(f"  chat: ping +{mine1 - mine0}/+{mine2 - mine0} (before/after reload), alice +{alice1 - alice0}")

        for tab in TABS:
            await open_tab(page, tab)
            if tab == "inference":
                try:
                    await page.wait_for_selector(".inf-card .inf-card-pills", timeout=15000)
                    await page.wait_for_timeout(3000)
                    cards = page.locator(".inf-card")
                    n = await cards.count()
                    for i in range(n):
                        txt = (await cards.nth(i).inner_text()).lower()
                        if "hostinfo unreachable" in txt:
                            fails.append(f"inference card {i}: hostinfo unreachable")
                        if "#0" not in txt:
                            fails.append(f"inference card {i}: no slot rows")
                    print(f"  inference: {n} server card(s)")
                except Exception as e:
                    fails.append(f"inference tab did not render ({type(e).__name__})")
            elif tab in ("tasks", "activity"):
                await page.wait_for_timeout(2000)
                d = await page.evaluate(f"fetch('/api/nav/{tab}').then(r => r.json())")
                n = await page.locator(f'[data-panel="{tab}"] li.task-card').count()
                print(f"  {tab}: available={d.get('available')} cards={n}")
                # aimax1 reads the status site's Overview; Bazzite has none.
                if host == "aimax1" and not d.get("available"):
                    fails.append(f"{tab} unavailable: {d.get('reason')}")
            else:
                await page.wait_for_timeout(2000)
            await page.screenshot(path=str(out / f"{host}-{tab}.png"), full_page=True)
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, choices=sorted(HOSTS))
    ap.add_argument("--out", required=True)
    ap.add_argument("--ping", action="store_true", help="send ONE 'ping' to the live Alice")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(a.host, out, a.ping))
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
