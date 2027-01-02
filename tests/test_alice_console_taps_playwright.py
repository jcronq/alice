"""What a tap does in the app, in a browser: a picture in a waiting task opens large and leaves the
chat alone, and closing the menus says nothing about other things that fold out on the page.

A console of its own on a free port, in front of a made-up status site.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
Image = pytest.importorskip("PIL.Image")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console/scripts"))

import verify_local_backends as vlb  # noqa: E402
import verify_live_pages as vlp  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402
from verify_chat_stream import PASSWORD  # noqa: E402

CARDS = [
    {"id": "ask-1", "kind": "ask", "title": "Pick a colour for the shed", "when": "2h",
     "detailsExcerpt": "Green or blue?\n\n![The shed](assets/shed.png)\n\n[![Linked](assets/shed.png)](https://example.com/shed)"},
    {"id": "ask-2", "kind": "ask", "title": "A picture that is gone", "when": "3h", "detailsExcerpt": "![Gone](assets/gone.png)"},
    {"id": "ask-3", "kind": "ask", "title": "Its full address", "when": "4h", "detailsExcerpt": "![Whole](/api/nav/asset/shed.png)"},
]


@pytest.fixture(scope="module")
def console(tmp_path_factory):
    root = tmp_path_factory.mktemp("console")
    status = root / "status"
    (status / "assets").mkdir(parents=True)
    vlp.write_pages(status, [])
    Image.new("RGB", (900, 600), "#4a7c59").save(status / "assets/shed.png")
    app = vlp.console_status_app(status)
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/api/events"]

    @app.get("/api/events")
    async def events(k: str = ""):
        snap = {"type": "snapshot", "ts": datetime.now(timezone.utc).isoformat(), "sections": {
            "your_todo": {"your_todo_cards": CARDS, "your_todo_md": "", "external_todos_md": "", "prs": [], "design_review": []},
            "in_flight": {"running": [], "pipeline": [], "surfaces": []}, "blocked": {"rows": []},
            "done_today": {"prs": [], "asks_resolved": []}}}
        return StreamingResponse(iter([f"data: {json.dumps(snap)}\n\n"]), media_type="text/event-stream")

    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(app, ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    (root / "bin").mkdir()
    proc, base = vlb.start_console(root, "statussite", ports, root / "bin")
    yield base
    proc.terminate()
    proc.wait(10)


@pytest.fixture(params=["desktop", "phone"])
def page(console, request):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        except sync_api.Error as e:
            pytest.skip(f"chromium unavailable: {e}")
        phone = {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}
        pg = browser.new_context(**(phone if request.param == "phone" else {"viewport": {"width": 1440, "height": 900}})).new_page()
        pg.kind = request.param
        pg.goto(f"{console}/login")
        pg.fill("#username", "jason")
        pg.fill("#password", PASSWORD)
        pg.click('.login-form button[type="submit"]')
        pg.wait_for_selector("#profileBtn")
        pg.wait_for_function("() => document.body.dataset.tab")                  # started: a tap before that is lost
        yield pg
        browser.close()


def shot(page, name: str) -> None:
    if out := os.environ.get("ALICE_CHAT_SHOTS"):
        page.screenshot(path=f"{out}/{name}-{page.kind}.png", full_page=True)


def tasks(page) -> None:
    page.click(f'{"#bottomBar" if page.kind == "phone" else "#tabs"} [data-tab="tasks"]')


@pytest.mark.parametrize("name", ["Whole", "The shed"])
def test_a_picture_in_a_task_opens(page, name):
    tab = "() => document.body.dataset.tab"
    tasks(page)
    pic = page.locator(f'#woyList img[alt="{name}"]')
    page.wait_for_function("""(name) => { const i = document.querySelector(`#woyList img[alt="${name}"]`);
      i?.scrollIntoView({block: "center"}); return i?.naturalWidth === 900; }""", arg=name, timeout=8000)
    shot(page, "task-picture")
    pic.click()
    assert page.evaluate(tab) == "tasks"
    big = page.locator("#imgLightbox img")
    big.wait_for(state="visible", timeout=2000)
    assert big.get_attribute("alt") == name
    shot(page, "task-picture-open")
    big.click()
    assert page.locator("#imgLightbox").is_hidden() and page.evaluate(tab) == "tasks"
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")


def test_the_rest_of_a_card_does_what_it_did(page):
    tab = "() => document.body.dataset.tab"
    tasks(page)
    card = page.locator('#woyList .task-card[data-id="ask-1"]')
    with page.context.expect_page() as other:                                  # a picture that is a link stays one
        card.locator('img[alt="Linked"]').click()
    other.value.close()
    assert page.locator("#imgLightbox").is_hidden() and page.evaluate(tab) == "tasks"

    for where, title in ((card.locator(".task-title"), "Pick a colour"), (page.locator('#woyList img[alt="Gone"]'), "that is gone")):
        tasks(page)                                                            # the title, and a picture that can't be shown
        where.click()
        page.wait_for_function("() => document.body.dataset.tab === 'chat'")
        assert title in page.locator("alice-chat .about-strip").inner_text()


def test_closing_the_menus_leaves_the_rest_alone(page):
    expanded = "(s) => document.querySelector(s).getAttribute('aria-expanded')"
    page.click("#profileBtn")
    assert page.evaluate(expanded, "#profileBtn") == "true"
    page.click('#profileMenu [data-tab="secrets"]')
    assert page.evaluate(expanded, "#profileBtn") == "false"
    head = page.locator(".sec-head").first
    head.click()
    page.wait_for_selector('.sec-head[aria-expanded="true"]')
    page.keyboard.press("Escape")                                              # closes the menus
    page.wait_for_timeout(100)
    assert page.locator('.sec-head[aria-expanded="true"]').count() == 1
    page.click("#profileBtn")
    assert page.locator('.sec-head[aria-expanded="true"]').count() == 1
    page.keyboard.press("Escape")
    assert page.evaluate(expanded, "#profileBtn") == "false" and page.locator("#profileMenu").is_hidden()
