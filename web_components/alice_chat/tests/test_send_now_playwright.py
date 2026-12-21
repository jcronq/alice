"""Send now on a queued message + the touch composer's typing collapse
(Jason 2026-12-21).

* A queued bubble shows visible "⚡ Send now" and "✎ Edit" buttons (no
  long-press needed). Tapping Send now POSTs ``{target}`` to
  ``send-now-url``, the tag reads "Sending now…", the button disables, and
  the bubble turns normal in place once the backend clears ``queued``.
  A 409 (already delivered) and an error (retry stays possible) are handled.
* Typing on a phone (iPhone 13, 390x844 touch): with the box focused only
  the textarea and an inline Send remain — attach, the voice toolbar and
  "Alice is speaking…" hide; blur with an empty box brings them back.
  Desktop (fine pointer) never collapses.

LOCAL fake backend only (in-process FastAPI) — never a live console, the
live status site or Alice. ``ALICE_CHAT_SHOTS=<dir>`` saves screenshots.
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
from fastapi.responses import HTMLResponse, JSONResponse, Response  # noqa: E402

from web_components.alice_chat.mount import mount_alice_chat  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<style>
  html, body { margin: 0; height: 100%%; background: #0b0d12; color: #eee; font-family: system-ui; }
  alice-chat { height: 100%%; display: block; }
</style></head><body>
  <alice-chat endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream"
    mutate-url="/api/chat/mutate" cancel-url="/api/chat/cancel-queued" %(voice)s
    channel="console" instance-id="send-now-fake" poll-ms="%(poll)s"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

SHOTS = os.environ.get("ALICE_CHAT_SHOTS")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1e6) % 10**6:06d}Z"


class World:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        t = time.time() - 120
        self.rows = [
            {"id": "j1", "from": "jason", "at": _iso(t), "text": "can you make the style bubble into a dynamic tab",
             "client_id": "c-j1"},
            {"id": "a1", "from": "alice", "at": _iso(t + 5), "text": "On it — making the style bubble a tab."},
            {"id": "j2", "from": "jason", "at": _iso(t + 20), "text": "bible", "client_id": "c-j2",
             "queued": True},
        ]
        self.mode = "ok"  # ok | delivered | error
        self.calls: list[dict] = []
        self.poll = 60000
        self.voice = False


WORLD = World()


def make_app(world: World) -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)

    @app.get("/")
    async def index():
        voice = 'voice-url="/api/voice"' if world.voice else ""
        return HTMLResponse(PAGE % {"voice": voice, "poll": world.poll})

    @app.get("/api/chat")
    async def history():
        return {"messages": world.rows}

    @app.get("/api/chat/stream")
    async def stream():
        return Response(status_code=204)

    @app.api_route("/api/voice/{rest:path}", methods=["GET", "POST"])
    async def voice(rest: str):
        return JSONResponse({}, status_code=404)

    @app.post("/api/chat")
    async def send(request: Request):
        body = await request.json()
        row = {"id": uuid.uuid4().hex, "from": "jason", "at": _iso(time.time()),
               "text": body.get("text", ""), "client_id": body.get("client_id"), "queued": True}
        world.rows.append(row)
        return JSONResponse({"ok": True, "accepted": True, "user": row}, status_code=202)

    @app.post("/api/chat/send-now")
    async def send_now(request: Request):
        body = await request.json()
        world.calls.append(body)
        if world.mode == "delivered":
            return JSONResponse({"detail": "Already delivered to Alice", "delivered": True}, status_code=409)
        if world.mode == "error":
            return JSONResponse({"detail": "status-site down"}, status_code=502)
        return JSONResponse({"ok": True, "requested": True}, status_code=202)

    return app


def _launchable() -> bool:
    try:
        with sync_api.sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:
        return False


if not _launchable():
    pytest.skip("Chromium can't launch here", allow_module_level=True)


@pytest.fixture(scope="module")
def base():
    url, stop = fake_backend.serve(make_app(WORLD))
    yield url
    stop()


IPHONE13 = dict(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                device_scale_factor=3)
DESKTOP = dict(viewport={"width": 1440, "height": 900})


def _open(p, base, profile, *, voice=False, poll=60000):
    WORLD.reset()
    WORLD.voice = voice
    WORLD.poll = poll
    browser = p.chromium.launch()
    ctx = browser.new_context(**profile)
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(base + "/")
    pg.locator("alice-chat .chat-bubble").nth(2).wait_for()
    return browser, pg


def _shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _queued(pg):
    return pg.locator("alice-chat .chat-bubble.queued", has_text="bible").first


@pytest.mark.parametrize("profile", ["phone", "desktop"])
def test_send_now_visible_and_requests_injection(base, profile):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base, IPHONE13 if profile == "phone" else DESKTOP, poll=400)
        b = _queued(pg)
        btn = b.locator(".send-now-btn")
        edit = b.locator(".queued-edit-btn")
        assert btn.is_visible() and edit.is_visible()
        assert btn.inner_text() == "⚡ Send now"
        box = btn.bounding_box()
        assert box["height"] >= 40, box  # thumb-sized on a phone
        # Inside the viewport, not clipped by the bubble.
        assert 0 <= box["x"] and box["x"] + box["width"] <= pg.viewport_size["width"]
        _shot(pg, f"{profile}-queued")
        if profile == "phone":
            btn.tap()
        else:
            btn.click()
        pg.wait_for_function(
            "() => document.querySelector('alice-chat').shadowRoot"
            ".querySelector('.chat-bubble.sending-now .send-now-btn')?.disabled === true")
        assert "Sending now" in b.locator(".queued-tag").inner_text()
        (call,) = WORLD.calls
        assert call["target"]["id"] == "j2" and call["target"]["client_id"] == "c-j2"
        _shot(pg, f"{profile}-sending-now")
        # A second tap is a no-op.
        btn.click(force=True)
        assert len(WORLD.calls) == 1
        # Alice reads it (backend clears queued): the bubble turns normal in place.
        WORLD.rows[2].pop("queued")
        pg.locator("alice-chat .chat-bubble.queued").wait_for(state="detached", timeout=5000)
        bubble = pg.locator("alice-chat .chat-bubble", has_text="bible")
        assert bubble.count() == 1
        assert bubble.locator(".send-now-btn").count() == 0
        assert not pg.errors, pg.errors
        browser.close()


def test_send_now_delivered_and_error(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base, IPHONE13)
        WORLD.mode = "error"
        btn = _queued(pg).locator(".send-now-btn")
        btn.tap()
        note = _queued(pg).locator(".send-now-note")
        note.wait_for()
        assert "status-site down" in note.inner_text()
        assert btn.is_enabled()  # retry allowed
        WORLD.mode = "delivered"
        btn.tap()
        note.wait_for(state="detached")
        assert len(WORLD.calls) == 2
        assert not pg.errors, pg.errors
        browser.close()


def test_send_now_in_message_menu(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base, DESKTOP)
        b = _queued(pg)
        b.hover()
        b.locator(".msg-actions-btn").click()
        item = pg.locator("alice-chat .sheet-btn[data-action='send-now']")
        item.wait_for()
        item.click()
        pg.wait_for_function("() => document.querySelector('alice-chat').shadowRoot"
                             ".querySelector('.chat-bubble.sending-now') !== null")
        assert len(WORLD.calls) == 1
        browser.close()


def _composer_state(pg):
    return pg.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const vis = (sel) => { const e = r.querySelector(sel); if (!e) return false;
        const s = getComputedStyle(e); const b = e.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden' && b.width > 0 && b.height > 0; };
      const ta = r.querySelector('textarea').getBoundingClientRect();
      const send = r.querySelector('[part=btn-send]').getBoundingClientRect();
      return {typing: r.querySelector('form').classList.contains('typing'),
              attach: vis('.btn-attach'), voice: vis('.voice-ctl'), mic: vis('.voice-btn.mic'),
              status: vis('.voice-status'), send: vis('[part=btn-send]'),
              inline: Math.abs((ta.top + ta.bottom) / 2 - (send.top + send.bottom) / 2) < ta.height
                      && send.left >= ta.right - 1,
              composerH: r.querySelector('form').getBoundingClientRect().height};
    }""")


def test_typing_collapses_composer_on_iphone(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base, IPHONE13, voice=True)
        pg.evaluate("""() => { const el = document.querySelector('alice-chat');
          el.shadowRoot.querySelector('.voice-status').textContent = 'Alice is speaking…';
          el.shadowRoot.querySelector('.voice-btn.stop').hidden = false; }""")
        before = _composer_state(pg)
        assert before["typing"] is False
        assert before["attach"] and before["voice"] and before["mic"] and before["status"]
        _shot(pg, "iphone13-composer-idle")
        ta = pg.locator("alice-chat textarea")
        ta.tap()
        st = _composer_state(pg)
        assert st["typing"] is True
        assert not st["attach"] and not st["voice"] and not st["mic"] and not st["status"]
        assert st["send"] and st["inline"], st
        assert st["composerH"] < before["composerH"], (st, before)
        ta.type("fix the bible tab")
        _shot(pg, "iphone13-composer-typing")
        # Hidden, not dropped: the speaking status / stop are still there.
        assert pg.evaluate("""() => { const r = document.querySelector('alice-chat').shadowRoot;
          return r.querySelector('.voice-status').textContent === 'Alice is speaking…'
                 && r.querySelector('.voice-btn.stop').hidden === false; }""")
        # Blur with text: stays compact. Blur empty: everything back.
        pg.evaluate("() => document.querySelector('alice-chat').shadowRoot.querySelector('textarea').blur()")
        pg.wait_for_timeout(500)
        assert _composer_state(pg)["typing"] is True
        ta.fill("")
        pg.evaluate("() => document.querySelector('alice-chat').shadowRoot.querySelector('textarea').blur()")
        pg.wait_for_timeout(500)
        back = _composer_state(pg)
        assert back["typing"] is False and back["attach"] and back["voice"] and back["status"]
        assert not pg.errors, pg.errors
        browser.close()


def test_desktop_never_collapses(base):
    with sync_api.sync_playwright() as p:
        browser, pg = _open(p, base, DESKTOP, voice=True)
        ta = pg.locator("alice-chat textarea")
        ta.click()
        ta.type("hello")
        st = _composer_state(pg)
        assert st["typing"] is False and st["attach"] and st["voice"]
        browser.close()
