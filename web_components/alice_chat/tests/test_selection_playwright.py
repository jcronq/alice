"""Text somebody has selected in the chat stays selected while messages come in: other
messages, the answer that is being written, its stored text taking the place of the
streamed one, a queued message that is read, a message put where it belongs.

LOCAL fake backend, made-up messages. The answer grows the way the backend sends it:
the whole text so far, again and again.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.request
from pathlib import Path

import pytest

from . import fake_backend

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

# The bubble that holds ``has``, and in it the text ``pick`` (or all of it) selected, as a mouse would.
SELECT = """([has, pick, backward]) => {
  const root = document.querySelector('#ac').shadowRoot;
  const body = [...root.querySelectorAll('.chat-bubble .body')].reverse().find(b => b.textContent.includes(has));
  const at = (n) => {
    const w = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    for (let t; (t = w.nextNode()); n -= t.length) if (n <= t.length) return [t, n];
  };
  const from = body.textContent.indexOf(pick), a = at(from), b = at(from + pick.length);
  getSelection().setBaseAndExtent(...(backward ? [...b, ...a] : [...a, ...b]));
}"""
SHOWN = """(has) => [...document.querySelector('#ac').shadowRoot.querySelectorAll('.chat-bubble:not(.draft) .body')]
  .some(b => b.textContent.includes(has))"""
DRAFT = """(has) => [...document.querySelector('#ac').shadowRoot.querySelectorAll('.chat-bubble.draft .body')]
  .some(b => b.textContent.includes(has))"""


class Chat:
    def __init__(self, base: str, page) -> None:
        self.base, self.page = base, page

    def tell(self, path: str, body: dict) -> None:
        r = urllib.request.Request(self.base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        urllib.request.urlopen(r, timeout=5).read()

    def draft(self, text: str, wait: str) -> None:
        self.tell("/test/draft", {"turn_id": "t1", "text": text})
        self.page.wait_for_function(DRAFT, arg=wait)

    def row(self, wait: str, **row) -> None:
        self.tell("/test/event", {"type": "chat.message", "row": row})
        self.page.wait_for_function(SHOWN, arg=wait)

    def select(self, has: str, pick: str, backward: bool = False) -> None:
        self.page.evaluate(SELECT, [has, pick, backward])
        assert self.selected() == pick

    def selected(self) -> str:
        return self.page.evaluate("() => String(getSelection())")

    def shot(self, name: str) -> None:
        if out := os.environ.get("ALICE_CHAT_SHOTS"):
            self.page.screenshot(path=f"{out}/{name}.png", full_page=True)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        kind = getattr(p, os.environ.get("ALICE_CHAT_BROWSER", "chromium"))
        try:
            b = kind.launch(args=["--no-sandbox", "--disable-dev-shm-usage"] if kind.name == "chromium" else [])
        except sync_api.Error as e:
            pytest.skip(f"{kind.name} unavailable: {e}")
        yield b
        b.close()


@pytest.fixture
def chat(browser):
    base, stop = fake_backend.serve(fake_backend.make_app(Path(tempfile.mkdtemp()), seed=6))
    page = browser.new_page(viewport={"width": 1000, "height": 760})
    page.goto(base)
    page.wait_for_function("() => document.querySelector('#ac')?._marked")
    page.wait_for_function(SHOWN, arg="Earlier message 6")
    page.wait_for_function("() => document.querySelector('#ac')._es?.readyState === 1")
    yield Chat(base, page)
    page.close()
    stop()


def test_in_another_message(chat):
    chat.select("Earlier message 4", "message 4")
    chat.tell("/test/push", {"text": "A new one."})
    chat.page.wait_for_function(SHOWN, arg="A new one.")
    chat.draft("An answer", "An answer")
    chat.draft("An answer that grows", "that grows")
    assert chat.selected() == "message 4"


@pytest.mark.parametrize("backward", [False, True])
def test_in_the_answer_being_written(chat, backward):
    text = "The barn door needs **two new hinges** and a latch."
    chat.draft(text, "a latch")
    chat.select("barn door", "needs two new hinges", backward)
    for more in (" Order them", " Order them today.\n\nThen", " Order them today.\n\nThen we paint."):
        chat.draft(text + more, more.split("\n")[-1].strip())
        assert chat.selected() == "needs two new hinges"
    chat.shot(f"selection-streaming-{'backward' if backward else 'forward'}")
    text += " Order them today.\n\nThen we paint."
    chat.row("we paint", id="final", **{"from": "alice"}, at="2030-01-01T10:00:00Z", text=text, turn_id="t1", reply_index=0)
    assert chat.page.evaluate("() => !document.querySelector('#ac').shadowRoot.querySelector('.draft')")
    assert chat.selected() == "needs two new hinges"
    way = chat.page.evaluate("""() => { const s = document.querySelector('#ac').shadowRoot.getSelection?.() || getSelection();
      const r = document.createRange(); r.setStart(s.anchorNode, s.anchorOffset); r.setEnd(s.focusNode, s.focusOffset);
      return r.collapsed; }""")
    assert way is backward                                  # Shift+arrow goes on at the same end
    chat.shot(f"selection-stored-{'backward' if backward else 'forward'}")


def test_words_that_are_gone_are_not_replaced_by_others(chat):
    chat.draft("One two three four five six", "five six")
    chat.select("three four", "three four")
    chat.draft("Something else entirely, and longer than it was", "Something else")
    assert chat.selected() == ""


def test_with_the_mouse_still_down(chat):
    chat.draft("Alpha beta gamma delta epsilon.", "epsilon")
    box = chat.page.evaluate("""() => { const t = document.querySelector('#ac').shadowRoot.querySelector('.draft .body p').firstChild;
      const r = document.createRange(); r.setStart(t, 6); r.setEnd(t, 16); const b = r.getBoundingClientRect();
      const e = (r.setStart(t, 17), r.setEnd(t, 22), r.getBoundingClientRect());
      return [b.left, b.right, e.right]; }""")
    y = chat.page.locator("alice-chat .draft .body p").bounding_box()
    y = y["y"] + y["height"] / 2
    m = chat.page.mouse
    m.move(box[0] + 1, y)
    m.down()
    m.move(box[1], y, steps=4)
    assert chat.selected() == "beta gamma"
    chat.draft("Alpha beta gamma delta epsilon.\n\nMore", "More")
    y = chat.page.locator("alice-chat .draft .body p").first.bounding_box()
    y = y["y"] + y["height"] / 2
    m.move(box[2], y, steps=4)
    assert chat.selected() == "beta gamma delta"
    chat.draft("Alpha beta gamma delta epsilon.\n\nMore and more", "and more")
    m.up()
    assert chat.selected() == "beta gamma delta"


def test_across_messages(chat):
    chat.draft("The first words of it", "words of it")
    chat.page.evaluate("""() => { const all = [...document.querySelector('#ac').shadowRoot.querySelectorAll('.chat-bubble .body')];
      const t = (b) => document.createTreeWalker(b, NodeFilter.SHOW_TEXT).nextNode();
      getSelection().setBaseAndExtent(t(all.at(-2)), 0, t(all.at(-1)), 9); }""")
    was = chat.selected()
    assert was.startswith("Earlier message 6") and was.endswith("The first")
    chat.draft("The first words of it and more", "and more")
    assert chat.selected() == was


def test_in_a_queued_message_that_is_read(chat):
    row = {"id": "q", "from": "jason", "at": "2030-01-01T10:00:00Z", "text": "Is the barn warm enough?", "client_id": "c-1"}
    chat.row("warm enough", **row, queued=True)
    chat.select("warm enough", "barn warm")
    chat.tell("/test/event", {"type": "chat.message", "row": row | {"queued": False}})
    chat.page.wait_for_function("() => !document.querySelector('#ac').shadowRoot.querySelector('.chat-bubble.queued')")
    assert chat.selected() == "barn warm"


def test_in_a_message_that_is_put_where_it_belongs(chat):
    chat.select("Earlier message 2", "message 2")
    got = chat.page.evaluate("""() => { const ac = document.querySelector('#ac'), log = ac._log;
      const rows = [...ac._rendered.values()].map(e => e._row), el = [...ac._rendered.values()][1];
      log.appendChild(el.cloneNode(true)).remove();
      const [a, b] = [rows[1], rows[2]];
      ac._keepOrder([rows[0], b, a, ...rows.slice(3)]); ac._keepOrder([rows[0], a, b, ...rows.slice(3)]);
      return String(getSelection()); }""")
    assert got == "message 2"


def test_in_the_steps_of_a_turn(chat):
    step = lambda n: {"type": "chat.trace", "turn_id": "t9", "step": {"id": f"s{n}", "kind": "thinking", "text": f"Looking at shelf {n}"}}  # noqa: E731
    chat.tell("/test/event", step(1))
    chat.page.wait_for_selector("alice-chat .trace")
    chat.page.locator("alice-chat .trace summary").click()
    chat.page.wait_for_function("() => document.querySelector('#ac').shadowRoot.querySelector('.trace').textContent.includes('shelf 1')")
    chat.page.evaluate("""() => { const w = document.createTreeWalker(document.querySelector('#ac').shadowRoot.querySelector('.trace'), NodeFilter.SHOW_TEXT);
      let t; while ((t = w.nextNode()) && !t.data.includes('shelf 1')); const i = t.data.indexOf('shelf 1');
      getSelection().setBaseAndExtent(t, i, t, i + 7); }""")
    chat.tell("/test/event", step(2))
    chat.page.wait_for_function("() => document.querySelector('#ac').shadowRoot.querySelector('.trace').textContent.includes('shelf 2')")
    assert chat.selected() == "shelf 1"
