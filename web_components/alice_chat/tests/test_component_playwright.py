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

import os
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

    # Queued-send backend (manga-ui shape): POST returns immediately with
    # no inline reply; the server stamps ``at`` with ITS clock (skewed a few
    # seconds from the browser's, as across machines / slow POSTs), and
    # Alice answers later. ``/api/q/echo`` threads the client's
    # ``client_id`` through; ``/api/q/plain`` doesn't (older backends).
    qrows: dict[str, list[dict]] = {"echo": [], "plain": []}

    def _qhist(kind):
        return JSONResponse({"messages": qrows[kind][-50:]})

    async def _qsend(kind, payload):
        import asyncio
        body = payload or {}
        row = {"from": "jason", "at": int(time.time()) + 3,
               "text": body.get("text", "")}
        if kind == "echo" and body.get("client_id"):
            row["client_id"] = body["client_id"]
        qrows[kind].append(row)

        async def later():
            await asyncio.sleep(1.5)
            qrows[kind].append({"from": "alice", "at": int(time.time()) + 4,
                                "text": "done: " + row["text"]})
        asyncio.get_event_loop().create_task(later())
        return {"ok": True, "user": row}

    @app.get("/api/q/echo")
    async def qh_echo():
        return _qhist("echo")

    @app.post("/api/q/echo")
    async def qs_echo(payload: dict = Body(...)):
        return await _qsend("echo", payload)

    @app.get("/api/q/plain")
    async def qh_plain():
        return _qhist("plain")

    @app.post("/api/q/plain")
    async def qs_plain(payload: dict = Body(...)):
        return await _qsend("plain", payload)

    # Slow, non-echoing backend (Bazzite podman-exec shape before it stored
    # client_id): history already holds an older identical message, and the
    # new user row only lands a couple of seconds after the POST.
    srows: list[dict] = [{"from": "jason", "at": "2026-12-01T12:00:00Z", "text": "hello"},
                         {"from": "alice", "at": "2026-12-01T12:00:05Z", "text": "hi there"}]

    @app.get("/api/s/slow")
    async def sh_slow():
        return JSONResponse({"messages": srows[-50:]})

    @app.post("/api/s/slow")
    async def ss_slow(payload: dict = Body(...)):
        import asyncio
        text = (payload or {}).get("text", "")
        await asyncio.sleep(2.0)
        srows.append({"from": "jason", "at": time.strftime(
            "%Y-%m-%dT%H:%M:%S.000001+00:00", time.gmtime()), "text": text})
        return {"ok": True}

    @app.get("/s/slow", response_class=HTMLResponse)
    async def sindex():
        return """<!doctype html><html><body>
  <alice-chat id="ac" endpoint="/api/s/slow" history="/api/s/slow"
    stream="/api/chat/stream" poll-ms="300" style="display:block;height:500px;"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

    # Queued-bubble backend: the POST stores the row ``queued: true`` (Alice
    # busy); ``/api/qq/ingest`` clears it (she read it), like status-site /
    # the podman console do on the daemon's ingest signal.
    qqrows: list[dict] = []

    @app.get("/api/qq")
    async def qq_hist():
        return JSONResponse({"messages": [dict(r) for r in qqrows]})

    @app.post("/api/qq")
    async def qq_send(payload: dict = Body(...)):
        body = payload or {}
        row = {"from": "jason", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "text": body.get("text", ""), "client_id": body.get("client_id"), "queued": True}
        qqrows.append(row)
        return {"ok": True, "user": row}

    @app.post("/api/qq/ingest")
    async def qq_ingest():
        for r in qqrows:
            r.pop("queued", None)
        return {"ok": True}

    @app.get("/qq", response_class=HTMLResponse)
    async def qqindex():
        return """<!doctype html><html><body>
  <alice-chat id="ac" endpoint="/api/qq" history="/api/qq"
    stream="/api/chat/stream" poll-ms="300" style="display:block;height:500px;"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

    @app.get("/q/{kind}", response_class=HTMLResponse)
    async def qindex(kind: str):
        return f"""<!doctype html><html><body>
  <alice-chat id="ac" endpoint="/api/q/{kind}" history="/api/q/{kind}"
    stream="/api/chat/stream" poll-ms="500" style="display:block;height:500px;"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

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

    out = Path(os.environ.get("ALICE_CHAT_SHOTS") or tmp_path)      # not into the repo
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

            page.goto(test_host)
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


@pytest.mark.parametrize("kind", ["echo", "plain"])
def test_queued_send_renders_once(test_host, kind):
    """Regression: a message sent while Alice is busy showed up twice —
    the optimistic echo (client clock) and the server row (server clock)
    never shared a ``from|at|text`` key. One bubble per send, both when the
    backend echoes ``client_id`` and when it doesn't."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        page = browser.new_page()
        page.goto(f"{test_host}/q/{kind}")
        page.wait_for_function("() => document.querySelector('alice-chat')?.shadowRoot?.querySelector('.chat-log')")
        send = """(t) => { const sr = document.querySelector('alice-chat').shadowRoot;
            sr.querySelector('textarea').value = t; sr.querySelector('form').requestSubmit(); }"""
        page.evaluate(send, f"first {kind}")
        page.wait_for_timeout(300)
        page.evaluate(send, f"queued {kind}")  # Alice still busy with the first
        page.wait_for_function(
            """(t) => [...document.querySelector('alice-chat').shadowRoot
                .querySelectorAll('.chat-bubble')].some(b => b.textContent.includes(t))""",
            arg=f"done: queued {kind}", timeout=15_000)
        page.wait_for_timeout(1500)  # a few more history polls
        texts = page.evaluate("""() => [...document.querySelector('alice-chat').shadowRoot
            .querySelectorAll('.chat-bubble.jason .body')].map(b => b.textContent.trim())""")
        browser.close()
    assert texts == [f"first {kind}", f"queued {kind}"], texts


def test_messages_drawn_before_markdown_loads_are_redrawn(test_host):
    """On a slow first load the history can beat marked.min.js: the messages
    stayed roughly drawn (no lists, no paragraphs) until the page was reloaded."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        page = browser.new_page()
        held = []
        page.route("**/marked.min.js", lambda route: held.append(route))
        page.route("**/api/q/plain*", lambda route: route.fulfill(json={"messages": [
            {"from": "alice", "at": "2026-12-19T21:43:00-0500", "text": "Checks:\n\n- one\n- two"}]}))
        page.goto(f"{test_host}/q/plain", wait_until="commit")
        body = page.locator("alice-chat .chat-bubble .body")
        body.wait_for(timeout=10_000)
        assert held and body.locator("li").count() == 0
        held[0].continue_()
        body.locator("li", has_text="two").wait_for(timeout=10_000)
        browser.close()


def test_resend_of_old_text_keeps_fresh_echo(test_host):
    """Regression: on a backend that doesn't echo ``client_id``, the
    text-equality fallback let an OLDER identical message already in
    history claim the fresh send's optimistic echo, so the new bubble
    vanished until the server row landed. The fresh echo must survive,
    and once the server row lands there must be exactly one new bubble."""
    from playwright.sync_api import sync_playwright

    bubbles = """() => [...document.querySelector('alice-chat').shadowRoot
        .querySelectorAll('.chat-bubble.jason .body')].map(b => b.textContent.trim())"""
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        page = browser.new_page()
        page.goto(f"{test_host}/s/slow", wait_until="domcontentloaded")
        page.wait_for_function(
            """() => document.querySelector('alice-chat')?.shadowRoot
                ?.querySelectorAll('.chat-bubble.jason').length === 1""")
        page.evaluate("""() => { const sr = document.querySelector('alice-chat').shadowRoot;
            sr.querySelector('textarea').value = 'hello'; sr.querySelector('form').requestSubmit(); }""")
        page.wait_for_timeout(1200)  # several polls; server row not stored yet
        during = page.evaluate(bubbles)
        page.wait_for_timeout(2500)  # server row stored + polled
        after = page.evaluate(bubbles)
        browser.close()
    assert during == ["hello", "hello"], during
    assert after == ["hello", "hello"], after


def test_queued_bubble_switches_in_place_on_ingest(test_host):
    """A row stored ``queued: true`` renders as a dashed "Queued" bubble;
    once the backend clears the flag the SAME element slot turns normal —
    one bubble throughout, no notice bubble, state survives a reload."""
    import httpx
    from playwright.sync_api import sync_playwright

    state = """() => [...document.querySelector('alice-chat').shadowRoot
        .querySelectorAll('.chat-bubble.jason')].map(b => ({q: b.classList.contains('queued'),
          tag: b.querySelector('.queued-tag')?.textContent || '',
          text: b.querySelector('.body').textContent.trim()}))"""
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        page = browser.new_page()
        page.goto(f"{test_host}/qq", wait_until="domcontentloaded")
        page.wait_for_function("() => document.querySelector('alice-chat')?.shadowRoot?.querySelector('.chat-log')")
        page.evaluate("""() => { const sr = document.querySelector('alice-chat').shadowRoot;
            sr.querySelector('textarea').value = 'while busy'; sr.querySelector('form').requestSubmit(); }""")
        page.wait_for_function(f"() => ({state})().some(b => b.q)", timeout=10_000)
        queued = page.evaluate(state)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function(f"() => ({state})().some(b => b.q)", timeout=10_000)
        after_reload = page.evaluate(state)
        httpx.post(f"{test_host}/api/qq/ingest")
        page.wait_for_function(f"() => ({state})().length && !({state})().some(b => b.q)", timeout=10_000)
        page.wait_for_timeout(700)  # more polls: still one bubble
        ingested = page.evaluate(state)
        browser.close()
    assert queued == [{"q": True, "tag": "⏳Queued · waiting for current step", "text": "while busy"}]
    assert after_reload == queued
    assert ingested == [{"q": False, "tag": "", "text": "while busy"}]
