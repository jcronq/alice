#!/usr/bin/env python3
"""Playwright pass: Web Push service worker + Account → Notifications states.
LOCAL fakes only: this tree's console on loopback (statussite config, fake
status-site), driven at http://localhost:<port> (a secure context, so the
service worker registers). The console runs with HTTPS_PROXY pointed at a
dead port, so even a stray send can't reach a real push service.

Per viewport (390x844 phone, 1440x900 desktop):
  1. the service worker registers at scope "/", serves with
     Service-Worker-Allowed + no-cache, and has no fetch handler (the app
     reloads and /api/me works under it);
  2. the page reports presence (visible) to /api/push/presence;
  3. Notifications states render: off → Turn on (PushManager.subscribe is
     stubbed with a fake FCM endpoint, since headless Chromium can't reach
     a push service) → on (+ Send test, device listed) → Turn off; denied;
     unsupported; plain-http origin; iPhone Safari (not the home-screen app);
  4. a push delivered to the worker (CDP ServiceWorker.deliverPushMessage)
     shows an "Alice" notification with the reply preview;
  5. no CSP violations / page errors.

  python3 scripts/verify_push.py --out /tmp/push-shots

Exit 0 = all checks passed. Needs: playwright (+ chromium), fastapi, uvicorn.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
from _nav import open_tab  # noqa: E402

FAKE_ENDPOINT = "https://fcm.googleapis.com/fcm/send/verify-push-local-fake"
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1")

# Headless Chromium has no route to a push service: stub subscribe with a
# fake (but well-formed) FCM subscription. Everything after it is real.
STUB_SUBSCRIBE = """
(() => {
  if (!window.PushManager) return;
  let current = null;
  const fake = {
    endpoint: %s,
    toJSON() { return { endpoint: this.endpoint, keys: {
      p256dh: "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM",
      auth: "tBHItJI5svbpez7KI4CCXg" } }; },
    async unsubscribe() { current = null; return true; },
  };
  PushManager.prototype.subscribe = async function () { current = fake; return fake; };
  PushManager.prototype.getSubscription = async function () { return current; };
})();
""" % json.dumps(FAKE_ENDPOINT)

# Headless Chromium denies notifications outright (grant_permissions doesn't
# stick), so the permission is stubbed too: granted by default, denied for
# the "blocked" case.
GRANTED = ("Object.defineProperty(Notification, 'permission', { get: () => 'granted', configurable: true });"
           "Notification.requestPermission = async () => 'granted';")
DENIED = ("Object.defineProperty(Notification, 'permission', { get: () => 'denied', configurable: true });"
          "Notification.requestPermission = async () => 'denied';")
UNSUPPORTED = "delete window.PushManager;"
INSECURE = "Object.defineProperty(window, 'isSecureContext', { get: () => false });"

SW_HARNESS = """async ({src, origin}) => {
  const L = {};
  const shown = [], opened = [], posted = [];
  let focused = false, windows = [];
  const badges = [];
  const self = {
    navigator: { setAppBadge: async (n) => { badges.push(n); } },
    location: new URL(origin + "/sw.js"),
    addEventListener: (t, f) => { (L[t] = L[t] || []).push(f); },
    skipWaiting() {},
    registration: { showNotification: async (title, o) => { shown.push({title, ...o}); } },
    clients: {
      claim: async () => {},
      matchAll: async () => windows,
      openWindow: async (u) => { opened.push(u); },
    },
  };
  new Function("self", src)(self);
  const fire = async (t, ev) => { let p; ev.waitUntil = (x) => { p = x; }; for (const f of L[t] || []) f(ev); await p; };
  const data = JSON.stringify({title: "Alice", body: "Fixed the lights — try now.", tag: "alice-chat", msg_id: "r1", url: "/?m=r1#chat"});
  await fire("push", {data: {json: () => JSON.parse(data), text: () => data}});
  const s1 = shown.splice(0);
  await fire("push", {data: {json: () => { throw new Error("x"); }, text: () => "not json"}});
  const bad = shown.splice(0).map(n => ({title: n.title, body: n.body}));
  const note = {data: s1[0] && s1[0].data, close() {}};
  await fire("notificationclick", {notification: note});
  windows = [{url: origin + "/#tasks", focus: async () => { focused = true; }, postMessage: (m) => posted.push(m)}];
  await fire("notificationclick", {notification: note});
  // An alert about a review page: to an open console, and to one showing the sign-in.
  const review = {data: {url: "/review/new-map", msg_id: "r2"}, close() {}};
  await fire("notificationclick", {notification: review});
  // A new task: its own title, a number on the app, and its own place next to the chat's.
  await fire("push", {data: {json: () => ({title: "Look at the new map", body: "Have a look and answer.", tag: "alice-task:review-new-map", url: "/review/new-map", badge: 3})}});
  const task = shown.splice(0);
  const navigated = [];
  windows = [{url: origin + "/login", focus: async () => {}, postMessage: (m) => posted.push(m), navigate: async (u) => { navigated.push(u); }}];
  await fire("notificationclick", {notification: review});
  return {task, badges, shown: s1, shown_bad: bad, opened, posted, navigated, focused, fetch_listeners: (L.fetch || []).length};
}"""

VIEWPORTS = {
    "390": {"viewport": vlb.PHONE, "is_mobile": True, "has_touch": True},
    "1440": {"viewport": {"width": 1440, "height": 900}},
}


async def login(page, base: str) -> None:
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)


async def state_of(page) -> tuple[str, str]:
    el = page.locator("#notifyState")
    await page.wait_for_function(
        "() => document.querySelector('#notifyState')?.dataset.state !== 'loading'", timeout=10000)
    return await el.get_attribute("data-state") or "", (await el.text_content() or "").strip()


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])

        async def new_page(vp: str, *, init: str = GRANTED, ua: str | None = None):
            opts = dict(VIEWPORTS[vp])
            if ua:
                opts["user_agent"] = ua
            ctx = await browser.new_context(**opts)
            await ctx.add_init_script(STUB_SUBSCRIBE + init)
            page = await ctx.new_page()
            problems: list[str] = []
            page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
            page.on("console", lambda m: problems.append(m.text) if "Content Security Policy" in m.text else None)
            return ctx, page, problems

        for vp in VIEWPORTS:
            tag = f"[{vp}]"
            # ---- worker registration, presence, off → on → off ----
            ctx, page, problems = await new_page(vp)
            beats: list[dict] = []
            page.on("request", lambda r: beats.append(json.loads(r.post_data or "{}"))
                    if r.url.endswith("/api/push/presence") else None)
            await login(page, base)
            try:
                scope = await page.evaluate("navigator.serviceWorker.ready.then(r => r.scope)")
                if scope != base + "/":
                    fails.append(f"{tag} service worker scope {scope!r}, want {base}/")
            except Exception as e:
                fails.append(f"{tag} service worker never became ready: {e}")
            r = await page.request.get(f"{base}/sw.js")
            if r.headers.get("service-worker-allowed") != "/" or "no-cache" not in (r.headers.get("cache-control") or ""):
                fails.append(f"{tag} /sw.js headers wrong: {r.headers}")
            await page.reload()
            await page.wait_for_selector("#profileBtn", timeout=10000)
            if (await page.request.get(f"{base}/api/me")).status != 200:
                fails.append(f"{tag} session broken under the service worker")
            await page.wait_for_timeout(300)
            if not any(b.get("visible") is True and b.get("client_id") for b in beats):
                fails.append(f"{tag} page never reported presence: {beats[:3]}")

            await open_tab(page, "account")
            await page.locator("#notifySection").scroll_into_view_if_needed()
            st, text = await state_of(page)
            if st != "off" or "Off" not in text or not await page.locator("#notifyToggle", has_text="Turn on").is_visible():
                fails.append(f"{tag} expected off state, got {st!r} {text!r}")
            await page.locator("#notifySection").screenshot(path=str(out / f"{vp}-1-off.png"))

            await page.click("#notifyToggle")
            try:
                await page.wait_for_function(
                    "() => document.querySelector('#notifyState').dataset.state === 'on'", timeout=10000)
            except Exception:
                fails.append(f"{tag} Turn on didn't reach 'on': {await page.locator('#notifyMsg').text_content()}")
            if not await page.locator("#notifyTest").is_visible():
                fails.append(f"{tag} Send test hidden while on")
            if not await page.locator("#notifyDevices li", has_text="(this device)").count():
                fails.append(f"{tag} this device not listed")
            subs = (await (await page.request.get(f"{base}/api/push/subscriptions")).json())["subscriptions"]
            if [s["endpoint"] for s in subs] != [FAKE_ENDPOINT]:
                fails.append(f"{tag} server subscriptions {subs}")
            await page.locator("#notifySection").screenshot(path=str(out / f"{vp}-2-on.png"))
            # In context: the section on the phone viewport, as he'd see it.
            await page.mouse.click(5, 5)
            await page.wait_for_timeout(200)
            await page.screenshot(path=str(out / f"{vp}-account-view.png"))

            # The worker's push / notificationclick handlers, run against a
            # fake ``self`` (headless can't show real notifications).
            if vp == "1440":
                sw = await (await page.request.get(f"{base}/sw.js")).text()
                res = await page.evaluate(SW_HARNESS, {"src": sw, "origin": base})
                n = res["shown"]
                if not (n and n[0]["title"] == "Alice" and n[0]["body"] == "Fixed the lights — try now."
                        and n[0]["tag"] == "alice-chat" and n[0]["data"]["msg_id"] == "r1"):
                    fails.append(f"{tag} push handler showed {n}")
                if res["shown_bad"] != [{"title": "Alice", "body": "not json"}]:
                    fails.append(f"{tag} non-JSON push handled wrong: {res['shown_bad']}")
                if res["opened"] != [base + "/?m=r1#chat"]:
                    fails.append(f"{tag} notificationclick with no window opened {res['opened']}")
                want = [{"type": "alice-push-open", "msg_id": "r1", "url": "/"}, {"type": "alice-push-open", "msg_id": "r2", "url": "/review/new-map"}]
                if res["navigated"] != [base + "/review/new-map"]:
                    fails.append(f"{tag} notificationclick on the sign-in page went to {res['navigated']}")
                if res["posted"] != want or not res["focused"]:
                    fails.append(f"{tag} notificationclick with a window: posted {res['posted']}, focused {res['focused']}")
                t = res["task"]
                if [(x["title"], x["tag"], x["data"]["url"]) for x in t] != [("Look at the new map", "alice-task:review-new-map", "/review/new-map")] or res["badges"] != [3]:
                    fails.append(f"{tag} a task's push showed {t}, numbers {res['badges']}")
                if res["fetch_listeners"]:
                    fails.append(f"{tag} sw.js registers a fetch handler")

            await page.click("#notifyToggle")  # Turn off
            try:
                await page.wait_for_function(
                    "() => document.querySelector('#notifyState').dataset.state === 'off'", timeout=10000)
            except Exception:
                fails.append(f"{tag} Turn off didn't reach 'off'")
            subs = (await (await page.request.get(f"{base}/api/push/subscriptions")).json())["subscriptions"]
            if subs:
                fails.append(f"{tag} subscription survived Turn off: {subs}")
            if problems:
                fails.append(f"{tag} CSP / page errors: {problems[:3]}")
            await ctx.close()

            # ---- the other states ----
            cases = [
                ("denied", DENIED, None, "blocked"),
                ("unsupported", GRANTED + UNSUPPORTED, None, "not supported"),
                ("insecure", GRANTED + INSECURE, None, "https"),
                ("ios-browser", "", IPHONE_UA, "Add to Home Screen"),
            ]
            for i, (want, init, ua, needle) in enumerate(cases, start=3):
                ctx, page, problems = await new_page(vp, init=init or GRANTED, ua=ua)
                await login(page, base)
                await open_tab(page, "account")
                await page.locator("#notifySection").scroll_into_view_if_needed()
                st, text = await state_of(page)
                help_text = (await page.locator("#notifyHelp").text_content() or "")
                if st != want or needle.lower() not in (text + " " + help_text).lower():
                    fails.append(f"{tag} expected {want!r} state, got {st!r}: {text!r} / {help_text!r}")
                if await page.locator("#notifyToggle").is_visible():
                    fails.append(f"{tag} {want}: Turn on button shown")
                await page.locator("#notifySection").screenshot(path=str(out / f"{vp}-{i}-{want}.png"))
                if problems:
                    fails.append(f"{tag} {want}: CSP / page errors: {problems[:3]}")
                await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(vlb.APP_DIR / "screenshots/push"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc).isoformat()
    rows = [{"id": "r0", "from": "alice", "at": now, "text": "hello"}]
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vlb.fake_status_site(rows, []), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "statussite"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        # No real push service, ever: https egress goes to a dead proxy.
        no_egress = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
                     "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        proc, base = vlb.start_console(root, "statussite", ports, bindir, extra_env=no_egress)
        try:
            fails = asyncio.run(run(base.replace("127.0.0.1", "localhost"), out))
        finally:
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
