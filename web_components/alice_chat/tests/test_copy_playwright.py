"""Copy in the message menu, on an iPhone-sized touch screen (390x844):
long-press a bubble → the sheet's FIRST action is Copy → tap it → the
clipboard holds the bubble's rendered plain text → a "Copied" toast.

Each browser runs on two origins: secure (127.0.0.1 → navigator.clipboard)
and a plain-http LAN-style hostname (not a secure context → no
navigator.clipboard → the hidden-textarea + execCommand fallback the LAN
status site needs). Read-back: Chromium reads the clipboard from a secure
page in the same browser; WebKit (iPhone profile) pastes into the composer.
LOCAL fake backend only.

WebKit needs the Playwright image (see PROJECT_PROFILE.md) plus
``--add-host chat.lan.test:127.0.0.1`` for the plain-http case; it skips
where it can't launch / resolve.
"""

from __future__ import annotations

import os
import socket
import tempfile
import uuid
from pathlib import Path

import pytest

from . import fake_backend

LAN_HOST = "chat.lan.test"


@pytest.fixture(scope="module")
def server():
    app = fake_backend.make_app(Path(tempfile.mkdtemp()), seed=4)
    url, stop = fake_backend.serve(app)
    yield url
    stop()


def _long_press(pg, cdp, sel):
    if cdp is None:      # WebKit: no CDP; drive the component's pointer path
        el = pg.locator(sel)
        el.dispatch_event("pointerdown", {"pointerType": "touch", "button": 0, "bubbles": True,
                                          "clientX": 60, "clientY": 60})
        pg.wait_for_timeout(800)
        el.dispatch_event("pointerup", {"pointerType": "touch", "bubbles": True})
        pg.wait_for_timeout(500)      # past the post-long-press ghost-click guard
        return
    box = pg.locator(sel).bounding_box()
    pt = [{"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}]
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt})
    pg.wait_for_timeout(800)            # > LONG_PRESS_MS
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


@pytest.mark.parametrize("origin", ["secure", "plain-http"])
@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_long_press_copy(server, engine, origin):
    sync_api = pytest.importorskip("playwright.sync_api")
    port = server.rsplit(":", 1)[1]
    if origin == "plain-http" and engine == "webkit":
        try:
            socket.gethostbyname(LAN_HOST)
        except OSError:
            pytest.skip(f"{LAN_HOST} doesn't resolve (run with --add-host {LAN_HOST}:127.0.0.1)")
    page_url = server if origin == "secure" else f"http://{LAN_HOST}:{port}"
    tag = uuid.uuid4().hex[:6]
    text = f"Wifi password: **hunter2-{tag}!**\n\n```\nssh cronqj@{tag}\n```"
    expect = f"Wifi password: hunter2-{tag}!\n\nssh cronqj@{tag}"
    with sync_api.sync_playwright() as p:
        try:
            if engine == "chromium":
                b = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage",
                                            f"--host-resolver-rules=MAP {LAN_HOST} 127.0.0.1"])
            else:
                b = p.webkit.launch()
        except Exception as e:  # pragma: no cover
            pytest.skip(f"{engine} unavailable: {e}")
        if engine == "chromium":
            ctx = b.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                                device_scale_factor=3)
            ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=server)
        else:
            ctx = b.new_context(**{**p.devices["iPhone 13"], "viewport": {"width": 390, "height": 844}})
        pg = ctx.new_page()
        pg.goto(f"{page_url}/")
        pg.wait_for_function("() => document.querySelector('#ac')?._marked", timeout=10000)
        info = pg.evaluate("""(text) => {
          const ac = document.querySelector('#ac');
          ac._renderRow({from: 'alice', at: new Date().toISOString(), id: 'copy-1', text});
          const el = [...ac.shadowRoot.querySelectorAll('.chat-bubble.alice')].find(e => e._row && e._row.id === 'copy-1');
          el.scrollIntoView({block: 'center'});
          el.dataset.testid = 'copy-target';
          return {secure: window.isSecureContext, api: !!(navigator.clipboard && navigator.clipboard.writeText)};
        }""", text)
        assert info["secure"] is (origin == "secure")
        if origin == "plain-http":
            assert not info["api"]      # the fallback path is the only way
        cdp = ctx.new_cdp_session(pg) if engine == "chromium" else None
        bubble = "alice-chat .chat-bubble[data-testid=copy-target] .body"
        sheet = pg.locator("alice-chat .msg-sheet")
        toast = pg.locator("alice-chat .copy-toast")

        def read_clipboard():
            if engine == "chromium":
                reader = pg if origin == "secure" else ctx.new_page()
                if reader is not pg:
                    reader.goto(f"{server}/")
                got = reader.evaluate("() => navigator.clipboard.readText()")
                if reader is not pg:
                    reader.close()
                return got
            ta = pg.locator("alice-chat textarea").first
            ta.fill("")
            ta.focus()
            pg.keyboard.press("Control+v")
            pg.wait_for_timeout(300)
            got = ta.input_value()
            ta.fill("")
            return got

        _long_press(pg, cdp, bubble)
        sheet.wait_for(state="visible", timeout=3000)
        actions = pg.locator("alice-chat .sheet-body .sheet-btn").evaluate_all(
            "els => els.map(e => e.dataset.action)")
        assert actions[0] == "copy", actions
        assert "copy-code" in actions                   # one code block → Copy code
        shots = os.environ.get("ALICE_CHAT_SHOTS")
        if shots:
            pg.screenshot(path=f"{shots}/copy-sheet-{engine}-{origin}.png")
        pg.locator("alice-chat .sheet-btn[data-action=copy]").tap()
        toast.wait_for(state="visible", timeout=3000)
        assert toast.inner_text() == "Copied"
        assert pg.locator("alice-chat .msg-sheet-backdrop").is_hidden()
        if shots:
            pg.screenshot(path=f"{shots}/copy-toast-{engine}-{origin}.png")
        assert read_clipboard() == expect

        # Copy code: just the block.
        _long_press(pg, cdp, bubble)
        sheet.wait_for(state="visible", timeout=3000)
        pg.locator("alice-chat .sheet-btn[data-action=copy-code]").tap()
        toast.wait_for(state="visible", timeout=3000)
        assert read_clipboard() == f"ssh cronqj@{tag}"
        b.close()
