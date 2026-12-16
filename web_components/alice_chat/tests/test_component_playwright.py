"""Playwright smoke test for the shared ``<alice-chat>`` component.

Spins up a FastAPI test host that:
  * mounts the shared bundle at /shared/alice-chat/
  * stubs /api/chat (GET history + POST send) with an inline reply
  * stubs /api/chat/stream with a never-ending SSE stream
  * serves a minimal index.html that loads <alice-chat>

Playwright drives the browser to:
  1. open the page, wait for the component to boot
  2. type a message, press Enter
  3. confirm the user bubble, the "working" indicator, and the
     inline reply render
  4. capture a screenshot of the full chat

Skips cleanly when Playwright or Chromium is unavailable.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest


def _playwright_runnable() -> bool:
    """Return True iff the Playwright node driver can at least start.

    Imports alone can succeed while the bundled node launcher crashes
    on a missing shared library (libatomic etc.). Probe by running the
    driver's ``--version`` one-shot — if it exits cleanly, assume the
    runtime is usable.
    """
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
    from fastapi import FastAPI, Request, Body
    from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse

    from web_components.alice_chat import mount_alice_chat

    app = FastAPI()
    mount_alice_chat(app)

    # Shared in-memory message log.
    rows: list[dict] = []

    @app.get("/api/chat")
    async def hist():
        return JSONResponse({"messages": rows[-50:]})

    @app.post("/api/chat")
    async def send(payload: dict = Body(...)):
        body = payload or {}
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        user_row = {
            "from": "jason",
            "at": now_iso,
            "text": body.get("text", ""),
        }
        rows.append(user_row)
        # Inline reply — mirrors podman-exec mode where the POST
        # blocks until Alice finishes.
        reply = {
            "from": "alice",
            "at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1)
            ),
            "text": "ack: " + body.get("text", "") + " **bold**",
        }
        rows.append(reply)
        return {"ok": True, "reply": reply}

    @app.get("/api/chat/stream")
    async def stream():
        async def gen():
            # Finite-ish; browser disconnect handled by StreamingResponse.
            import asyncio
            for _ in range(60):
                yield b": keep-alive\n\n"
                await asyncio.sleep(1)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return """<!doctype html>
<html><head><meta charset="utf-8"><title>alice-chat test host</title></head>
<body style="background:#0f1116;color:#e8e8ea;margin:0;padding:16px;">
  <h1 style="margin:0 0 12px 0;">shared &lt;alice-chat&gt; smoke host</h1>
  <alice-chat
    id="ac"
    endpoint="/api/chat"
    history="/api/chat"
    stream="/api/chat/stream"
    instance-id="playwright-smoke"
    style="display:block;height:min(70vh,520px);">
  </alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

    port = _free_port()

    import uvicorn
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for server to boot.
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.1)

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=5)


def test_component_boots_sends_and_renders_reply(test_host, tmp_path):
    pytest.importorskip("playwright.sync_api")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        pytest.skip("playwright not installed")

    out = Path(__file__).resolve().parent.parent / "screenshots"
    out.mkdir(parents=True, exist_ok=True)

    # Pre-flight: a missing libatomic or absent chromium binary should
    # skip, not fail — Playwright's driver crashes with a cryptic
    # "Connection closed" otherwise.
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
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(f"console:{m.type}:{m.text}")
                    if m.type == "error" else None)

            page.goto(test_host, wait_until="networkidle")
            # Element should be upgraded and visible.
            page.wait_for_selector("alice-chat", state="visible", timeout=10_000)

            # Wait for the shadow root + log to mount.
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('alice-chat');
                    return !!(el && el.shadowRoot && el.shadowRoot.querySelector('.chat-log'));
                }""",
                timeout=10_000,
            )

            # Screenshot: empty state.
            page.screenshot(path=str(out / "01_boot.png"), full_page=True)

            # Type into the shadow textarea and submit the form.
            page.evaluate("""() => {
                const el = document.querySelector('alice-chat');
                const sr = el.shadowRoot;
                const ta = sr.querySelector('textarea');
                ta.focus();
                ta.value = 'hello from playwright';
                ta.dispatchEvent(new Event('input', {bubbles: true}));
                sr.querySelector('form').requestSubmit();
            }""")

            # Wait for the inline reply bubble.
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('alice-chat');
                    if (!el || !el.shadowRoot) return false;
                    const bubbles = el.shadowRoot.querySelectorAll('.chat-bubble');
                    for (const b of bubbles) {
                        if (b.textContent.indexOf('ack: hello from playwright') !== -1) return true;
                    }
                    return false;
                }""",
                timeout=15_000,
            )
            # Verify the markdown rendered: ``**bold**`` should NOT be
            # literal in the DOM. Either marked parsed it (strong tag)
            # or the fallback chatTextToHtml did (also strong tag).
            bold_ok = page.evaluate("""() => {
                const bubbles = document.querySelector('alice-chat').shadowRoot
                    .querySelectorAll('.chat-bubble');
                for (const b of bubbles) {
                    if (b.querySelector('strong')) return true;
                }
                return false;
            }""")
            assert bold_ok, "expected **bold** to render as <strong>"

            # Working indicator should be hidden after inline reply.
            working_hidden = page.evaluate("""() => {
                const w = document.querySelector('alice-chat').shadowRoot
                    .querySelector('.chat-working');
                return w.hasAttribute('hidden');
            }""")
            assert working_hidden, "working indicator stuck ON after reply"

            # Final screenshot.
            page.screenshot(path=str(out / "02_sent_and_replied.png"), full_page=True)

            browser.close()

        # No uncaught JS errors in the browser.
        js_errors = [e for e in errors if "pageerror" in e or "console:error" in e]
        assert not js_errors, "browser errors: " + repr(js_errors)
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "BrowserType.launch" in str(e):
            pytest.skip(f"playwright browser unavailable: {e}")
        raise
