#!/usr/bin/env python3
"""The Secrets page in a real browser, phone and desktop: a local console on
loopback, fakes for the services and for everything around it, made-up values.

First every way in which a tap on Save could go unnoticed (nothing in the field, a name
with a space, a passkey window that never opens, one that is closed, no connection,
leaving too early, a script that didn't load): each has to end in a box at the button.
Then the services: tested and saved, refused, insisted on, a file with several fields,
the colours, and a key that got out until the old one is dead. "app" plays the web view
of the app, which has neither passkeys nor confirm() (Chromium without them; Safari
itself is not tried). At the end it looks for the values in everything the console wrote
and in everything the browser kept on disk.

  python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _nav import open_tab  # noqa: E402
import verify_local_backends as vlb  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402
from backend import secret_services  # noqa: E402
from backend.secret_store import SecretStore  # noqa: E402

GH, GH2, BAD = "made-up-gh-Zq7vT4nK9wX2b", "made-up-gh-Hd3Jf6Ga1Ps0", "made-up-bad-pL0oK9iJ8u"
CF, CF2 = "made-up-cf-old-mN5bV4cX3z", "made-up-cf-new-aS2dF3gH4j"
ARR, ARR2 = "made-up-arr-rT6yU7iO8p", "made-up-arr-qA1zW2sX3e"
OTHER = "made-up-pasted-qW3eR5tY7u"
PASTED = f"-----BEGIN MADE UP KEY-----\n{OTHER}\n-----END MADE UP KEY-----"
VALUES = (GH, GH2, BAD, CF, CF2, ARR, ARR2, OTHER)
WEB_VIEW = """delete window.PublicKeyCredential; window.confirm = () => false; window.alert = () => {};"""


class Services(http.server.BaseHTTPRequestHandler):
    """GitHub, Cloudflare and Sonarr, as far as the tests ask them. A refusal repeats the key."""
    good: set[str] = set()

    def do_GET(self) -> None:  # noqa: N802
        key = self.headers.get("X-Api-Key") or self.headers.get("Authorization", "").removeprefix("Bearer ")
        ok, day = key in self.good, time.strftime("%Y-%m-%d", time.gmtime(time.time() + 90 * 86400))
        body = {"/user": {"login": "made-up-jason"}, "/verify": {"result": {"status": "active", "expires_on": f"{day}T00:00:00Z"}},
                "/api/v3/system/status": {"version": "4.0"}}.get(self.path, {})
        self.send_response(200 if ok else 401)
        if self.path == "/user" and ok:
            self.send_header("X-OAuth-Scopes", "repo, gist")
            self.send_header("GitHub-Authentication-Token-Expiration", f"{day} 12:00:00 UTC")
        self.end_headers()
        self.wfile.write(json.dumps(body if ok else {"message": f"bad key {key}"}).encode())

    def log_message(self, *_a: object) -> None:
        pass


def catalogue(root: Path, port: int) -> Path:
    os.environ.pop("ALICE_SECRET_SERVICES", None)          # of the round before
    cat = secret_services.catalogue()
    urls = {"github": "/user", "cloudflare": "/verify"}
    for s in cat["services"]:
        if s["id"] in urls:
            s["test"]["url"] = f"http://127.0.0.1:{port}{urls[s['id']]}"
    path = root / "services.json"
    path.write_text(json.dumps(cat))
    return path


def seed(root: Path, port: int) -> None:
    """What stands on the server before he comes: one of each colour."""
    d, mind = root / "secrets", root / "mind"
    d.mkdir(mode=0o700)
    (mind / "inner/surface").mkdir(parents=True, exist_ok=True)
    (d / "made-up-old").write_text("x" * 12)
    (d / "cloudflare-access.token").write_text(CF)
    (d / "sonarr-radarr.yaml").write_text(f"# made up\nsonarr:\n  url: http://127.0.0.1:{port}\n  api_key: {ARR}  # old\nradarr:\n  api_key: keep-me-too\n")
    (d / "wegmans.yaml").write_text("email: made.up@example.com\npassword: made-up-word\n")
    (d / "hue-upstairs").write_text("made-up-hue")
    (d / "a2a-identity.token").write_text("made-up-a2a")
    store = SecretStore(d)
    secret_services.mark(store, mind, "hue", "green", "Only in its own file; the logs were searched.")
    secret_services.mark(store, mind, "wegmans", "yellow", "It stood in Alice's transcript of 3 May.")
    secret_services.mark(store, mind, "cloudflare", "red", "It stood in a public repository for an hour.", "anybody on the internet")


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

    ctx = await p.chromium.launch_persistent_context(
        str(root / f"browser-{label}"), headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"],
        viewport={"width": 390, "height": 664} if phone else {"width": 1440, "height": 900},
        is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1,
        permissions=["clipboard-read", "clipboard-write"], service_workers="block")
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

    async def snap(name: str, full: bool = False) -> None:
        await page.wait_for_timeout(200)
        if full and phone:                      # the page scrolls inside the console: make the window long
            await page.set_viewport_size({"width": 390, "height": 1700})
            await page.wait_for_timeout(200)
        await page.screenshot(path=str(out / f"{label}-{name}.png"))
        if full and phone:
            await page.set_viewport_size({"width": 390, "height": 664})

    def entry(sid: str):
        return page.locator(f'[data-service="{sid}"]')

    async def says(at, kind: str, text: str, why: str) -> None:
        """The box at the button is there, says it, and can be seen without scrolling."""
        box = at.locator(f".sec-result.{kind}", has_text=text).last
        try:
            await box.wait_for(timeout=10000)
        except Exception:
            bad(False, f"{why}: expected {text!r}, the page says {await at.locator('.sec-result, .sec-ask').all_text_contents()}")
            return
        await page.wait_for_timeout(100)
        seen = await box.evaluate("""e => { const r = e.getBoundingClientRect(), y = Math.max(r.top, 0) + 12, t = document.elementFromPoint(r.left + 30, y);
            return r.bottom > 0 && r.top < innerHeight - 30 && e.contains(t); }""")
        bad(seen, f"{why}: the answer is out of sight")

    async def chip(sid: str, word: str) -> bool:
        """The answer comes first, then the list with its colours."""
        try:
            await entry(sid).locator(".sec-chip", has_text=word).wait_for(timeout=5000)
        except Exception:
            return False
        return True

    async def grown_old() -> None:
        """As if he had signed in long ago: the same session with that time in it."""
        for c in await ctx.cookies():
            if c["name"] == "alice_console_session":
                await ctx.add_cookies([{**c, "value": older(c["value"], root)}])
        await open_tab(page, "chat")
        await open_tab(page, "secrets")
        await page.wait_for_timeout(400)

    async def opened(sid: str) -> None:
        if await entry(sid).locator(".sec-open").count() == 0:
            await entry(sid).locator(".sec-head").click()

    async def paste(sid: str, value: str, field: str = "") -> None:
        await opened(sid)
        await (entry(sid).locator(f"#sec-{sid}-{field}") if field else entry(sid).locator(".sec-value").first).fill(value)

    async def tap_save(sid: str) -> None:
        await entry(sid).locator(".sec-save").click()

    await open_tab(page, "secrets")
    await entry("cloudflare").wait_for(timeout=10000)

    # ── the list: four colours, with a word, a reason and a day; the red one first ──
    chips = await page.eval_on_selector_all("#secServices > li", "l => l.map(e => [e.dataset.service, e.querySelector('.sec-chip')?.textContent || ''])")
    bad(chips[0] == ["cloudflare", "Change now"], f"the red one isn't first: {chips}")
    bad({"Safe", "Consider swapping", "Change now", "Not checked yet"} <= {c[1] for c in chips}, f"not all four colours: {chips}")
    bad(["github", ""] in chips and "truenas" not in dict(chips), "GitHub should be shown as not set, and what isn't there not at all")
    whys = await page.locator("#secServices").inner_text()
    bad("public repository" in whys and time.strftime("%Y") in whys, "no reason or no day")
    await snap("colours", full=True)

    # ── a tap on Save that could go unnoticed ──
    await opened("github")
    await tap_save("github")
    await says(entry("github"), "bad", "The field is empty", "an empty field")
    await snap("empty-field")
    await page.locator("#secOtherBox > summary").click()
    await page.fill("#secName", "GitHub token")
    await page.fill("#secValue", GH)
    await page.click("#secSave")
    await says(page.locator("#secOtherBox"), "bad", "GitHub has its own entry", "a name with a space")
    await snap("name-of-a-service")
    await page.locator("#secOtherBox").get_by_role("button", name="Open GitHub").click()
    bad(await page.input_value("#secValue") == "", "the value is still in the other field")
    await opened("github")

    await grown_old()
    await paste("github", GH)
    if not web_view:                            # a passkey window that never opens
        await page.evaluate("() => { window.realGet = navigator.credentials.get; navigator.credentials.get = () => new Promise(() => {}); }")
        await tap_save("github")
        await says(entry("github"), "busy", "Nothing is saved yet", "a passkey that hangs")
        await snap("passkey-waiting")
        await entry("github").get_by_role("button", name="Cancel").click()
        await says(entry("github"), "bad", "Not saved", "a passkey given up")
        bad(await entry("github").locator(".sec-value").input_value() == GH, "the value is gone after Cancel")
        await tap_save("github")                # and one he leaves behind
        await says(entry("github"), "busy", "Nothing is saved yet", "a passkey that hangs again")
    else:                                       # no passkey here: the question for the password
        await tap_save("github")
        await page.locator("#secPassword").wait_for(state="visible", timeout=10000)
        await snap("password")
    await open_tab(page, "chat")
    await page.locator("#secLeft", has_text="GitHub: nothing was saved").wait_for(timeout=5000)
    await snap("left-too-early")
    bad(not (secrets_dir / "github-token").exists(), "it was saved after all")
    await page.click("#secLeftGo")
    await opened("github")
    bad(await entry("github").locator(".sec-value").input_value() == "", "the value is still there after leaving the page")
    if not web_view:
        await page.evaluate("() => { navigator.credentials.get = () => Promise.reject(new DOMException('x', 'NotAllowedError')); }")
        await paste("github", GH)
        await tap_save("github")                # closed: on with the password
        await page.locator("#secPassword").wait_for(state="visible", timeout=10000)
        await page.click("#secNo")
        await says(entry("github"), "bad", "Not saved", "the password not given")
        await page.evaluate("() => { navigator.credentials.get = window.realGet.bind(navigator.credentials); }")

    await paste("github", GH)                   # the app is closed with something in the field
    await page.reload()
    await page.locator("#secLeft", has_text="GitHub: nothing was saved").wait_for(timeout=10000)
    await page.click("#secLeftOk")
    await open_tab(page, "secrets")

    # ── GitHub: proven, tested, saved ──
    await paste("github", GH)
    bad(await entry("github").locator(".sec-value").evaluate("e => getComputedStyle(e).webkitTextSecurity") == "disc", "the value isn't masked")
    await snap("pasted")
    await entry("github").get_by_role("button", name="Show").click()
    bad(await entry("github").locator(".sec-value").evaluate("e => getComputedStyle(e).webkitTextSecurity") == "none", "Show doesn't show it")
    await tap_save("github")
    if web_view:
        await page.locator("#secPassword").wait_for(state="visible", timeout=10000)
        await page.fill("#secPassword", "wrong")
        await page.click("#secYes")
        await page.locator("#secAskText", has_text="wasn't it").wait_for(timeout=10000)
        await page.fill("#secPassword", vlb.PASSWORD)
        await page.click("#secYes")
    await says(entry("github"), "ok", "Works. Signed in as made-up-jason. The right to change workflows is missing.", "GitHub")
    await snap("saved")
    bad((secrets_dir / "github-token").read_text() == GH, "not in the file")
    bad(await entry("github").locator(".sec-value").input_value() == "", "the field isn't empty")
    bad(await chip("github", "Safe"), "a new key that works isn't green")

    # ── one that is refused doesn't take its place, unless he insists ──
    await paste("github", BAD)
    await tap_save("github")
    await says(entry("github"), "bad", "GitHub doesn't accept this key. The one on the server stays", "a refused key")
    await snap("refused")
    bad((secrets_dir / "github-token").read_text() == GH, "the refused one took the place of the good one")
    await entry("github").get_by_role("button", name="Save it anyway").click()
    await says(entry("github"), "warn", "GitHub doesn't accept this key", "insisting")
    bad(await chip("github", "Not checked yet"), "a refused key kept the colour of the one before")
    bad((secrets_dir / "github-token").read_text() == BAD, "insisting didn't help")
    bad("Refused" in await entry("github").locator(".sec-state").text_content(), "the list doesn't say Refused")
    await snap("insisted")
    await paste("github", GH2)
    await tap_save("github")
    await says(entry("github"), "ok", "Works", "the next good one")

    # ── the red one ──
    await entry("cloudflare").get_by_role("button", name="Replace the key for Cloudflare now").click()
    await snap("red-open", full=True)
    await paste("cloudflare", CF)
    await tap_save("cloudflare")
    await says(entry("cloudflare"), "ok", "same value as before", "the same value again")
    bad(await entry("cloudflare").locator(".sec-chip").text_content() == "Change now", "the same value made it green")
    await paste("cloudflare", CF2)
    await tap_save("cloudflare")
    await says(entry("cloudflare"), "ok", "Works", "the new key")
    bad(await chip("cloudflare", "Safe"), "still red")
    await entry("cloudflare").get_by_role("button", name="Check that it's gone").click()
    await says(entry("cloudflare"), "bad", "still accepts the old key", "the old key")
    await snap("old-key-alive", full=True)
    Services.good.discard(CF)
    await entry("cloudflare").get_by_role("button", name="Check that it's gone").click()
    await says(entry("cloudflare"), "ok", "refuses the old key", "the dead old key")
    bad(await entry("cloudflare").get_by_text("The old key still has to go").count() == 0, "the matter isn't closed")
    await snap("old-key-gone")

    # ── a file with several fields ──
    await paste("sonarr", ARR2, "key")
    await tap_save("sonarr")
    await says(entry("sonarr"), "ok", "Works", "Sonarr")
    now = (secrets_dir / "sonarr-radarr.yaml").read_text()
    bad(f"api_key: {ARR2}  # old" in now and "keep-me-too" in now and now.startswith("# made up\n"), "the other fields weren't kept")
    await opened("wegmans")
    await snap("several-fields")

    # ── the connection goes while it is on its way ──
    await page.route("**/api/secrets/service/save", lambda r: r.abort())
    await paste("github", GH)
    await tap_save("github")
    await says(entry("github"), "bad", "The connection was lost before it arrived", "no connection")
    await snap("no-connection")
    await page.unroute("**/api/secrets/service/save")
    await entry("github").locator(".sec-value").fill("")

    # ── something else ──
    if not await page.locator("#secForm").is_visible():
        await page.locator("#secOtherBox > summary").click()
    await page.evaluate("t => navigator.clipboard.writeText(t)", PASTED)
    await page.fill("#secName", "weather station")
    await page.locator("#secOtherValue").get_by_role("button", name="Paste").click()
    await page.wait_for_timeout(300)
    await page.click("#secSave")
    await says(page.locator("#secOtherBox"), "ok", "Saved as weather-station", "something else")
    bad(await page.get_by_text("Not saved yet").count() == 0, "it still says not saved")
    bad((secrets_dir / "weather-station").read_text() == PASTED + "\n", "the pasted one isn't right")
    await snap("something-else")
    await page.evaluate("navigator.clipboard.writeText('')")
    row = page.locator("#secList li", has_text="weather-station")
    await row.get_by_role("button", name="Delete").click()
    await page.click("#secNo")
    bad((secrets_dir / "weather-station").exists(), "deleted after Cancel")
    await row.get_by_role("button", name="Delete").click()
    await page.click("#secYes")
    await says(page.locator("#secOtherBox"), "ok", "weather-station is deleted", "deleting")
    await page.locator("#secManagedBox > summary").click()
    bad("a2a-identity.token" in await page.locator("#secManaged").inner_text(), "what Alice manages isn't there")

    wide = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
    bad(wide <= 0, f"{wide}px too wide")
    small = await page.evaluate("""() => [...document.querySelectorAll('[data-panel=secrets] :is(button, summary, a)')]
        .filter(b => b.offsetParent && b.getBoundingClientRect().height < 44).map(b => b.textContent)""")
    bad(not small, f"small buttons {small}")
    stored = await page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}, history.state, location.href, document.cookie])")
    bad(not any(v in stored for v in VALUES), "a value in the browser's storage")

    # ── the script doesn't load ──
    await page.route(lambda u: "/secrets.js" in u, lambda r: r.abort())
    await page.reload()
    await open_tab(page, "secrets")
    await page.locator("#secLoad", has_text="didn't load completely").wait_for(timeout=10000)
    bad(not await page.locator("#secSave").is_visible(), "there is a Save button without a script behind it")
    await snap("script-missing")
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
    fake = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Services)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    async with async_playwright() as p:
        for label, phone, web_view in (("desktop", False, False), ("phone", True, False), ("app", True, True)):
            with tempfile.TemporaryDirectory(prefix="secrets-page-") as tmp:
                root = Path(tmp)
                Services.good = {GH, GH2, CF, CF2, ARR, ARR2}
                os.environ["ALICE_SECRET_SERVICES"] = str(catalogue(root, fake.server_port))
                (root / "bin").mkdir()
                ports = {"status": free_port(), "llama": free_port()}
                serve(fake_status_site([], []), ports["status"])
                serve(fake_llama(), ports["llama"])
                proc, base = start_console(root, "statussite", ports, root / "bin", {
                    "ALICE_SECRETS_DIR": str(root / "secrets")})
                seed(root, fake.server_port)
                base = base.replace("127.0.0.1", "localhost")
                try:
                    fails += await visit(p, base, root, out, label, phone, web_view)
                finally:
                    proc.kill()             # a stream of the chat would hold a gentler end up
                    proc.wait(10)
                kept = [f for f in places(root) if not f.startswith("secrets/")]
                if kept:
                    fails.append(f"{label}: a value is left in {kept}")
                told = len(list((root / "mind/inner/surface").glob("*.md")))
                if told != 8:
                    fails.append(f"{label}: Alice was told {told} times, not 8")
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
