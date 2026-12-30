"""Playwright smoke test for the shared ``<alice-tabs>`` component.

Spins up a FastAPI test host that:
  * mounts the shared bundle at /shared/alice-tabs/
  * serves a minimal page that loads <alice-tabs> with four tabs

Playwright drives the browser to:
  1. open the page, wait for the component to boot
  2. click a tab and verify tab-change fires with the right payload
  3. arrow-key navigate between tabs, press Enter to activate
  4. click the "+" button and verify tab-add fires
  5. click a tab's X and verify tab-close fires
  6. verify ARIA roles (tablist, tab, tabpanel) + selected state
  7. capture a screenshot of the full demo

Drag-reorder is exercised in the pure-helper tests (reorder/orderChanged);
Playwright's DnD synth is unreliable across chromium versions, so the
component's reorder dispatch is covered by a direct `dispatchEvent`
sequence rather than a real drag gesture.

Skips cleanly when Playwright or Chromium is unavailable — same
pattern as web_components/alice_chat/tests/test_component_playwright.py.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import pytest


def _playwright_runnable() -> bool:
    try:
        import subprocess
        from playwright._impl._driver import compute_driver_executable  # type: ignore
        node, driver = compute_driver_executable()
        r = subprocess.run(
            [node, driver, "--version"], capture_output=True, timeout=5
        )
        return r.returncode == 0
    except Exception:
        return False


if not _playwright_runnable():
    pytestmark = pytest.mark.skip(reason="playwright runtime unavailable")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def test_host():
    pytest.importorskip("uvicorn")
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse

    from web_components.alice_tabs import mount_alice_tabs

    app = FastAPI()
    mount_alice_tabs(app)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return """<!doctype html>
<html><head><meta charset="utf-8"><title>alice-tabs test host</title></head>
<body style="background:#0f1116;color:#e8e8ea;margin:0;padding:16px;">
  <h1 style="margin:0 0 12px 0;">shared &lt;alice-tabs&gt; smoke host</h1>
  <alice-tabs id="at" addable="true" closeable="true" reorderable="true"
              style="display:block;height:min(70vh,520px);">
    <section data-tab="Chat"><h2>Chat panel</h2><p>Hello from Chat.</p></section>
    <section data-tab="Config"><h2>Config panel</h2><p>Hello from Config.</p></section>
    <section data-tab="Services"><h2>Services panel</h2><p>Hello from Services.</p></section>
    <section data-tab="Models"><h2>Models panel</h2><p>Hello from Models.</p></section>
  </alice-tabs>
  <pre id="log" style="margin-top:16px;color:#8a8a95;font-size:0.8rem;"></pre>
  <script type="module">
    import "/shared/alice-tabs/alice-tabs.js";
    const el = document.getElementById("at");
    const log = document.getElementById("log");
    window.__events = [];
    for (const type of ["tab-change", "tab-add", "tab-close", "tab-reorder"]) {
      el.addEventListener(type, (ev) => {
        window.__events.push({type, detail: ev.detail});
        log.textContent += type + " " + JSON.stringify(ev.detail) + "\\n";
      });
    }
  </script>
</body></html>"""

    port = _free_port()

    import uvicorn
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.1)

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=5)


def test_component_boots_and_handles_events(test_host, tmp_path):
    pytest.importorskip("playwright.sync_api")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        pytest.skip("playwright not installed")

    out = Path(os.environ.get("ALICE_CHAT_SHOTS") or tmp_path)      # not into the repo
    out.mkdir(parents=True, exist_ok=True)

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(
                    headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
            except Exception as e:
                pytest.skip(f"chromium unavailable: {e}")

            ctx = browser.new_context(viewport={"width": 1100, "height": 760})
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(f"pageerror:{e}"))
            page.on("console", lambda m: errors.append(f"console:{m.type}:{m.text}")
                    if m.type == "error" else None)

            page.goto(test_host, wait_until="networkidle")
            page.wait_for_selector("alice-tabs", state="visible", timeout=10_000)

            # Wait for shadow root + tablist to mount.
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('alice-tabs');
                    return !!(el && el.shadowRoot &&
                              el.shadowRoot.querySelectorAll('.tab').length === 4);
                }""",
                timeout=10_000,
            )

            # --- 1. ARIA wiring ---
            aria = page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                const sr = el.shadowRoot;
                const tablist = sr.querySelector('[role="tablist"]');
                const tabs = Array.from(sr.querySelectorAll('[role="tab"]'));
                const sections = Array.from(el.children);
                return {
                    tablist: !!tablist,
                    tabCount: tabs.length,
                    sectionRoles: sections.map(s => s.getAttribute('role')),
                    selected: tabs.filter(t => t.getAttribute('aria-selected') === 'true')
                                  .map(t => t.getAttribute('data-key')),
                    tabindexZero: tabs.filter(t => t.getAttribute('tabindex') === '0')
                                      .map(t => t.getAttribute('data-key')),
                };
            }""")
            assert aria["tablist"] is True
            assert aria["tabCount"] == 4
            # Every slotted section gets role=tabpanel
            assert aria["sectionRoles"] == ["tabpanel"] * 4
            # First tab is selected by default; exactly one tabindex=0 (roving).
            assert aria["selected"] == ["Chat"]
            assert aria["tabindexZero"] == ["Chat"]

            page.screenshot(path=str(out / "01_boot.png"), full_page=True)

            # --- 2. Click a tab → tab-change ---
            page.evaluate("""() => { window.__events = []; }""")
            page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                const btn = el.shadowRoot.querySelector('[data-key="Config"]');
                btn.click();
            }""")
            page.wait_for_function(
                """() => window.__events.some(e => e.type === 'tab-change')""",
                timeout=5_000,
            )
            evs = page.evaluate("() => window.__events")
            assert len(evs) == 1
            assert evs[0]["type"] == "tab-change"
            assert evs[0]["detail"]["key"] == "Config"
            assert evs[0]["detail"]["previous"] == "Chat"

            # Panel visibility: the Config section should carry data-tab-active.
            vis = page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                return Array.from(el.children).map(s => ({
                    key: s.dataset.tab,
                    active: s.hasAttribute('data-tab-active'),
                }));
            }""")
            assert [v["key"] for v in vis if v["active"]] == ["Config"]

            # --- 3. Arrow-key navigate + Enter to activate ---
            page.evaluate("""() => { window.__events = []; }""")
            # Focus the currently-selected tab button, then arrow-right twice.
            page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                el.shadowRoot.querySelector('[aria-selected="true"]').focus();
            }""")
            page.keyboard.press("ArrowRight")  # Config -> Services
            page.keyboard.press("ArrowRight")  # Services -> Models
            page.keyboard.press("Enter")
            page.wait_for_function(
                """() => window.__events.some(e => e.type === 'tab-change' &&
                                                   e.detail.key === 'Models')""",
                timeout=5_000,
            )

            # Home jumps to first.
            page.keyboard.press("Home")
            page.keyboard.press("Enter")
            page.wait_for_function(
                """() => window.__events.filter(e => e.type === 'tab-change' &&
                                                     e.detail.key === 'Chat').length >= 1""",
                timeout=5_000,
            )

            # --- 4. Click "+" → tab-add ---
            page.evaluate("""() => { window.__events = []; }""")
            page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                el.shadowRoot.querySelector('.btn-add').click();
            }""")
            page.wait_for_function(
                """() => window.__events.some(e => e.type === 'tab-add')""",
                timeout=5_000,
            )

            # --- 5. Click X on Services → tab-close ---
            page.evaluate("""() => { window.__events = []; }""")
            page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                const x = el.shadowRoot.querySelector('[data-close-key="Services"]');
                x.click();
            }""")
            page.wait_for_function(
                """() => window.__events.some(e => e.type === 'tab-close' &&
                                                   e.detail.key === 'Services')""",
                timeout=5_000,
            )
            # A click on the X must NOT also fire tab-change for that tab.
            close_evs = page.evaluate(
                """() => window.__events.map(e => e.type)"""
            )
            assert "tab-close" in close_evs
            assert "tab-change" not in close_evs

            # --- 6. Reorder via programmatic DnD events ---
            page.evaluate("""() => { window.__events = []; }""")
            page.evaluate("""() => {
                const el = document.querySelector('alice-tabs');
                const sr = el.shadowRoot;
                const src = sr.querySelector('[data-key="Chat"]');
                const dst = sr.querySelector('[data-key="Models"]');
                const dt = new DataTransfer();
                src.dispatchEvent(new DragEvent('dragstart', {dataTransfer: dt, bubbles: true}));
                dst.dispatchEvent(new DragEvent('dragover', {dataTransfer: dt, bubbles: true, cancelable: true}));
                dst.dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true}));
                src.dispatchEvent(new DragEvent('dragend', {dataTransfer: dt, bubbles: true}));
            }""")
            page.wait_for_function(
                """() => window.__events.some(e => e.type === 'tab-reorder')""",
                timeout=5_000,
            )
            reorder_ev = page.evaluate(
                """() => window.__events.find(e => e.type === 'tab-reorder')"""
            )
            assert isinstance(reorder_ev["detail"]["order"], list)
            # Chat moved to Models' slot; relative order should put Chat
            # after Config and Models (Services was closed earlier but
            # that's a HOST responsibility — the component only reports;
            # we don't rely on it being gone).
            order = reorder_ev["detail"]["order"]
            assert "Chat" in order
            assert order.index("Chat") > order.index("Config")

            page.screenshot(path=str(out / "02_after_interactions.png"), full_page=True)

            browser.close()

        js_errors = [e for e in errors
                     if e.startswith("pageerror") or e.startswith("console:error")]
        assert not js_errors, "browser errors: " + repr(js_errors)
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "BrowserType.launch" in str(e):
            pytest.skip(f"playwright browser unavailable: {e}")
        raise
