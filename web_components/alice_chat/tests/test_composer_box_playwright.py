"""The text box itself: what it asks of the phone keyboard.

LOCAL fake backend only, on every browser that can launch (Chromium, WebKit
with an iPhone profile).
"""

from __future__ import annotations

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402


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
    base, stop = fake_backend.serve(fake_backend.make_app(tmp_path_factory.mktemp("box"), seed=20))
    yield base
    stop()


@pytest.fixture(params=BROWSERS)
def page(request, url):
    with sync_api.sync_playwright() as p:
        browser = getattr(p, request.param).launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        pg = ctx.new_page()
        pg.goto(url + "/")
        pg.locator("alice-chat .chat-bubble").first.wait_for()
        yield pg
        ctx.close()
        browser.close()


def test_keyboard_may_capitalise_and_correct(page):
    box = page.locator("alice-chat textarea")
    assert box.get_attribute("autocapitalize") == "sentences"
    assert box.get_attribute("autocorrect") == "on"
    assert box.get_attribute("spellcheck") == "false"


def test_slash_command_is_sent_as_typed(page):
    # Case doesn't matter to the server either: tests/test_slash_commands.py.
    box = page.locator("alice-chat textarea")
    box.tap()
    page.keyboard.type("/recall barn heat pump")
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/chat")) as req:
        page.locator("alice-chat .btn-primary").tap()
    assert "/recall barn heat pump" in (req.value.post_data or "")
