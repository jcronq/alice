"""Unit tests: fit-viewport manager against a FAKE ``window.visualViewport``.

Jason (2026-12-19, real iPhone): after the keyboard closes the chat stays
"hanging at the top half of the screen". Root cause: ``_fitMeasure`` copied
``visualViewport.height`` / ``offsetTop`` into ``--ac-vvh`` / ``--ac-vv-top``
even with no keyboard. On iOS ``focusout`` (and the first vv ``resize``)
fire while the keyboard is still animating closed — vv is still shrunk and
offset — and the settled event often never comes, so the page froze at the
keyboard-up box.

Real browsers can't reproduce iOS's stale-viewport sequence, so this pins
``window.visualViewport`` to a scriptable fake (an EventTarget with writable
height / offsetTop / scale) before the component loads, and drives the exact
iOS event order: focus → keyboard up → focusout with vv STILL shrunk and no
further events. LOCAL fake backend only; runs on whichever Playwright
browser can launch (Chromium here, WebKit too in the Playwright container).
"""

from __future__ import annotations

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from fastapi.responses import HTMLResponse  # noqa: E402

from web_components.alice_chat.tests import fake_backend  # noqa: E402

W, H, KB = 393, 852, 336  # iPhone 15 Pro CSS px; typical iOS keyboard

FAKE_VV = """
(() => {
  const vv = new EventTarget();
  Object.assign(vv, {width: %(w)d, height: %(h)d, offsetTop: 0, offsetLeft: 0,
                     pageTop: 0, pageLeft: 0, scale: 1});
  Object.defineProperty(window, "visualViewport", {value: vv, configurable: true});
  // Set fields WITHOUT firing anything — iOS's "no settled event" case.
  window.__vvSet = (o) => Object.assign(vv, o);
  window.__vvFire = (o) => { Object.assign(vv, o || {}); vv.dispatchEvent(new Event("resize")); };
})();
""" % {"w": W, "h": H}

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  html, body { margin: 0; height: 100%; }
  html.ac-fit-viewport, html.ac-fit-viewport body { overflow: hidden; }
  html.ac-fit-viewport body { position: fixed; left: 0; right: 0;
    top: var(--ac-vv-top, 0px); height: var(--ac-vvh, 100dvh);
    display: flex; flex-direction: column; }
  alice-chat { flex: 1; min-height: 0; }
</style></head><body>
  <alice-chat fit-viewport endpoint="/api/chat" history="/api/chat"
    stream="/api/chat/stream" instance-id="fit-fake" poll-ms="60000"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

STATE = """() => {
  const r = document.documentElement, cs = r.style, b = document.body.getBoundingClientRect();
  return {vvh: cs.getPropertyValue("--ac-vvh"), top: cs.getPropertyValue("--ac-vv-top"),
          fit: r.classList.contains("ac-fit-viewport"),
          kb: r.classList.contains("ac-keyboard-open"),
          bodyTop: b.top, bodyH: b.height};
}"""


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


BROWSERS = [b for b in ("chromium", "webkit") if _launchable(b)]
if not BROWSERS:
    pytest.skip("no Playwright browser can launch here", allow_module_level=True)


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    app = fake_backend.make_app(tmp_path_factory.mktemp("fitvv"), seed=30)

    @app.get("/fit")
    async def fit_page():
        return HTMLResponse(PAGE)

    base, stop = fake_backend.serve(app)
    yield base + "/fit"
    stop()


@pytest.fixture(params=BROWSERS)
def page(request, url):
    with sync_api.sync_playwright() as p:
        browser = getattr(p, request.param).launch()
        ctx = browser.new_context(viewport={"width": W, "height": H})
        pg = ctx.new_page()
        pg.add_init_script(FAKE_VV)
        pg.goto(url)
        pg.wait_for_function("document.documentElement.classList.contains('ac-fit-viewport')")
        pg.locator("alice-chat textarea").wait_for()
        yield pg
        ctx.close()
        browser.close()


def _state(pg):
    return pg.evaluate(STATE)


def _keyboard_up(pg):
    pg.locator("alice-chat textarea").focus()
    # iOS: layout viewport (innerHeight) unchanged, visual viewport shrinks
    # and scrolls down to reveal the field.
    pg.evaluate(f"__vvFire({{height: {H - KB}, offsetTop: 120}})")
    pg.wait_for_timeout(50)
    s = _state(pg)
    assert s["kb"], s
    assert s["vvh"] == f"{H - KB}px" and s["top"] == "120px", s


def test_focusout_with_stale_vv_restores_full_height(page):
    """The reported bug: keyboard closes, vv is still the shrunk keyboard-up
    box at focusout, and no settled resize ever fires."""
    _keyboard_up(page)
    page.locator("alice-chat textarea").blur()  # vv deliberately NOT updated
    page.wait_for_timeout(50)
    s = _state(page)
    assert not s["kb"], s
    assert s["vvh"] == f"{H}px" and s["top"] == "0px", s
    assert s["bodyTop"] == 0 and s["bodyH"] == H, s


def test_mid_animation_resize_then_silence_restores(page):
    """vv resize fires once mid-close (half-height, still offset) after
    focusout, then nothing — the layout must still end at full height."""
    _keyboard_up(page)
    page.locator("alice-chat textarea").blur()
    page.evaluate(f"__vvFire({{height: {H - KB // 2}, offsetTop: 60}})")
    page.wait_for_timeout(800)  # past the whole settle series
    s = _state(page)
    assert not s["kb"] and s["vvh"] == f"{H}px" and s["top"] == "0px", s


def test_keyboard_up_settles_without_final_event(page):
    """Opening: the first vv resize reports a part-open keyboard, the final
    size lands silently. The settle re-measures must pick it up."""
    page.locator("alice-chat textarea").focus()
    page.evaluate(f"__vvFire({{height: {H - 150}, offsetTop: 0}})")
    page.wait_for_timeout(60)  # let the first measure + ResizeObserver echo pass
    page.evaluate(f"__vvSet({{height: {H - KB}, offsetTop: 120}})")  # no event
    page.wait_for_timeout(800)
    s = _state(page)
    assert s["kb"] and s["vvh"] == f"{H - KB}px" and s["top"] == "120px", s


def test_pinch_zoom_keeps_layout_but_keyboard_close_still_restores(page):
    # Zoomed with no keyboard: vv is a magnifier — layout must not change.
    page.evaluate("__vvFire({height: 400, offsetTop: 200, scale: 2})")
    page.wait_for_timeout(50)
    s = _state(page)
    assert s["vvh"] == f"{H}px" and s["top"] == "0px", s
    page.evaluate(f"__vvFire({{height: {H}, offsetTop: 0, scale: 1}})")
    # Keyboard up, then the user pinch-zooms and dismisses the keyboard.
    _keyboard_up(page)
    page.evaluate("__vvSet({height: 250, offsetTop: 300, scale: 2})")
    page.locator("alice-chat textarea").blur()
    page.wait_for_timeout(50)
    s = _state(page)
    assert not s["kb"] and s["vvh"] == f"{H}px" and s["top"] == "0px", s


def test_android_resizes_content_still_detects_keyboard(page):
    """Android resizes-content: innerHeight AND vv shrink together; the
    remembered full height still flags the keyboard, and closing restores."""
    page.locator("alice-chat textarea").focus()
    page.set_viewport_size({"width": W, "height": H - KB})
    page.evaluate(f"__vvFire({{height: {H - KB}, offsetTop: 0}})")
    page.wait_for_timeout(50)
    s = _state(page)
    assert s["kb"] and s["vvh"] == f"{H - KB}px", s
    page.locator("alice-chat textarea").blur()
    page.set_viewport_size({"width": W, "height": H})
    page.evaluate(f"__vvFire({{height: {H}, offsetTop: 0}})")
    page.wait_for_timeout(50)
    s = _state(page)
    assert not s["kb"] and s["vvh"] == f"{H}px" and s["top"] == "0px", s
