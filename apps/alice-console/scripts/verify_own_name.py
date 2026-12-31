#!/usr/bin/env python3
"""Profile & sign-in → Your name, in the owner's app and in a real browser: small and large phone and
desktop, light and dark. A console on loopback, fakes around it, a made-up mind.

A wrong password and a name of somebody else change nothing and say so; the right one changes the name,
this device and another one stay signed in, and the old name no longer signs in. With a passkey instead
of the password the same. What Alice calls them is saved apart from it.

  python3 apps/alice-console/scripts/verify_own_name.py --out /tmp/name-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _nav import open_tab  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402

PARTS = "chat,tasks,activity,about,config,services,credentials"
PASSWORD = "four words in a row"
PERSONAE = "agent:\n  name: Alice\nuser:\n  name: Robin\n"
PEOPLE = """principals:
  robin: {role: owner, primary: true, display_name: Robin}
  kim: {role: household, display_name: Kim}
"""
VIEWS = (("small-phone", 320, 568), ("large-phone", 430, 932), ("desktop", 1440, 900))

#: What sticks out of the page or is hard to read in the section (WCAG contrast).
LOOK = """() => {
  const rgb = (c) => c.match(/[\\d.]+/g).map(Number);
  const lum = (c) => { const [r, g, b] = rgb(c).map((v) => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
  const behind = (n) => { for (; n; n = n.parentElement) { const c = rgb(getComputedStyle(n).backgroundColor); if (c.length < 4 || c[3] === 1) return `rgb(${c.slice(0, 3)})`; } return "rgb(255,255,255)"; };
  const bad = document.documentElement.scrollWidth > innerWidth ? ["the page is too wide"] : [];
  for (const n of document.querySelectorAll("#nameSection :is(h2, h3, p, label, input, button)")) {
    const r = n.getBoundingClientRect();
    if (!r.width) continue;
    if (r.left < 0 || r.right > innerWidth + .5) bad.push(`${n.id || n.tagName} sticks out`);
    const [a, b] = [lum(getComputedStyle(n).color), lum(behind(n))].sort((x, y) => y - x), c = (a + .05) / (b + .05);
    if (c < 4.5) bad.push(`${n.id || n.textContent.slice(0, 20)}: contrast ${c.toFixed(1)}`);
  }
  return bad;
}"""


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def sign_in_file() -> str:
    salt = b"0123456789abcdef"
    return json.dumps({"username": "robin", "salt": b64(salt), "session_key": b64(b"k" * 32),
                       "hash": b64(hashlib.scrypt(PASSWORD.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32))})


async def login(page, base: str, name: str) -> bool:
    await page.goto(f"{base}/login")
    await page.fill("#username", name)
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    try:
        await page.wait_for_selector("#profileBtn", timeout=15000)
        return True
    except Exception:
        return False


async def visit(p, base: str, root: Path, out: Path, view: tuple[str, int, int], scheme: str) -> list[str]:
    label, phone = f"{view[0]}-{scheme}", "phone" in view[0]
    fails: list[str] = []

    def check(ok: bool, what: str) -> None:
        if not ok:
            fails.append(f"{label}: {what}")

    (root / "cfg/auth.json").write_text(sign_in_file())
    (root / "cfg/passkeys.json").unlink(missing_ok=True)
    (root / "mind/personae.yml").write_text(PERSONAE)
    browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = await browser.new_context(viewport={"width": view[1], "height": view[2]}, is_mobile=phone, has_touch=phone,
                                    device_scale_factor=2 if phone else 1, color_scheme=scheme, service_workers="block")
    page, other = await ctx.new_page(), await (await browser.new_context()).new_page()
    page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
    page.on("console", lambda m: fails.append(f"{label}: {m.text}") if "Content Security Policy" in m.text else None)
    cdp = await ctx.new_cdp_session(page)
    await cdp.send("WebAuthn.enable")
    await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
        "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
        "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True}})

    async def shot(what: str) -> None:
        await page.locator("#nameSection").scroll_into_view_if_needed()
        for wrong in await page.evaluate(LOOK):
            check(False, f"{what}: {wrong}")
        await page.locator("#nameSection").screenshot(path=str(out / f"{label}-{what}.png"))

    async def says(sel: str, text: str) -> None:
        try:
            await page.locator(sel, has_text=text).wait_for(timeout=10000)
        except Exception:
            check(False, f"{sel} doesn't say {text!r}: {await page.locator(sel).text_content()!r}")

    async def change(name: str, password: str) -> None:
        await page.fill("#signName", name)
        await page.fill("#signNameCurrent", password)
        await page.click("#signNameBtn")

    check(await login(page, base, "robin") and await login(other, base, "robin"), "can't sign in")
    await open_tab(page, "account")
    await page.locator("#nameSection").wait_for(timeout=10000)
    check(await page.inner_text("#signNameNow") == "robin", "it doesn't say the name of today")
    check(await page.input_value("#calledName") == "Robin", "it doesn't say what she calls them")
    check(not await page.locator("#signNamePasskeyBtn").is_visible(), "a passkey is offered where there is none")
    await page.screenshot(path=str(out / f"{label}-page.png"))
    await shot("before")

    await change("max", "not the password")
    await says("#signNameMsg", "isn't your password")
    await change("Kim", PASSWORD)
    await says("#signNameMsg", "Kim is already here")
    await shot("refused")
    check(await page.inner_text("#signNameNow") == "robin", "a refused name is shown as changed")

    await change("Max", PASSWORD)
    await says("#signNameMsg", 'you sign in as "max"')
    check(await page.inner_text("#signNameNow") == "max" and await page.input_value("#signNameCurrent") == "", "the page has the old name")
    check((await page.locator("#menuName").text_content()) == "Max", "the menu has the old name")
    await page.fill("#calledName", "Maxi")
    await page.click("#calledForm button[type=submit]")
    await says("#calledMsg", "under the name Maxi")
    await shot("changed")
    check("called: Maxi" in (root / "mind/personae.yml").read_text(), "personae.yml doesn't have it")

    await page.route("**/api/alice/restart", lambda r: r.fulfill(json={"ok": True}))
    page.once("dialog", lambda d: asyncio.ensure_future(d.accept()))
    await page.click("#calledRestartBtn")
    await says("#calledMsg", "Restarted")

    await page.reload()
    await page.locator("#nameSection").wait_for(timeout=10000)
    check(await page.inner_text("#signNameNow") == "max" and await page.input_value("#calledName") == "Maxi", "it is gone after a reload")
    me = await other.request.get(f"{base}/api/me")
    check(me.status == 200 and (await me.json())["username"] == "max", "the other device was signed out")

    await page.click("#passkeyAddBtn")
    await says("#passkeyMsg", "Passkey added")
    await page.locator("#signNamePasskeyBtn").wait_for(timeout=5000)
    await shot("with-passkey")
    await page.fill("#signName", "robina")
    await page.click("#signNamePasskeyBtn")
    await says("#signNameMsg", 'you sign in as "robina"')

    await page.evaluate("fetch('/logout', {method: 'POST'})")
    await page.goto(f"{base}/login")
    for name, status in (("max", 401), ("robina", 200)):
        r = await other.request.post(f"{base}/login", form={"username": name, "password": PASSWORD})
        check(r.status == status, f"signing in as {name} gives {r.status}")
    await page.click("#passkeyLoginBtn")
    try:
        await page.wait_for_selector("#profileBtn", timeout=10000)
    except Exception:
        check(False, "the passkey no longer signs in")
    await browser.close()
    return fails


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        with tempfile.TemporaryDirectory(prefix="own-name-") as tmp:
            root = Path(tmp)
            for d in ("bin", "state", "cfg", "mind"):
                (root / d).mkdir()
            (root / "cfg/auth.json").write_text(sign_in_file())
            (root / "cfg/principals.yaml").write_text(PEOPLE)
            ports = {"status": free_port(), "llama": free_port()}
            serve(fake_status_site([], []), ports["status"])
            serve(fake_llama(), ports["llama"])
            proc, base = start_console(root, "statussite", ports, root / "bin", {
                "ALICE_CONSOLE_PARTS": PARTS, "ALICE_UPDATE_NOTICE": "off", "ALICE_CONSOLE_AUTH": str(root / "cfg/auth.json"),
                "ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "state")})
            try:
                for view in VIEWS:
                    for scheme in ("light", "dark"):
                        fails += await visit(p, base.replace("127.0.0.1", "localhost"), root, out, view, scheme)
            finally:
                proc.kill()
                proc.wait(10)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(fails) or "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
