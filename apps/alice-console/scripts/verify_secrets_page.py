#!/usr/bin/env python3
"""The Secrets page in a real browser, phone and desktop: a local console on
loopback, fakes for everything around it, made-up values.

Saves (typed, pasted, several lines), replaces and deletes; proves it's him with a
passkey, and with the password as in the app's web view, which has neither passkeys
nor confirm() (played by Chromium without them; Safari itself is not tried). At the end it looks for the values in everything the console wrote and
in everything the browser kept on disk.

  python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _nav import open_tab  # noqa: E402
import verify_local_backends as vlb  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

TYPED = "made-up-typed-Zq7vT4nK9wX2b"
PASTED = "-----BEGIN MADE UP KEY-----\nmade-up-pasted-qW3eR5tY7u\n-----END MADE UP KEY-----"
AGAIN = "made-up-again-Hd3Jf6Ga1Ps0"
VALUES = (TYPED, "made-up-pasted-qW3eR5tY7u", AGAIN)
WEB_VIEW = """delete window.PublicKeyCredential; window.confirm = () => false; window.alert = () => {};"""


def older(cookie: str, root: Path) -> str:
    """Signed with the key of this throwaway console."""
    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    def b64d(s: str) -> bytes:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    key = b64d(json.loads((root / "home/.config/alice-console/auth.json").read_text())["session_key"])
    body = b64(json.dumps({**json.loads(b64d(cookie.split(".")[0])), "at": 1}).encode())
    return f"{body}.{b64(hmac.new(key, body.encode(), hashlib.sha256).digest())}"


async def visit(p, base: str, root: Path, out: Path, label: str, phone: bool, web_view: bool) -> list[str]:
    secrets_dir, fails = root / "secrets", []

    def bad(ok: bool, what: str) -> None:
        if not ok:
            fails.append(f"{label}: {what}")

    profile = root / f"browser-{label}"
    ctx = await p.chromium.launch_persistent_context(
        str(profile), headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"],
        viewport={"width": 390, "height": 844} if phone else {"width": 1440, "height": 900},
        is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1,
        permissions=["clipboard-read", "clipboard-write"])
    page = ctx.pages[0]
    page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
    page.on("console", lambda m: fails.append(f"{label}: {m.text[:200]}") if "Content Security Policy" in m.text or any(v in m.text for v in VALUES) else None)
    page.on("request", lambda r: fails.append(f"{label}: a value in an address") if any(v in r.url for v in VALUES) else None)
    if web_view:
        await page.add_init_script(WEB_VIEW)
    else:
        cdp = await ctx.new_cdp_session(page)
        await cdp.send("WebAuthn.enable")
        await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
            "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True}})
    await login(page, base)
    if not web_view:
        await open_tab(page, "account")
        await page.click("#passkeyAddBtn")
        await page.locator("#passkeyMsg", has_text="Passkey added").wait_for(timeout=10000)

    async def snap(name: str) -> None:
        await page.wait_for_timeout(150)
        await page.screenshot(path=str(out / f"{label}-{name}.png"), full_page=True)

    async def said(text: str) -> None:
        try:
            await page.locator("#secMsg", has_text=text).wait_for(timeout=10000)
        except Exception:
            bad(False, f"expected {text!r}, the page says {await page.locator('#secMsg').text_content()!r}")

    async def grown_old() -> None:
        """As if he had signed in long ago: the same session with that time in it."""
        for c in await ctx.cookies():
            if c["name"] == "alice_console_session":
                await ctx.add_cookies([{**c, "value": older(c["value"], root)}])
        await open_tab(page, "chat")
        await open_tab(page, "secrets")
        await page.wait_for_timeout(300)

    async def prove() -> None:
        if web_view:
            await page.locator("#secPassword").wait_for(state="visible", timeout=10000)
            await page.fill("#secPassword", "wrong")
            await page.click("#secYes")
            await page.locator("#secAskText", has_text="wasn't it").wait_for(timeout=10000)
            await snap("password")
            await page.fill("#secPassword", vlb.PASSWORD)
            await page.click("#secYes")

    await open_tab(page, "secrets")
    await page.locator("#secList li", has_text="made-up-old").wait_for(timeout=10000)
    await snap("empty")
    bad(await page.eval_on_selector("#secNames", "d => [...d.options].map(o => o.value).join()") == "made-up-old", "no suggestions")

    # typed, masked, shown
    await page.fill("#secName", "github-token")
    await page.fill("#secValue", TYPED)
    bad(await page.eval_on_selector("#secValue", "e => getComputedStyle(e).webkitTextSecurity") == "disc", "the value isn't masked")
    await snap("masked")
    await page.click("#secShow")
    bad(await page.eval_on_selector("#secValue", "e => getComputedStyle(e).webkitTextSecurity") == "none", "Show doesn't show it")
    await snap("shown")
    await grown_old()
    bad(await page.input_value("#secValue") == "", "the value is still there after leaving the page")
    await page.fill("#secName", "github-token")
    await page.fill("#secValue", TYPED)
    await page.click("#secSave")
    await prove()
    await said("Saved as github-token")
    await snap("saved")
    bad((secrets_dir / "github-token").read_text() == TYPED, "not in the file")
    bad(await page.input_value("#secValue") == "" and await page.input_value("#secName") == "", "the form isn't empty")
    bad(await page.locator("#secValue.sec-hidden").count() == 1, "still showing after saving")

    # pasted, several lines
    await page.evaluate("t => navigator.clipboard.writeText(t)", PASTED)
    await page.fill("#secName", "made-up.pem")
    await page.click("#secPaste")
    await page.wait_for_timeout(500)
    await snap("several-lines")
    await page.click("#secSave")
    await said("Saved as made-up.pem")
    bad((secrets_dir / "made-up.pem").read_text() == PASTED + "\n", "the pasted one isn't right")
    await page.evaluate("navigator.clipboard.writeText('')")

    # replace: asks first
    await page.locator("#secList li", has_text="github-token").get_by_role("button", name="Replace").click()
    await page.fill("#secValue", AGAIN)
    await page.click("#secSave")
    await page.locator("#secAskText", has_text="Replace github-token?").wait_for()
    await snap("replace")
    await page.click("#secNo")
    bad((secrets_dir / "github-token").read_text() == TYPED, "replaced after Cancel")
    await page.click("#secSave")
    await page.click("#secYes")
    await said("Saved as github-token")
    bad((secrets_dir / "github-token").read_text() == AGAIN, "not replaced")

    # delete: asks first
    await page.locator("#secList li", has_text="github-token").get_by_role("button", name="Delete").click()
    await snap("delete")
    await page.click("#secNo")
    bad((secrets_dir / "github-token").exists(), "deleted after Cancel")
    for name in ("github-token", "made-up.pem"):
        await page.locator("#secList li", has_text=name).get_by_role("button", name="Delete").click()
        await page.click("#secYes")
        await said(f"{name} is deleted")
    bad(sorted(f.name for f in secrets_dir.iterdir() if f.is_file()) == ["made-up-old"], "not deleted")

    # a bad name, and what's left in the browser with a value in the field
    await page.fill("#secName", "two words")
    await page.fill("#secValue", TYPED)
    await page.click("#secSave")
    await said("A name is one word")
    wide = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
    bad(wide <= 0, f"{wide}px too wide")
    small = await page.evaluate("""() => [...document.querySelectorAll('[data-panel=secrets] button')]
        .filter(b => b.offsetParent && b.getBoundingClientRect().height < 44).map(b => b.textContent)""")
    bad(not small, f"small buttons {small}")
    stored = await page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}, history.state, location.href, document.cookie])")
    bad(not any(v in stored for v in VALUES), "a value in the browser's storage")
    await ctx.close()
    return fails


def places(root: Path) -> list[str]:
    """Files with a value in them, also as UTF-16, which browsers use."""
    want = [w for v in VALUES for w in (v.encode(), v.encode("utf-16-le"))]
    return sorted(str(f.relative_to(root)) for f in root.rglob("*")
                  if f.is_file() and not f.is_symlink() and any(w in f.read_bytes() for w in want))


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        for label, phone, web_view in (("desktop", False, False), ("phone", True, False), ("app", True, True)):
            with tempfile.TemporaryDirectory(prefix="secrets-page-") as tmp:
                root = Path(tmp)
                (root / "secrets").mkdir(mode=0o700)
                (root / "secrets/made-up-old").write_text("x" * 12)
                (root / "bin").mkdir()
                ports = {"status": free_port(), "llama": free_port()}
                serve(fake_status_site([], []), ports["status"])
                serve(fake_llama(), ports["llama"])
                proc, base = start_console(root, "statussite", ports, root / "bin", {
                    "ALICE_SECRETS_DIR": str(root / "secrets")})
                (root / "mind/inner/surface").mkdir(parents=True, exist_ok=True)
                base = base.replace("127.0.0.1", "localhost")
                try:
                    fails += await visit(p, base, root, out, label, phone, web_view)
                finally:
                    proc.kill()             # a stream of the chat would hold a gentler end up
                    proc.wait(10)
                kept = [f for f in places(root) if not f.startswith("secrets/.previous/")]
                if kept:
                    fails.append(f"{label}: a value is left in {kept}")
                told = len(list((root / "mind/inner/surface").glob("*.md")))
                if told != 5:
                    fails.append(f"{label}: Alice was told {told} times, not 5")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(f"FAIL {f}" for f in fails) or "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
