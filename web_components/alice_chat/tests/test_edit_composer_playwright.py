"""Edit a message in the normal composer (Jason 2026-12-21).

Edit loads the message into the existing input with an "✎ Editing" strip
(✕ cancels, the pre-edit draft comes back); Send saves. A queued message is
taken out of the queue the moment the editor opens and re-queued on Send
(edited) or ✕ (original). If it was delivered just before Edit, the server's
409 drops the edit onto the delivered (rewind/edit) path with a note.

LOCAL fake backend only (in-process FastAPI below) — never a live console or
Alice. Desktop 1440x900 (mouse) and phone 390x844 (touch, long-press), plus a
simulated iOS keyboard (fake ``visualViewport`` shrink) at 390x844 that
asserts the input and the Editing strip both stay on screen.
``ALICE_CHAT_SHOTS=<dir>`` saves screenshots.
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
  html, body { margin: 0; height: 100%; background: #0b0d12; color: #eee; font-family: system-ui; }
  html.ac-fit-viewport, html.ac-fit-viewport body { overflow: hidden; }
  html.ac-fit-viewport body { position: fixed; left: 0; right: 0;
    top: var(--ac-vv-top, 0px); height: var(--ac-vvh, 100dvh);
    display: flex; flex-direction: column; }
  alice-chat { flex: 1; min-height: 0; display: block; }
</style></head><body>
  <alice-chat fit-viewport endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream"
    mutate-url="/api/chat/mutate" cancel-url="/api/chat/cancel-queued"
    channel="console" instance-id="edit-fake" poll-ms="60000"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

FAKE_VV = """
(() => {
  const vv = new EventTarget();
  Object.assign(vv, {width: 390, height: 844, offsetTop: 0, offsetLeft: 0,
                     pageTop: 0, pageLeft: 0, scale: 1});
  Object.defineProperty(window, "visualViewport", {value: vv, configurable: true});
  window.__vvFire = (o) => { Object.assign(vv, o || {}); vv.dispatchEvent(new Event("resize")); };
})();
"""

SHOTS = os.environ.get("ALICE_CHAT_SHOTS")


def _iso(ts: float) -> str:
    return (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts))
        + f".{int(ts * 1e6) % 10**6:06d}Z"
    )


class World:
    """In-memory chat: a delivered exchange + one queued message of his."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        t = time.time() - 600
        self.rows = [
            {
                "id": "j1",
                "from": "jason",
                "at": _iso(t),
                "text": "Move the dentist to Friday?",
                "client_id": "c-j1",
            },
            {
                "id": "a1",
                "from": "alice",
                "at": _iso(t + 5),
                "text": "Done — Friday 2pm.",
            },
            {
                "id": "j2",
                "from": "jason",
                "at": _iso(t + 60),
                "text": "Also remind me about the vet",
                "client_id": "c-j2",
                "queued": True,
            },
        ]
        self.busy = True  # Alice mid-turn: new sends are queued
        self.cancel_mode = "ok"  # "ok" | "delivered" (the race)
        self.calls: list[tuple[str, dict]] = []

    def find(self, target: dict) -> int:
        for i, r in enumerate(self.rows):
            if (target.get("id") and r.get("id") == target["id"]) or (
                target.get("client_id") and r.get("client_id") == target["client_id"]
            ):
                return i
        return -1


def make_app(world: World) -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)

    @app.get("/")
    async def index():
        return HTMLResponse(PAGE)

    @app.get("/api/chat")
    async def history():
        return {"messages": world.rows}

    @app.get("/api/chat/stream")
    async def stream():
        return Response(status_code=204)

    @app.post("/api/chat")
    async def send(request: Request):
        body = await request.json()
        world.calls.append(("send", body))
        row = {
            "id": uuid.uuid4().hex,
            "from": "jason",
            "at": _iso(time.time()),
            "text": body.get("text", ""),
            "client_id": body.get("client_id"),
        }
        if world.busy:
            row["queued"] = True
        world.rows.append(row)
        return JSONResponse(
            {"ok": True, "accepted": True, "user": row}, status_code=202
        )

    @app.post("/api/chat/cancel-queued")
    async def cancel(request: Request):
        body = await request.json()
        world.calls.append(("cancel", body))
        i = world.find(body.get("target") or {})
        if i < 0:
            return JSONResponse({"detail": "message not found"}, status_code=404)
        row = world.rows[i]
        if row.get("from") != "jason":
            return JSONResponse({"detail": "only your own messages"}, status_code=403)
        if world.cancel_mode == "delivered" or not row.get("queued"):
            row.pop("queued", None)
            return JSONResponse(
                {"detail": "Already delivered to Alice", "delivered": True},
                status_code=409,
            )
        del world.rows[i]
        return {"ok": True, "cancelled": True, "row": row}

    @app.post("/api/chat/mutate")
    async def mutate(request: Request):
        body = await request.json()
        world.calls.append(("mutate", body))
        i = world.find(body.get("target") or {})
        if i < 0:
            return JSONResponse({"detail": "not found"}, status_code=404)
        if body.get("action") == "preview":
            return {
                "busy": False,
                "plan": {},
                "display_rows_dropped": len(world.rows) - i,
            }
        if body.get("action") == "edit":
            if world.rows[i]["from"] == "jason":
                del world.rows[i:]
                return {"ok": True, "action": "edit", "resend": True}
            world.rows[i] = {**world.rows[i], "text": body.get("text"), "edited": True}
            del world.rows[i + 1 :]
            return {"ok": True, "action": "edit"}
        return JSONResponse({"detail": "unsupported"}, status_code=400)

    return app


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


if not _launchable("chromium"):
    pytest.skip("Chromium can't launch here", allow_module_level=True)

WORLD = World()


@pytest.fixture(scope="module")
def base():
    url, stop = fake_backend.serve(make_app(WORLD))
    yield url
    stop()


PROFILES = {
    "desktop": dict(viewport={"width": 1440, "height": 900}),
    "phone": dict(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        is_mobile=True,
        device_scale_factor=3,
    ),
}


@pytest.fixture(params=list(PROFILES))
def page(request, base):
    WORLD.reset()
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(**PROFILES[request.param])
        pg = ctx.new_page()
        if request.param == "phone":
            pg.add_init_script(FAKE_VV)  # iOS keyboard simulation (phone only)
        errors: list[str] = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(base + "/")
        pg.locator("alice-chat .chat-bubble").nth(2).wait_for()
        pg.profile = request.param
        yield pg
        assert not errors, errors
        ctx.close()
        browser.close()


def _shot(pg, name: str) -> None:
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{pg.profile}-{name}.png"))


def _bubble(pg, text: str):
    return pg.locator("alice-chat .chat-bubble", has_text=text).first


def _open_edit(pg, text: str) -> None:
    b = _bubble(pg, text)
    b.scroll_into_view_if_needed()
    if pg.profile == "phone":
        # Long-press the message text (a queued bubble's Send now / Edit
        # buttons keep their own taps out of the long-press).
        box = b.locator(".body").bounding_box()
        cdp = pg.context.new_cdp_session(pg)
        pt = [{"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}]
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt})
        pg.wait_for_timeout(700)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    else:
        b.click(button="right")
    sheet = pg.locator("alice-chat .msg-sheet")
    sheet.wait_for(state="visible")
    btn = sheet.locator('[data-action="edit"]')
    btn.tap() if pg.profile == "phone" else btn.click()
    pg.locator("alice-chat .edit-strip").wait_for(state="visible")


def _ta(pg):
    return pg.locator("alice-chat textarea[part=textarea]")


def _press_send(pg) -> None:
    btn = pg.locator("alice-chat [part=btn-send]")
    btn.tap() if pg.profile == "phone" else btn.click()


def _calls(kind: str):
    return [b for k, b in WORLD.calls if k == kind]


def _wait(pg, fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return
        pg.wait_for_timeout(50)
    raise AssertionError("condition not met")


def test_edit_delivered_message_in_composer_and_send(page):
    _open_edit(page, "Move the dentist")
    ta = _ta(page)
    assert ta.input_value() == "Move the dentist to Friday?"
    # Focused, caret at the end; no separate sheet textarea anywhere.
    caret = page.evaluate("""() => { const r = document.querySelector('alice-chat').shadowRoot;
        const t = r.querySelector('textarea[part=textarea]');
        return {focused: r.activeElement === t, end: t.selectionStart === t.value.length};}""")
    assert caret == {"focused": True, "end": True}
    assert page.locator("alice-chat .msg-sheet textarea").count() == 0
    assert not page.locator("alice-chat .msg-sheet").is_visible()
    strip = page.locator("alice-chat .edit-strip")
    assert "Editing" in strip.inner_text() and "Move the dentist" in strip.inner_text()
    assert page.locator("alice-chat [part=btn-send]").inner_text() == "Save"
    _wait(page, lambda: "your edited message in place" in strip.inner_text())
    _shot(page, "edit-delivered")
    ta.fill("Move the dentist to Thursday?")
    _press_send(page)
    _wait(page, lambda: any(c.get("action") == "edit" for c in _calls("mutate")))
    (edit,) = [c for c in _calls("mutate") if c.get("action") == "edit"]
    assert (
        edit["text"] == "Move the dentist to Thursday?" and edit["target"]["id"] == "j1"
    )
    _wait(
        page,
        lambda: any(
            s["text"] == "Move the dentist to Thursday?" for s in _calls("send")
        ),
    )
    strip.wait_for(state="hidden")
    assert ta.input_value() == ""
    assert page.locator("alice-chat [part=btn-send]").inner_text() == "Send"
    assert not _calls("cancel"), "a delivered message is never 'cancelled'"
    _shot(page, "edit-delivered-sent")


def test_edit_queued_leaves_queue_then_send_requeues(page):
    _open_edit(page, "remind me about the vet")
    _wait(page, lambda: len(_calls("cancel")) == 1)
    assert _calls("cancel")[0]["target"]["client_id"] == "c-j2"
    assert WORLD.find({"id": "j2"}) == -1, "server queue entry cancelled"
    _bubble(page, "remind me about the vet").wait_for(state="detached")
    assert _ta(page).input_value() == "Also remind me about the vet"
    strip = page.locator("alice-chat .edit-strip")
    _wait(page, lambda: "Out of the queue" in strip.inner_text())
    assert not _calls("mutate"), (
        "queued edit never needs the mid-turn-blocked mutate path"
    )
    _shot(page, "edit-queued")
    _ta(page).fill("Also remind me about the vet on Monday")
    _press_send(page)
    _wait(
        page,
        lambda: any(
            s["text"] == "Also remind me about the vet on Monday"
            for s in _calls("send")
        ),
    )
    q = page.locator("alice-chat .chat-bubble.queued", has_text="on Monday")
    q.wait_for()
    assert "Queued" in q.inner_text()
    assert not [c for c in _calls("mutate") if c.get("action") != "preview"]
    _shot(page, "edit-queued-requeued")


def test_cancel_restores_draft_and_requeues_original(page):
    _ta(page).fill("half-typed thought")
    _open_edit(page, "remind me about the vet")
    _wait(page, lambda: WORLD.find({"id": "j2"}) == -1)
    assert _ta(page).input_value() == "Also remind me about the vet"
    x = page.locator("alice-chat .edit-strip-x")
    x.tap() if page.profile == "phone" else x.click()
    page.locator("alice-chat .edit-strip").wait_for(state="hidden")
    assert _ta(page).input_value() == "half-typed thought"
    _wait(
        page,
        lambda: any(
            s["text"] == "Also remind me about the vet" for s in _calls("send")
        ),
    )
    page.locator(
        "alice-chat .chat-bubble.queued", has_text="remind me about the vet"
    ).wait_for()


def test_cancel_delivered_edit_restores_draft_without_sending(page):
    _ta(page).fill("my draft")
    _open_edit(page, "Move the dentist")
    page.keyboard.press("Escape")
    page.locator("alice-chat .edit-strip").wait_for(state="hidden")
    assert _ta(page).input_value() == "my draft"
    assert not _calls("send")


def test_queued_delivered_race_falls_back_to_delivered_edit(page):
    WORLD.cancel_mode = "delivered"
    _open_edit(page, "remind me about the vet")
    strip = page.locator("alice-chat .edit-strip")
    _wait(page, lambda: "just before you tapped Edit" in strip.inner_text())
    assert _bubble(page, "remind me about the vet").is_visible()
    _shot(page, "edit-queued-race")
    _ta(page).fill("Also remind me about the vet (edited)")
    _press_send(page)
    _wait(page, lambda: any(c.get("action") == "edit" for c in _calls("mutate")))
    edit = [c for c in _calls("mutate") if c.get("action") == "edit"][0]
    assert edit["target"]["id"] == "j2"


def test_phone_keyboard_keeps_input_and_strip_visible(page):
    """390x844 with a simulated iOS keyboard: the visual viewport shrinks
    and scrolls; the input and the Editing strip must both sit inside it."""
    if page.profile != "phone":
        pytest.skip("phone only")
    _open_edit(page, "remind me about the vet")
    _wait(page, lambda: WORLD.find({"id": "j2"}) == -1)
    page.evaluate("__vvFire({height: 844 - 336, offsetTop: 120})")
    page.wait_for_timeout(400)
    m = page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const box = el => { const b = el.getBoundingClientRect(); return {top: b.top, bottom: b.bottom, h: b.height}; };
      return {ta: box(r.querySelector('textarea[part=textarea]')),
              strip: box(r.querySelector('.edit-strip')),
              kb: document.documentElement.classList.contains('ac-keyboard-open'),
              vv: {top: visualViewport.offsetTop, h: visualViewport.height}};
    }""")
    assert m["kb"], m
    lo, hi = m["vv"]["top"], m["vv"]["top"] + m["vv"]["h"]
    for k in ("ta", "strip"):
        assert m[k]["h"] > 0, m
        assert lo - 0.5 <= m[k]["top"] and m[k]["bottom"] <= hi + 0.5, (k, m)
    if SHOTS:
        page.evaluate(
            "__vvFire({height: 844, offsetTop: 0})"
        )  # screenshot can't see a fake keyboard
        page.wait_for_timeout(200)
        _shot(page, "edit-queued-keyboard-closed")
