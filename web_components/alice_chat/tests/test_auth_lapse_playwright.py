"""Signed out ≠ silent failure (Jason, iPhone app away from home, 2026-12-21).

Away from home the console sits behind Cloudflare Access. When the Access
session lapsed, every POST /api/chat and /api/voice/transcribe was 302'd to
<team>.cloudflareaccess.com; the browser followed it cross-origin and the
request died as a bare "Load failed" — nothing reached the server, the
composer was cleared, and "Transcription failed: Load failed" looked like a
voice bug. He only recovered by reopening the app and signing in again.

Here, with a LOCAL fake backend that answers /api/* the same way (302 to an
unreachable cross-origin login page, or a plain 401 for an origin lapse):

* a typed send says "signed out", never reaches the server, and keeps the
  text; tapping "Signed out — tap to sign in" goes to sign in and the text
  is back in the box afterwards; Send then delivers it,
* a voice clip that can't be transcribed is kept across the sign-in and
  offered ("Unsent voice clip") — Send it transcribes + sends it,
* presence's lapse event (alice-console push.js) raises the banner before
  any send, and a good history fetch clears it.

Never touches a live console / Alice. ``ALICE_CHAT_ENGINE=webkit`` runs the
iPhone 13 WebKit profile (Playwright image); ``ALICE_CHAT_SHOTS=<dir>``
saves screenshots.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402

from web_components.alice_chat.mount import mount_alice_chat  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

ENGINE = os.environ.get("ALICE_CHAT_ENGINE", "chromium")
SHOTS = os.environ.get("ALICE_CHAT_SHOTS")
# What Cloudflare Access answers when its session has lapsed: a 302 to its
# login page on another origin (unreachable here, like a CORS-blocked one).
CF_LOGIN = "http://access-login.invalid/cdn-cgi/access/login/console.jcronq.com"

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<style>
  html, body { margin: 0; height: 100%; background: #0b0d12; color: #eee; font-family: system-ui; }
  alice-chat { height: 100%; display: block; }
</style></head><body>
  <alice-chat endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream"
    voice-url="/api/voice" signin-url="/test/signin"
    channel="console" instance-id="auth-lapse-fake" poll-ms="60000"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1e6) % 10**6:06d}Z"


class World:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        t = time.time() - 120
        self.rows = [
            {"id": "j1", "from": "jason", "at": _iso(t), "text": "earlier", "client_id": "c-j1"},
            {"id": "a1", "from": "alice", "at": _iso(t + 5), "text": "Earlier reply."},
        ]
        self.lapse: str | None = None  # None | "cf" | "origin"
        self.posts: list[dict] = []
        self.transcribes = 0
        self.signins = 0


WORLD = World()


def make_app(world: World) -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)

    @app.middleware("http")
    async def gate(request: Request, call_next):
        if request.url.path.startswith("/api/") and world.lapse == "cf":
            return RedirectResponse(CF_LOGIN, status_code=302)
        if request.url.path.startswith("/api/") and world.lapse == "origin":
            return JSONResponse({"detail": "no session"}, status_code=401)
        return await call_next(request)

    @app.get("/")
    async def index():
        return HTMLResponse(PAGE, headers={"Cache-Control": "no-cache"})

    @app.get("/test/signin")
    async def signin():
        world.signins += 1
        world.lapse = None
        return RedirectResponse("/", status_code=302)

    @app.get("/api/chat")
    async def history():
        return {"messages": world.rows}

    @app.get("/api/chat/stream")
    async def stream():
        return Response(status_code=204)

    @app.post("/api/voice/transcribe")
    async def transcribe():
        world.transcribes += 1
        return {"text": "hello from the saved clip", "ms": 12, "clip_id": None}

    @app.post("/api/chat")
    async def send(request: Request):
        body = await request.json()
        world.posts.append(body)
        row = {"id": uuid.uuid4().hex, "from": "jason", "at": _iso(time.time()),
               "text": body.get("text", ""), "client_id": body.get("client_id")}
        world.rows.append(row)
        return JSONResponse({"ok": True, "user": row})

    return app


def _launchable() -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, ENGINE).launch().close()
        return True
    except Exception:
        return False


if not _launchable():
    pytest.skip(f"{ENGINE} can't launch here", allow_module_level=True)


@pytest.fixture(scope="module")
def base():
    url, stop = fake_backend.serve(make_app(WORLD))
    yield url
    stop()


def _profile(p):
    if ENGINE == "webkit":
        return dict(p.devices["iPhone 13"])
    return dict(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                device_scale_factor=3)


def _open(p, base):
    WORLD.reset()
    browser = getattr(p, ENGINE).launch()
    ctx = browser.new_context(**_profile(p))
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(base + "/")
    pg.locator("alice-chat .chat-bubble", has_text="Earlier reply.").wait_for()
    return browser, pg


def _shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{ENGINE}-{name}.png"), full_page=True)


def _send_typed(pg, text):
    ta = pg.locator("alice-chat textarea")
    ta.fill(text)
    pg.locator("alice-chat .send-wrap .btn-primary").click()


@pytest.mark.parametrize("lapse", ["cf", "origin"])
def test_typed_send_while_signed_out_keeps_text_and_signs_in(base, lapse):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base)
        WORLD.lapse = lapse
        _send_typed(pg, "did this go through?")
        banner = pg.locator("alice-chat .signin-banner")
        banner.wait_for(state="visible", timeout=10000)
        assert "Signed out" in banner.inner_text()
        # Nothing reached the server, the text is still in the box, and the
        # bubble says why instead of a bare "Not sent".
        assert WORLD.posts == []
        assert pg.locator("alice-chat textarea").input_value() == "did this go through?"
        failed = pg.locator("alice-chat .chat-bubble.failed .send-failed")
        failed.wait_for()
        assert "signed out" in failed.inner_text()
        _shot(pg, f"{lapse}-signed-out")

        # Tap → sign in (full navigation) → back with the text restored.
        banner.click()
        pg.wait_for_function("() => document.readyState === 'complete'")
        pg.locator("alice-chat .chat-bubble", has_text="Earlier reply.").wait_for()
        assert WORLD.signins == 1
        pg.wait_for_function(
            "() => document.querySelector('alice-chat').shadowRoot"
            ".querySelector('textarea').value === 'did this go through?'", timeout=5000)
        assert pg.locator("alice-chat .signin-banner").is_hidden()
        assert "unsent message is back" in pg.locator("alice-chat .composer-error").inner_text()
        _shot(pg, f"{lapse}-restored")

        pg.locator("alice-chat .send-wrap .btn-primary").click()
        pg.wait_for_function("() => true")
        for _ in range(50):
            if WORLD.posts:
                break
            time.sleep(0.1)
        assert [b["text"] for b in WORLD.posts] == ["did this go through?"]
        # The parked copy is spent: a later reload doesn't bring it back.
        pg.wait_for_function("() => !localStorage.getItem('alice-chat:unsent:console')", timeout=5000)
        assert not pg.errors, pg.errors
        browser.close()


def test_voice_clip_while_signed_out_is_kept_and_offered(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base)
        WORLD.lapse = "cf"
        # A finished 1.5 s push-to-talk clip (mic capture itself is out of scope).
        pg.evaluate("""() => {
          const el = document.querySelector('alice-chat');
          const pcm = new Float32Array(24000);
          for (let i = 0; i < pcm.length; i++) pcm[i] = 0.2 * Math.sin(i / 8);
          return el._sendClip(pcm, 16000);
        }""")
        pg.locator("alice-chat .signin-banner").wait_for(state="visible")
        assert "voice clip is saved" in pg.locator("alice-chat .composer-error").inner_text()
        assert WORLD.transcribes == 0 and WORLD.posts == []

        pg.locator("alice-chat .signin-banner").click()
        offer = pg.locator("alice-chat .unsent-clip")
        offer.wait_for(state="visible", timeout=10000)
        assert "Unsent voice clip (2s)" in offer.inner_text()
        _shot(pg, "clip-offered")
        offer.locator(".unsent-clip-send").click()
        for _ in range(50):
            if WORLD.posts:
                break
            time.sleep(0.1)
        assert WORLD.transcribes == 1
        assert [(b["text"], b.get("input")) for b in WORLD.posts] == [("hello from the saved clip", "voice")]
        assert offer.is_hidden()
        # Offered once: a reload doesn't offer it again.
        pg.reload()
        pg.locator("alice-chat .chat-bubble", has_text="Earlier reply.").wait_for()
        time.sleep(0.5)
        assert pg.locator("alice-chat .unsent-clip").is_hidden()
        assert not pg.errors, pg.errors
        browser.close()


def test_presence_lapse_raises_banner_and_history_clears_it(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base)
        WORLD.lapse = "cf"
        # alice-console push.js fires this when a presence beat is redirected.
        pg.evaluate("() => window.dispatchEvent(new CustomEvent('alice-auth-lapsed'))")
        banner = pg.locator("alice-chat .signin-banner")
        banner.wait_for(state="visible")
        # Same check push.js makes: a manual-redirect POST sees the lapse.
        kind = pg.evaluate("""() => fetch('/api/push/presence', {method: 'POST', keepalive: true,
            redirect: 'manual', credentials: 'same-origin'}).then(r => r.type + ':' + r.status)""")
        assert kind.startswith("opaqueredirect"), kind
        # Signed back in elsewhere (another tab): the next good fetch clears it.
        WORLD.lapse = None
        pg.evaluate("() => document.querySelector('alice-chat').refresh()")
        banner.wait_for(state="hidden")
        assert not pg.errors, pg.errors
        browser.close()
