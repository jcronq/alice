"""Browser tests: app-like fixed chat layout (``<alice-chat fit-viewport>``).

Jason (2026-12-19): on the phone the chat page must not scroll as a whole
— header + tabs pinned on top, composer pinned at the bottom, only the
message list scrolls. Covers both hosts that mount the component:

* alice-console Chat tab — the REAL ``apps/alice-console/frontend`` files
  served next to ``fake_backend`` chat routes (no console backend, no
  live Alice).
* status-site ``#chat`` — the REAL status-site server on a temp status dir.

Every check runs on Chromium (desktop) and WebKit with iPhone 15 / iPad
Pro 11 / desktop profiles. WebKit needs the Playwright container — see
web_components/alice_chat/PROJECT_PROFILE.md. LOCAL fakes only.

Set ``ALICE_CHAT_SHOTS=<dir>`` to save viewport + full-page screenshots
(light + dark) of every host × profile, plus the keyboard-open state.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from fastapi.responses import FileResponse, JSONResponse  # noqa: E402

from tests import esm_sh  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
CONSOLE_FE = REPO / "apps/alice-console/frontend"
SHOTS = os.environ.get("ALICE_CHAT_SHOTS")
KEY = "layout-key"
KEYBOARD_PX = 300  # simulated on-screen keyboard height


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


HAVE = {b: _launchable(b) for b in ("chromium", "webkit")}
if not any(HAVE.values()):
    pytest.skip("no Playwright browser can launch here", allow_module_level=True)

# (id, browser, device profile or None for a plain desktop viewport)
PROFILES = [
    ("desktop-chromium", "chromium", None),
    ("iphone", "webkit", "iPhone 15 Pro"),
    ("ipad", "webkit", "iPad Pro 11"),
    ("desktop-webkit", "webkit", None),
]
PROFILES = [p for p in PROFILES if HAVE[p[1]]]


# ── hosts ────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def console_url(tmp_path_factory):
    """Real console frontend + fake chat backend on one local port."""
    app = fake_backend.make_app(tmp_path_factory.mktemp("console"), seed=60)
    statics = [p.name for p in CONSOLE_FE.iterdir() if p.suffix in (".css", ".js")]

    @app.get("/console")
    async def console_index():
        return FileResponse(CONSOLE_FE / "index.html")

    for name in statics:
        app.add_api_route(f"/{name}", (lambda n=name: FileResponse(CONSOLE_FE / n)),
                          methods=["GET"])

    @app.get("/api/me")
    async def me():
        return JSONResponse({"username": "jason", "instance": "production", "role": "owner"})

    url, stop = fake_backend.serve(app)
    yield url + "/console"
    stop()


@pytest.fixture(scope="module")
def status_url(tmp_path_factory):
    """Real status-site server on a temp status dir (no live Alice)."""
    from status_site._sse import SectionBroadcaster
    from status_site.server import Config, make_server, section_renderers

    tmp = tmp_path_factory.mktemp("status")
    status = tmp / "status"
    (status / "threads").mkdir(parents=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    rows = []
    for i in range(60):
        who = "jason" if i % 3 == 0 else "alice"
        rows.append({"from": who, "at": f"2026-12-19T08:{i // 60:02d}:{i % 60:02d}-0500",
                     "text": f"message {i}: " + ("lorem ipsum dolor sit amet " * (1 + i % 4))})
    (status / ".chat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    cfg = Config(status_dir=status, surface_dir=tmp / "surface", upload_dir=tmp / "up",
                 key=KEY, port=0, host="127.0.0.1", sse_tick_seconds=0.5)
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.5)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    cfg.broadcaster.stop.set()
    srv.shutdown()
    srv.server_close()


HOSTS = {
    # name: (url fixture, header selector, url suffix per theme)
    "console": ("console_url", ".app-header", lambda base, theme: f"{base}#chat"),
    "status": ("status_url", "header.app-bar",
               lambda base, theme: f"{base}/?k={KEY}&theme={theme}#chat"),
}


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


def _context(pw, browser_name, device, scheme):
    browser = getattr(pw, browser_name).launch()
    if device:
        opts = dict(pw.devices[device])
    else:
        opts = {"viewport": {"width": 1280, "height": 800}}
    ctx = browser.new_context(color_scheme=scheme, **opts)
    esm_sh.serve(ctx)
    return browser, ctx


def _open(request, pw, host, profile, theme="dark"):
    fixture, header_sel, mk = HOSTS[host]
    base = request.getfixturevalue(fixture)
    pid, bname, device = profile
    browser, ctx = _context(pw, bname, device, theme)
    pg = ctx.new_page()
    try:
        pg.goto(mk(base, theme), wait_until="domcontentloaded")
        pg.wait_for_function(
            "() => { const r = document.querySelector('alice-chat')?.shadowRoot;"
            " return r && r.querySelectorAll('.chat-bubble').length >= 20 }",
            timeout=20000)
    except Exception:
        ctx.close()
        browser.close()
        raise
    pg.wait_for_timeout(400)
    return browser, ctx, pg, header_sel


MEASURE = """(headerSel) => {
  const rect = (el) => { const b = el.getBoundingClientRect();
    return {top: b.top, bottom: b.bottom, left: b.left, right: b.right, height: b.height}; };
  const se = document.scrollingElement;
  const r = document.querySelector('alice-chat').shadowRoot;
  const log = r.querySelector('.chat-log');
  const ta = r.querySelector('textarea');
  const vh = window.visualViewport ? window.visualViewport.height : window.innerHeight;
  // Console phones have a tab bar at the bottom (0802e14), gone while typing.
  const bar = document.querySelector('.bottom-bar');
  return {
    floor: bar && bar.offsetHeight ? rect(bar).top : vh,
    fit: document.documentElement.classList.contains('ac-fit-viewport'),
    kb: document.documentElement.classList.contains('ac-keyboard-open'),
    docTop: se.scrollTop, winY: window.scrollY,
    docOverflow: se.scrollHeight - se.clientHeight,
    vh,
    vw: window.innerWidth,
    header: rect(document.querySelector(headerSel)),
    chatHeader: rect(r.querySelector('.chat-header')),
    log: rect(log),
    logTop: log.scrollTop,
    logDist: log.scrollHeight - log.scrollTop - log.clientHeight,
    logMax: log.scrollHeight - log.clientHeight,
    composer: rect(r.querySelector('.chat-composer')),
    send: rect(r.querySelector('.btn-primary')),
    taFont: parseFloat(getComputedStyle(ta).fontSize),
    jumpHidden: r.querySelector('.jump-latest').hidden,
    jump: rect(r.querySelector('.jump-latest')),
  };
}"""


def _m(pg, header_sel):
    return pg.evaluate(MEASURE, header_sel)


def _assert_layout(m, label=""):
    tag = f"[{label}] {m}"
    assert m["fit"], "html.ac-fit-viewport missing " + tag
    assert m["docTop"] == 0 and m["winY"] == 0, "document scrolled " + tag
    assert m["docOverflow"] <= 1, "document is scrollable " + tag
    assert abs(m["header"]["top"]) <= 1, "header not pinned at top " + tag
    # Stacking without overlap: app header → chat header → log → composer.
    above_log = m["header"]["bottom"]
    if m["chatHeader"]["height"]:  # hidden while the keyboard is up
        assert m["chatHeader"]["top"] >= m["header"]["bottom"] - 1, tag
        above_log = m["chatHeader"]["bottom"]
    assert m["log"]["top"] >= above_log - 1, tag
    assert m["composer"]["top"] >= m["log"]["bottom"] - 1, tag
    # Composer fully on screen and hugging the bottom (≤ safe-area pad + gutter).
    assert m["composer"]["bottom"] <= m["floor"] + 1, "composer below viewport " + tag
    assert m["floor"] - m["composer"]["bottom"] <= 48, "dead band under composer " + tag
    assert m["send"]["bottom"] <= m["floor"] + 1, tag
    assert m["log"]["height"] >= 80, "log squeezed " + tag
    assert m["logMax"] > 0, "log not scrollable (needs overflow) " + tag


def _shot(pg, name):
    if not SHOTS:
        return
    out = Path(SHOTS)
    out.mkdir(parents=True, exist_ok=True)
    pg.screenshot(path=str(out / f"{name}-viewport.png"))
    pg.screenshot(path=str(out / f"{name}-full.png"), full_page=True)


def _log_scroll(pg, dy):
    """Scroll the log like a user: real wheel where supported, else a
    programmatic scroll + a document-level scroll attempt."""
    try:
        box = pg.evaluate("() => { const b = document.querySelector('alice-chat').shadowRoot"
                          ".querySelector('.chat-log').getBoundingClientRect();"
                          " return [b.left + b.width / 2, b.top + b.height / 2]; }")
        pg.mouse.move(*box)
        pg.mouse.wheel(0, dy)
    except Exception:  # noqa: BLE001 - mobile WebKit has no wheel
        pg.evaluate("(dy) => { const l = document.querySelector('alice-chat').shadowRoot"
                    ".querySelector('.chat-log'); l.scrollTop += dy; }", dy)
    # Whatever the gesture did to the log, the page must not move either.
    pg.evaluate("(dy) => window.scrollBy(0, dy)", dy)
    pg.wait_for_timeout(350)


# ── tests ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("profile", PROFILES, ids=[p[0] for p in PROFILES])
@pytest.mark.parametrize("host", list(HOSTS))
def test_page_fixed_only_log_scrolls(request, pw, host, profile):
    browser, ctx, pg, hsel = _open(request, pw, host, profile)
    try:
        m0 = _m(pg, hsel)
        _assert_layout(m0, "boot")
        assert m0["logDist"] <= 4, f"not pinned to latest on load: {m0}"

        _log_scroll(pg, -900)
        m1 = _m(pg, hsel)
        _assert_layout(m1, "after log scroll up")
        assert m1["logTop"] < m0["logTop"] - 100, f"log did not scroll: {m0['logTop']}→{m1['logTop']}"
        assert m1["header"] == m0["header"] and m1["composer"] == m0["composer"], "chrome moved"
        # Jump-to-latest chip shows inside the log, above the composer.
        assert not m1["jumpHidden"], m1
        assert m1["log"]["top"] <= m1["jump"]["top"] and m1["jump"]["bottom"] <= m1["log"]["bottom"] + 1

        _log_scroll(pg, 5000)
        m2 = _m(pg, hsel)
        _assert_layout(m2, "after log scroll down")
        assert m2["logDist"] <= 4

        # Focusing the input neither scrolls the page nor hides the header.
        pg.locator("alice-chat textarea").focus()
        pg.wait_for_timeout(300)
        m3 = _m(pg, hsel)
        _assert_layout(m3, "focused")
        assert m3["header"] == m0["header"]
        if profile[2]:
            assert m3["taFont"] >= 16, "iOS would zoom on focus"
    finally:
        ctx.close()
        browser.close()


@pytest.mark.parametrize("profile", PROFILES, ids=[p[0] for p in PROFILES])
@pytest.mark.parametrize("host", list(HOSTS))
def test_keyboard_resize_keeps_composer_above_keys(request, pw, host, profile):
    """Simulated keyboard: the visual viewport loses KEYBOARD_PX. The
    composer must sit right on top of it, the header stays, and a log that
    was at the bottom stays pinned to the newest message."""
    browser, ctx, pg, hsel = _open(request, pw, host, profile)
    try:
        shown = _m(pg, hsel)["chatHeader"]["height"] > 0  # console phones hide it by design
        pg.locator("alice-chat textarea").focus()
        before = _m(pg, hsel)
        vp = pg.viewport_size
        pg.set_viewport_size({"width": vp["width"], "height": vp["height"] - KEYBOARD_PX})
        for _ in range(10):                            # half a second; a busy machine takes longer
            pg.wait_for_timeout(500)
            m = _m(pg, hsel)
            if m["kb"] and m["logDist"] <= 4:
                break
        _assert_layout(m, "keyboard open")
        assert abs(m["header"]["top"] - before["header"]["top"]) <= 1
        assert m["kb"], f"keyboard state not detected: {m}"
        bar = before["vh"] - before["floor"]
        assert m["composer"]["bottom"] <= before["composer"]["bottom"] + bar - KEYBOARD_PX + 48
        assert m["logDist"] <= 4, f"lost bottom pin when log shrank: {m}"
        _shot(pg, f"{host}-{profile[0]}-keyboard-dark")
        pg.set_viewport_size(vp)
        pg.locator("alice-chat textarea").blur()
        pg.wait_for_timeout(400)
        after = _m(pg, hsel)
        _assert_layout(after, "keyboard closed")
        assert not after["kb"] and (after["chatHeader"]["height"] > 0) == shown
    finally:
        ctx.close()
        browser.close()


@pytest.mark.parametrize("profile", PROFILES, ids=[p[0] for p in PROFILES])
@pytest.mark.parametrize("host", list(HOSTS))
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_screenshots(request, pw, host, profile, theme):
    browser, ctx, pg, hsel = _open(request, pw, host, profile, theme)
    try:
        _assert_layout(_m(pg, hsel), f"{theme}")
        _shot(pg, f"{host}-{profile[0]}-{theme}")
    finally:
        ctx.close()
        browser.close()


@pytest.mark.parametrize("profile", PROFILES[:2], ids=[p[0] for p in PROFILES[:2]])
def test_console_other_tabs_scroll_normally(request, pw, profile):
    """The lock is Chat-only: switching tabs releases it, and back again."""
    browser, ctx, pg, hsel = _open(request, pw, "console", profile)
    try:
        assert _m(pg, hsel)["fit"]
        pg.click("#profileBtn")  # Config is in the profile menu since 0802e14
        pg.click('.tab[data-tab="config"]')
        pg.wait_for_timeout(300)
        st = pg.evaluate("""() => ({fit: document.documentElement.classList.contains('ac-fit-viewport'),
            pos: getComputedStyle(document.body).position,
            ov: getComputedStyle(document.documentElement).overflowY,
            vvh: document.documentElement.style.getPropertyValue('--ac-vvh')})""")
        assert st == {"fit": False, "pos": "static", "ov": "visible", "vvh": ""}, st
        pg.click('.tab[data-tab="chat"]:visible')  # top nav, or the phone's tab bar
        pg.wait_for_timeout(300)
        _assert_layout(_m(pg, hsel), "back on chat")
    finally:
        ctx.close()
        browser.close()
