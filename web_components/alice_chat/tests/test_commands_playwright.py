"""Typing "/" lists the slash commands; picking one fills the text box.

LOCAL fake backend only, with the real command list, on every browser that
can launch (Chromium, and WebKit in CI).
"""

from __future__ import annotations

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from alice_speaking.slash_commands import SLICE1_VERBS  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

VERBS = ["/" + c.verb for c in SLICE1_VERBS]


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

PHONE = {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    base, stop = fake_backend.serve(fake_backend.make_app(tmp_path_factory.mktemp("cmd"), seed=20))
    yield base
    stop()


@pytest.fixture(scope="module", params=BROWSERS)
def browser(request):
    with sync_api.sync_playwright() as p:
        b = getattr(p, request.param).launch()
        yield b
        b.close()


@pytest.fixture
def open_page(browser, url):
    contexts = []

    def go(query="?commands=1", **options):
        ctx = browser.new_context(**options)
        contexts.append(ctx)
        pg = ctx.new_page()
        pg.sends = []
        pg.on("request", lambda r: pg.sends.append(r.post_data) if r.method == "POST" else None)
        pg.goto(url + "/" + query)
        pg.locator("alice-chat .chat-bubble").first.wait_for()
        return pg

    yield go
    for ctx in contexts:
        ctx.close()


def box(page):
    return page.locator("alice-chat textarea")


def listed(page) -> list[str]:
    return page.locator("alice-chat .cmd-list:not([hidden]) .cmd-name").all_inner_texts()


def start(page, text="/"):
    """Type ``text`` and wait for the list."""
    box(page).click()
    page.keyboard.type(text)
    page.locator("alice-chat .cmd-item").first.wait_for()


def focused(page) -> bool:
    return page.evaluate("() => document.activeElement?.shadowRoot?.activeElement?.tagName === 'TEXTAREA'")


def test_slash_lists_everything_and_typing_narrows(open_page):
    page = open_page()
    start(page)
    assert listed(page) == VERBS
    for c in SLICE1_VERBS:
        assert page.locator("alice-chat .cmd-help", has_text=c.help).count() == 1
    page.keyboard.type("RE")
    assert listed(page) == ["/recall", "/remember"]
    page.keyboard.type("zz")
    assert listed(page) == []


@pytest.mark.parametrize("text", ["//", "//hello", "/home/x", "/recall barn", " /", "hi /", "1/2"])
def test_other_text_with_a_slash_has_no_list(open_page, text):
    page = open_page()
    start(page)  # the list is loaded, and closes again
    page.keyboard.press("Backspace")
    assert listed(page) == []
    page.keyboard.type(text)
    assert listed(page) == []


def test_tap_fills_in_and_keeps_the_keyboard(open_page):
    page = open_page(**PHONE)
    box(page).tap()
    page.keyboard.type("/")
    page.locator("alice-chat .cmd-item").first.wait_for()
    page.evaluate("""() => { window.blurs = 0; document.querySelector('alice-chat').shadowRoot
      .querySelector('textarea').addEventListener('blur', () => window.blurs++); }""")
    page.locator("alice-chat .cmd-item", has_text="/recall").tap()
    assert box(page).input_value() == "/recall "
    assert listed(page) == []
    page.keyboard.type("barn")
    assert box(page).input_value() == "/recall barn"
    assert page.evaluate("() => window.blurs") == 0 and focused(page)
    assert page.sends == []


def test_command_without_text_is_ready_to_send(open_page):
    page = open_page(**PHONE)
    box(page).tap()
    page.keyboard.type("/")
    page.locator("alice-chat .cmd-item", has_text="/status").tap()
    assert box(page).input_value() == "/status" and listed(page) == []
    assert page.sends == []
    with page.expect_request(lambda r: r.method == "POST") as sent:
        page.locator("alice-chat .btn-primary").tap()
    assert '"/status"' in sent.value.post_data


def test_tap_outside_closes(open_page):
    page = open_page(**PHONE)
    start(page)
    page.touchscreen.tap(195, 60)
    page.wait_for_function(
        "() => document.querySelector('alice-chat').shadowRoot.querySelector('.cmd-list').hidden")
    assert box(page).input_value() == "/"


def test_keys(open_page):
    page = open_page(viewport={"width": 1100, "height": 760})
    start(page)
    current = page.locator('alice-chat .cmd-item[aria-selected="true"] .cmd-name')
    assert current.inner_text() == VERBS[0]
    page.keyboard.press("ArrowUp")
    assert current.inner_text() == VERBS[-1]
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    assert current.inner_text() == VERBS[1]
    page.keyboard.press("Tab")
    assert box(page).input_value() == VERBS[1] and focused(page)
    box(page).fill("")
    page.keyboard.type("/rec")
    page.keyboard.press("Enter")
    assert box(page).input_value() == "/recall "
    assert page.sends == []
    # The list is closed: Enter sends again, Shift+Enter makes a new line.
    page.keyboard.type("barn")
    page.keyboard.press("Shift+Enter")
    page.keyboard.type("heat pump")
    with page.expect_request(lambda r: r.method == "POST") as sent:
        page.keyboard.press("Enter")
    assert "/recall barn\\nheat pump" in sent.value.post_data


def test_a_command_typed_out_goes_with_one_enter(open_page):
    page = open_page()
    start(page, "/status")
    with page.expect_request(lambda r: r.method == "POST") as sent:
        page.keyboard.press("Enter")
    assert '"/status"' in sent.value.post_data


def test_escape_closes_until_the_slash_is_typed_anew(open_page):
    page = open_page()
    start(page)
    page.keyboard.press("Escape")
    assert listed(page) == [] and box(page).input_value() == "/"
    page.keyboard.type("re")
    assert listed(page) == []
    box(page).fill("")
    page.keyboard.type("/")
    assert listed(page) == VERBS


def test_no_list_without_the_attribute_or_when_refused(open_page):
    page = open_page("")
    box(page).click()
    page.keyboard.type("/")
    page.wait_for_timeout(300)
    assert listed(page) == []
    page = open_page()
    page.route("**/api/chat/commands", lambda r: r.fulfill(status=403, json={"detail": "no"}))
    box(page).click()
    page.keyboard.type("/")
    page.wait_for_timeout(300)
    assert listed(page) == []


@pytest.mark.parametrize("size", [(390, 844), (390, 420), (320, 300), (844, 240), (1100, 760)])
def test_list_stays_in_the_thread_above_the_box(open_page, size):
    """The short ones are phones with the keyboard up."""
    page = open_page(viewport={"width": size[0], "height": size[1]}, is_mobile=size[0] < 1000,
                     has_touch=size[0] < 1000)
    start(page)
    lst = page.locator("alice-chat .cmd-list").bounding_box()
    text = box(page).bounding_box()
    assert lst["y"] >= 0 and lst["x"] >= 0 and lst["x"] + lst["width"] <= size[0]
    assert lst["y"] + lst["height"] <= text["y"]
    assert text["y"] + text["height"] <= size[1]
    assert lst["height"] >= 44
    # The last one can be reached.
    page.keyboard.press("ArrowUp")
    last = page.locator("alice-chat .cmd-item").last.bounding_box()
    assert last["y"] >= lst["y"] - 1 and last["y"] + last["height"] <= lst["y"] + lst["height"] + 1
