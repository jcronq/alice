#!/usr/bin/env python3
"""Playwright pass: passkeys + change-password + hardening, LOCAL fakes only.

Runs this tree's console on loopback (statussite config, fake status-site
— no live Alice, no live LLM) and drives it at http://localhost:<port>
(a secure context, so WebAuthn works; rpId = localhost is allowed for
loopback peers only). Chromium's virtual authenticator (CDP
WebAuthn.addVirtualAuthenticator, internal transport, UV) plays Face ID.

  1. password login → Account tab → add a passkey
  2. sign out → "Sign in with passkey" → back in
  3. change password: a second browser (signed in before) is logged out,
     the old password stops working, the new one works
  4. a chat reply carrying raw HTML renders as text (no element injected)
  5. no CSP violations / page errors anywhere

  python3 scripts/verify_account_security.py --out /tmp/account-shots

Exit 0 = all checks passed. Needs: playwright (+ chromium), fastapi,
uvicorn, webauthn.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
from _nav import open_tab  # noqa: E402

NEW_PASSWORD = "a much longer new passphrase"
XSS = '<img src="x" id="pwned"> **bold** <script>window.__pwned=1</script>'


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(viewport={"width": 1200, "height": 850})
        page = await ctx.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
        page.on("console", lambda m: problems.append(m.text) if "Content Security Policy" in m.text else None)

        cdp = await ctx.new_cdp_session(page)
        await cdp.send("WebAuthn.enable")
        await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
            "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True,
        }})

        async def password_login(pw: str) -> bool:
            await page.goto(f"{base}/login")
            await page.fill("#username", "jason")
            await page.fill("#password", pw)
            await page.click('.login-form button[type="submit"]')
            try:
                await page.wait_for_selector("#profileBtn", timeout=5000)
                return True
            except Exception:
                return False

        # 1. password login + register a passkey
        await page.goto(f"{base}/login")
        if not await page.locator("#passkeyLoginBtn").is_visible():
            fails.append("passkey button hidden on localhost (secure context)")
        await page.screenshot(path=str(out / "01-login.png"))
        if not await password_login(vlb.PASSWORD):
            fails.append("password login failed")
            return fails

        # 4. raw HTML in a reply renders as text
        chat = page.locator("alice-chat")
        try:
            await chat.locator(".chat-bubble", has_text="bold").first.wait_for(timeout=10000)
            if await chat.locator("#pwned").count():
                fails.append("raw <img> from a reply was rendered as an element")
            if not await chat.locator(".chat-bubble strong", has_text="bold").count():
                fails.append("markdown no longer renders")
            if await page.evaluate("window.__pwned === 1"):
                fails.append("script from a reply executed")
        except Exception:
            fails.append("seeded reply never rendered")
        await page.screenshot(path=str(out / "02-chat-raw-html-as-text.png"))

        await open_tab(page, 'account')
        add = page.locator("#passkeyAddBtn")
        try:
            await add.wait_for(state="visible", timeout=5000)
            await add.click()
            await page.locator("#passkeyMsg", has_text="Passkey added").wait_for(timeout=10000)
            await page.locator("#passkeyList li", has_text="localhost").wait_for(timeout=5000)
        except Exception as e:
            fails.append(f"passkey registration failed ({type(e).__name__}): "
                         f"{await page.locator('#passkeyMsg').text_content()}")
        await page.screenshot(path=str(out / "03-account-passkey-added.png"), full_page=True)

        # 2. sign out, sign back in with the passkey
        await page.click("#profileBtn"); await page.click("#logoutBtn")
        await page.wait_for_url("**/login")
        await page.click("#passkeyLoginBtn")
        try:
            await page.wait_for_selector("#profileBtn", timeout=10000)
        except Exception:
            fails.append(f"passkey login failed: {await page.locator('#loginError').text_content()}")
        await page.screenshot(path=str(out / "04-signed-in-with-passkey.png"))

        # 3. change password; a session from another browser dies
        other = await browser.new_context()
        op = await other.new_page()
        await op.goto(f"{base}/login")
        await op.fill("#username", "jason")
        await op.fill("#password", vlb.PASSWORD)
        await op.click('.login-form button[type="submit"]')
        await op.wait_for_selector("#profileBtn", timeout=10000)

        await open_tab(page, 'account')
        await page.fill("#pwCurrent", vlb.PASSWORD)
        await page.fill("#pwNew", NEW_PASSWORD)
        await page.fill("#pwConfirm", NEW_PASSWORD)
        await page.screenshot(path=str(out / "05-change-password-filled.png"), full_page=True)
        await page.click('#pwForm button[type="submit"]')
        try:
            await page.locator("#pwMsg", has_text="Password changed").wait_for(timeout=10000)
        except Exception:
            fails.append(f"change password failed: {await page.locator('#pwMsg').text_content()}")
        await page.screenshot(path=str(out / "06-password-changed.png"), full_page=True)
        if (await page.request.get(f"{base}/api/me")).status != 200:
            fails.append("this browser was logged out by its own password change")
        if (await op.request.get(f"{base}/api/me")).status != 401:
            fails.append("other browser's session survived the password change")
        await other.close()

        await page.click("#profileBtn"); await page.click("#logoutBtn")
        await page.wait_for_url("**/login")
        if await password_login(vlb.PASSWORD):
            fails.append("old password still works")
        await page.screenshot(path=str(out / "07-old-password-rejected.png"))
        if not await password_login(NEW_PASSWORD):
            fails.append("new password rejected")
        await page.screenshot(path=str(out / "08-new-password-works.png"))

        if problems:
            fails.append(f"CSP / page errors: {problems[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(vlb.APP_DIR / "screenshots/account-security"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc).isoformat()
    rows = [{"from": "alice", "at": now, "text": XSS}]
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vlb.fake_status_site(rows, []), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "statussite"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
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
