"""The chat must survive being taken off the page and coming back.

2026-12-22 21:47, Jason on his phone in CozyHem: he asked a question, tapped
another CozyHem tab 17 s later, came back, and the chat was frozen: no
timer, no reply, no reconnect. CozyHem keeps one <alice-chat> element and
moves it in and out of the page per tab. disconnectedCallback stopped the
stream, the poll and the timer; connectedCallback returned early on the
second attach, so nothing ever started them again.

Covered here with a LOCAL fake backend (never a live console / Alice), on a
390x844 touch page:

* detach / re-attach with a question pending: the timer carries on from the
  send time, polling + stream resume, the reply that landed meanwhile shows,
* background + freeze + network drop, then return,
* a request that hangs forever (socket killed while suspended) can't block
  every later poll,
* an outage is announced with a retry button and clears by itself,
* ``pending-from-history``: a question asked before a page reload is still
  shown as pending.

``ALICE_CHAT_SHOTS=<dir>`` saves screenshots; ``ALICE_CHAT_ENGINE=webkit``
runs WebKit (the CDP freeze step is Chromium only).
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse  # noqa: E402

from web_components.alice_chat.mount import mount_alice_chat  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

ENGINE = os.environ.get("ALICE_CHAT_ENGINE", "chromium")
SHOTS = os.environ.get("ALICE_CHAT_SHOTS")

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  html, body { margin: 0; height: 100%; background: #0b0d12; color: #eee; font-family: system-ui; }
  #slot { height: 100%; } alice-chat { height: 100%; display: block; }
</style></head><body><div id="slot">
  <alice-chat endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream"
    channel="cozyhem" poll-ms="500" pending-from-history></alice-chat></div>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""


def _iso(ts: float) -> str:
    # Whole seconds, like status-site.
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class World:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        t = time.time() - 7200
        self.rows = [
            {"id": "j0", "from": "jason", "at": _iso(t), "text": "earlier"},
            {"id": "a0", "from": "alice", "at": _iso(t + 5), "in_reply_to": _iso(t), "text": "Earlier reply."},
        ]
        self.mode = "ok"  # "ok" | "hang" | "down" | "error-body"
        self.gets = 0
        self.streams = 0

    def ask(self, text: str, ago: float = 0, **extra) -> dict:
        row = {"id": f"j{len(self.rows)}", "from": "jason", "at": _iso(time.time() - ago), "text": text, **extra}
        self.rows.append(row)
        return row

    def reply(self, text: str, to: dict | None = None) -> None:
        to = to or [r for r in self.rows if r["from"] == "jason"][-1]
        self.rows.append({"id": f"a{len(self.rows)}", "from": "alice", "kind": "reply",
                          "at": _iso(time.time()), "in_reply_to": to["at"], "text": text})


WORLD = World()


def make_app(world: World) -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return PAGE

    @app.get("/api/chat")
    async def history():
        world.gets += 1
        if world.mode == "hang":
            await asyncio.sleep(120)
        if world.mode == "down":
            return JSONResponse({"detail": "down"}, status_code=502)
        if world.mode == "error-body":  # CozyHem's proxy when status-site is down
            return {"messages": [], "error": "Alice is unreachable (ConnectError)"}
        return {"messages": world.rows}

    @app.post("/api/chat")
    async def send(request: Request):
        body = await request.json()
        world.ask(body["text"], client_id=body.get("client_id"))
        return {"ok": True}

    @app.get("/api/chat/stream")
    async def stream(request: Request):
        world.streams += 1

        async def gen():
            yield b": hi\n\n"
            while not await request.is_disconnected():
                await asyncio.sleep(0.2)
                yield b": .\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


@pytest.fixture(scope="module")
def base():
    url, stop = fake_backend.serve(make_app(WORLD))
    yield url
    stop()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = getattr(p, ENGINE).launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"{ENGINE} can't launch: {e}")
        yield b
        b.close()


@pytest.fixture
def page(browser, base):
    WORLD.reset()
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                              device_scale_factor=2)
    pg = ctx.new_page()
    # Page visibility a test can flip (headless pages are always visible).
    pg.add_init_script("""
      window.__hidden = false;
      Object.defineProperty(document, 'hidden', {get: () => window.__hidden});
      Object.defineProperty(document, 'visibilityState', {get: () => window.__hidden ? 'hidden' : 'visible'});
      window.__setHidden = (h) => { window.__hidden = h; document.dispatchEvent(new Event('visibilitychange')); };
    """)
    pg.goto(base + "/")
    pg.locator("alice-chat").get_by_text("Earlier reply.").wait_for()
    yield pg
    WORLD.mode = "ok"
    ctx.close()


LABEL = "document.querySelector('alice-chat').shadowRoot.querySelector('.working-label').textContent"


def _send(page, text: str) -> None:
    page.locator("alice-chat textarea").fill(text)
    page.locator("alice-chat .btn-primary").first.click()
    page.locator("alice-chat .chat-working").wait_for()


def _elapsed(page) -> int:
    """Seconds shown in "… · 12s" / "… · 1m 05s" / "1:05"."""
    return page.evaluate("""() => {
      const s = %s.split(' · ').pop();
      const m = s.match(/(\\d+)\\s*m/), c = s.match(/(\\d+):(\\d+)/), x = s.match(/(\\d+)\\s*s/);
      if (c) return +c[1] * 60 + +c[2];
      return (m ? +m[1] * 60 : 0) + (x ? +x[1] : 0);
    }""" % LABEL)


def _detach(page) -> None:
    page.evaluate("() => { window.__el = document.querySelector('alice-chat'); window.__el.remove(); }")


def _attach(page) -> None:
    page.evaluate("() => document.getElementById('slot').appendChild(window.__el)")


def _shot(page, name: str) -> None:
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f"reattach-{name}.png"), full_page=True)


def test_timer_keeps_running_across_a_tab_switch(page):
    _send(page, "is the garage shut?")
    t0 = time.time()
    page.wait_for_timeout(1200)
    _detach(page)
    page.wait_for_timeout(2500)
    _attach(page)
    page.wait_for_timeout(300)
    # Time spent away counts: it's the time since the question was sent.
    assert _elapsed(page) >= 3
    page.wait_for_timeout(2200)
    assert abs(_elapsed(page) - (time.time() - t0)) <= 2
    assert page.locator("alice-chat .chat-working").is_visible()


def test_reply_that_landed_while_away_shows_and_polling_resumes(page):
    _send(page, "is the garage shut?")
    page.wait_for_timeout(700)
    _detach(page)
    WORLD.reply("Yes, shut since six.")
    gets, streams = WORLD.gets, WORLD.streams
    page.wait_for_timeout(1500)
    assert WORLD.gets == gets, "a detached chat must not poll"
    _attach(page)
    page.locator("alice-chat").get_by_text("Yes, shut since six.").wait_for(timeout=3000)
    page.locator("alice-chat .chat-working").wait_for(state="hidden", timeout=3000)
    page.wait_for_timeout(1500)
    assert WORLD.streams == streams + 1
    assert WORLD.gets >= gets + 3
    # Next exchange works too, on the same element.
    _send(page, "and the front door?")
    WORLD.reply("Locked.")
    page.locator("alice-chat").get_by_text("Locked.").wait_for(timeout=4000)


def test_many_switches_leave_one_poll_and_one_stream(page):
    for _ in range(6):
        _detach(page)
        page.wait_for_timeout(50)
        _attach(page)
        page.wait_for_timeout(50)
    page.wait_for_timeout(1000)
    gets = WORLD.gets
    page.wait_for_timeout(3000)
    assert 3 <= WORLD.gets - gets <= 8  # one 500 ms poll, not seven


def test_scroll_position_survives_a_tab_switch(page):
    for i in range(30):
        WORLD.ask(f"question {i}", ago=600)
        WORLD.reply(f"answer {i}. " + "words " * 30)
    page.locator("alice-chat").get_by_text("answer 29.").wait_for()
    top = "document.querySelector('alice-chat').shadowRoot.querySelector('.chat-log').scrollTop"
    gap = """(() => { const l = document.querySelector('alice-chat').shadowRoot.querySelector('.chat-log');
                      return l.scrollHeight - l.scrollTop - l.clientHeight; })()"""
    page.wait_for_function(f"{gap} < 5")
    _detach(page)
    _attach(page)
    page.wait_for_timeout(400)
    assert page.evaluate(gap) < 5, "was at the newest message, must come back there"
    page.evaluate("document.querySelector('alice-chat').shadowRoot.querySelector('.chat-log').scrollTop = 900")
    page.wait_for_timeout(200)
    _detach(page)
    _attach(page)
    page.wait_for_timeout(400)
    assert abs(page.evaluate(top) - 900) < 5


def test_background_freeze_and_network_drop_recover(page):
    _send(page, "is the garage shut?")
    page.wait_for_timeout(700)
    page.evaluate("window.__setHidden(true)")
    page.context.set_offline(True)
    cdp = page.context.new_cdp_session(page) if ENGINE == "chromium" else None
    if cdp:
        cdp.send("Page.setWebLifecycleState", {"state": "frozen"})
    time.sleep(3)
    WORLD.reply("Yes, shut since six.")
    if cdp:
        cdp.send("Page.setWebLifecycleState", {"state": "active"})
    page.context.set_offline(False)
    page.evaluate("window.__setHidden(false)")
    page.locator("alice-chat").get_by_text("Yes, shut since six.").wait_for(timeout=4000)
    page.locator("alice-chat .chat-working").wait_for(state="hidden", timeout=3000)
    assert page.locator("alice-chat .conn-banner").is_hidden()


def test_hung_request_does_not_block_the_return(page):
    # The poll in flight when the phone suspends never settles. Single-flight
    # history loading then waited on it forever.
    _send(page, "is the garage shut?")
    WORLD.mode = "hang"
    page.wait_for_timeout(1500)
    page.evaluate("window.__setHidden(true)")
    page.wait_for_timeout(1000)
    WORLD.mode = "ok"
    WORLD.reply("Yes, shut since six.")
    page.evaluate("window.__setHidden(false)")
    page.locator("alice-chat").get_by_text("Yes, shut since six.").wait_for(timeout=4000)


@pytest.mark.parametrize("mode", ["down", "error-body", "offline"])
def test_outage_is_announced_with_retry_and_clears(page, mode):
    _send(page, "is the garage shut?")
    page.wait_for_timeout(700)
    if mode == "offline":
        page.context.set_offline(True)
    else:
        WORLD.mode = mode
    banner = page.locator("alice-chat .conn-banner")
    banner.wait_for(timeout=15000)
    assert "retry" in banner.inner_text().lower()
    box = banner.bounding_box()
    assert box["height"] >= 44
    # The question still shows as pending, and says why nothing is moving.
    assert "lost" in page.evaluate(LABEL).lower()
    _shot(page, f"outage-{mode}")
    gets = WORLD.gets
    WORLD.reply("Yes, shut since six.")
    if mode == "offline":
        page.context.set_offline(False)
    else:
        banner.click()
        page.wait_for_timeout(300)
        assert WORLD.gets > gets, "the button must try at once"
        assert banner.is_visible(), "still down: keep saying so"
        WORLD.mode = "ok"
    page.locator("alice-chat").get_by_text("Yes, shut since six.").wait_for(timeout=4000)
    banner.wait_for(state="hidden", timeout=3000)


def test_question_from_before_a_reload_is_still_pending(page):
    row = WORLD.ask("is the garage shut?", ago=75)
    page.reload()
    page.locator("alice-chat .chat-working").wait_for(timeout=4000)
    assert 74 <= _elapsed(page) <= 80
    _shot(page, "pending-after-reload")
    # A second question: the first one's answer doesn't settle it.
    second = WORLD.ask("and the front door?", ago=0)
    page.locator("alice-chat").get_by_text("and the front door?").wait_for()
    row_reply_at = time.time() + 1
    WORLD.rows.append({"id": "r1", "from": "alice", "at": _iso(row_reply_at), "in_reply_to": row["at"], "text": "Shut."})
    page.locator("alice-chat").get_by_text("Shut.", exact=True).wait_for()
    page.wait_for_timeout(700)
    assert page.locator("alice-chat .chat-working").is_visible()
    WORLD.reply("Locked.", to=second)
    page.locator("alice-chat .chat-working").wait_for(state="hidden", timeout=3000)


def test_old_unanswered_question_does_not_spin(page):
    WORLD.ask("never answered", ago=3 * 3600)
    page.reload()
    page.locator("alice-chat").get_by_text("never answered").wait_for()
    page.wait_for_timeout(700)
    assert page.locator("alice-chat .chat-working").is_hidden()
