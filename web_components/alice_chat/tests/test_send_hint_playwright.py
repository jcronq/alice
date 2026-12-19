"""Browser tests: the composer's "Enter to send" hint lives in a tooltip
on the Send button (desktop only), not inline in the composer row.

LOCAL fake backend only (``fake_backend.py``) — never a live console or a
live Alice. Desktop runs on Chromium; touch runs on Chromium device
emulation (iPhone / iPad: ``hover: none`` + ``pointer: coarse``) and, where
it can launch, WebKit with the same device profiles (iOS Safari's engine —
see PROJECT_PROFILE.md for the Playwright container).
"""

from __future__ import annotations

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402

HINT = "Enter to send · Shift+Enter for newline"


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


ENGINES = [b for b in ("chromium", "webkit") if _launchable(b)]
if not ENGINES:
    pytest.skip("no Playwright browser can launch here", allow_module_level=True)

TOUCH = [(e, d) for e in ENGINES for d in ("iPhone 15 Pro", "iPad Pro 11")]


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    app = fake_backend.make_app(tmp_path_factory.mktemp("store"), seed=10)
    url, stop = fake_backend.serve(app)
    yield url
    stop()


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


def _open(pw, backend, engine, device=None, theme="dark"):
    browser = getattr(pw, engine).launch()
    kw = pw.devices[device] if device else {"viewport": {"width": 1280, "height": 800}}
    ctx = browser.new_context(**kw)
    pg = ctx.new_page()
    pg.goto(f"{backend}/?theme={theme}")
    pg.wait_for_function("() => document.querySelector('#ac')?.shadowRoot"
                         "?.querySelectorAll('.chat-bubble').length >= 5")
    return browser, pg


def _hint(pg):
    return pg.evaluate(
        """() => { const r = document.querySelector('#ac').shadowRoot;
          const h = r.querySelector('.send-hint'); const cs = getComputedStyle(h);
          const b = r.querySelector('.btn-primary'); const row = r.querySelector('.composer-row');
          const comp = r.querySelector('.chat-composer').getBoundingClientRect();
          const hr = h.getBoundingClientRect(); const br = b.getBoundingClientRect();
          const ar = r.querySelector('[part=btn-attach]').getBoundingClientRect();
          const rr = row.getBoundingClientRect();
          return {shown: cs.display !== 'none' && cs.visibility === 'visible' && +cs.opacity > 0.9,
                  display: cs.display, text: h.textContent,
                  describedby: b.getAttribute('aria-describedby'),
                  row_text: row.innerText,
                  inline_hint: !!r.querySelector('.composer-hint'),
                  inside_composer: hr.left >= comp.left && hr.right <= comp.right
                                   && hr.top >= comp.top && hr.bottom <= comp.bottom,
                  above_send: hr.bottom <= br.top,
                  attach_left: ar.left - rr.left, send_right: rr.right - br.right,
                  bg: cs.backgroundColor, fg: cs.color}; }"""
    )


def test_no_inline_hint_in_composer_row(pw, backend):
    browser, pg = _open(pw, backend, ENGINES[0])
    try:
        st = _hint(pg)
        assert not st["inline_hint"]
        assert "Enter to send" not in st["row_text"]
        # Attach hugs the left edge, Send the right edge.
        assert st["attach_left"] < 4 and st["send_right"] < 4
    finally:
        browser.close()


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_desktop_hover_shows_tooltip_inside_composer(pw, backend, theme):
    if "chromium" not in ENGINES:
        pytest.skip("desktop profile runs on chromium")
    browser, pg = _open(pw, backend, "chromium", theme=theme)
    try:
        st = _hint(pg)
        assert not st["shown"]
        assert st["describedby"] == "ac-send-hint"
        assert st["text"] == HINT
        pg.locator("#ac").locator(".btn-primary").hover()
        pg.wait_for_timeout(500)
        st = _hint(pg)
        assert st["shown"] and st["inside_composer"] and st["above_send"]
        assert st["bg"] != st["fg"]
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(300)
        assert not _hint(pg)["shown"]
    finally:
        browser.close()


def test_desktop_keyboard_focus_shows_tooltip_and_escape_dismisses(pw, backend):
    if "chromium" not in ENGINES:
        pytest.skip("desktop profile runs on chromium")
    browser, pg = _open(pw, backend, "chromium")
    try:
        pg.locator("#ac").locator("textarea").focus()
        pg.keyboard.press("Tab")
        assert pg.evaluate("() => document.querySelector('#ac').shadowRoot.activeElement"
                           "?.classList.contains('btn-primary')")
        pg.wait_for_timeout(300)
        assert _hint(pg)["shown"]
        pg.keyboard.press("Escape")
        pg.wait_for_timeout(300)
        assert not _hint(pg)["shown"]
        # Leaving + re-focusing brings it back.
        pg.keyboard.press("Shift+Tab")
        pg.keyboard.press("Tab")
        pg.wait_for_timeout(300)
        assert _hint(pg)["shown"]
    finally:
        browser.close()


def test_mouse_click_on_send_does_not_pin_tooltip(pw, backend):
    if "chromium" not in ENGINES:
        pytest.skip("desktop profile runs on chromium")
    browser, pg = _open(pw, backend, "chromium")
    try:
        pg.locator("#ac").locator(".btn-primary").click()
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(300)
        assert not _hint(pg)["shown"]
    finally:
        browser.close()


@pytest.mark.parametrize("engine,device", TOUCH)
def test_touch_has_no_hint(pw, backend, engine, device):
    browser, pg = _open(pw, backend, engine, device)
    try:
        assert pg.evaluate("() => matchMedia('(pointer: coarse)').matches")
        btn = pg.locator("#ac").locator(".btn-primary")
        btn.focus()
        btn.hover()
        pg.wait_for_timeout(400)
        st = _hint(pg)
        assert st["display"] == "none" and not st["shown"]
        assert st["describedby"] is None
        assert "Enter to send" not in st["row_text"]
    finally:
        browser.close()


@pytest.mark.parametrize("engine,device", TOUCH)
def test_touch_enter_behaviour_unchanged(pw, backend, engine, device):
    """Pins today's touch behaviour: the keyboard's Enter/return key sends
    (same ``shouldSubmitOnKey`` path as desktop). Removing the hint must
    not change it."""
    browser, pg = _open(pw, backend, engine, device)
    try:
        ta = pg.locator("#ac").locator("textarea")
        n0 = pg.evaluate("() => document.querySelector('#ac').shadowRoot"
                         ".querySelectorAll('.chat-bubble.jason').length")
        ta.tap()
        pg.keyboard.type("hello from touch")
        pg.keyboard.press("Enter")
        pg.wait_for_function(
            "(n) => document.querySelector('#ac').shadowRoot"
            ".querySelectorAll('.chat-bubble.jason').length > n", arg=n0, timeout=5000)
        assert ta.input_value() == ""
    finally:
        browser.close()
