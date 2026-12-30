"""alice-console: two people at one browser, one after the other. What it has kept of the first
isn't there for the second. (The made-up household of tests/isolation_house.py.)"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")
pytest.importorskip("ruamel.yaml")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_house import FILES, WORDS, House, attachment  # noqa: E402

LEFT = "half a sentence of sam's"


@pytest.fixture(scope="module")
def house(tmp_path_factory):
    h = House(tmp_path_factory.mktemp("house"))
    yield h
    h.close()


@pytest.fixture
def browser(house):
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context()

        def sign_in(person: str):
            ctx.clear_cookies()
            ctx.add_cookies([{"name": k, "value": v, "url": house.console, "httpOnly": True, "sameSite": "Strict"}
                             for k, v in house.cookie(person).items()])
            page = ctx.new_page()
            page.goto(house.console + "/")
            page.locator("alice-chat .chat-bubble", has_text=WORDS[person]).first.wait_for()
            return page

        yield sign_in
        b.close()


def test_a_file_of_the_last_one_isnt_in_the_cache(browser):
    get = "async (p) => { const r = await fetch(p); return [r.status, await r.text()]; }"
    path = f"/api/chat/attachments/{attachment('sam')}"
    assert browser("sam").evaluate(get, path) == [200, FILES["sam"].decode()]
    status, text = browser("kim").evaluate(get, path)
    assert status == 404 and FILES["sam"].decode() not in text


KEEP = """async (text) => {
  localStorage.setItem("alice-chat:unsent:console", JSON.stringify({text, at: Date.now()}));
  localStorage.setItem("alice-chat:tx-pending", JSON.stringify({id: null, lines: [{text}]}));
  const db = await new Promise((done) => {
    const q = indexedDB.open("alice-chat-unsent", 1);
    q.onupgradeneeded = () => q.result.createObjectStore("clips");
    q.onsuccess = () => done(q.result);
  });
  const tx = db.transaction("clips", "readwrite");
  tx.objectStore("clips").put({pcm: new Float32Array(16000), rate: 16000}, "alice-chat:unsent:console");
  await new Promise((done) => { tx.oncomplete = done; });
  db.close();
}"""
BOX = "() => document.querySelector('alice-chat').shadowRoot.querySelector('textarea').value"


@pytest.mark.parametrize("after", ["sam", "kim"])
def test_unsent_words_wait_only_for_the_one_who_wrote_them(browser, after):
    page = browser("sam")
    page.evaluate(KEEP, LEFT)
    page.close()
    page = browser(after)
    clip = page.locator("alice-chat .unsent-clip")
    if after == "sam":
        page.wait_for_function(f"{BOX.replace('() => ', '(t) => ')} === t", arg=LEFT)
        clip.wait_for(state="visible")
        return
    page.wait_for_timeout(1500)
    assert page.evaluate(BOX) == "" and clip.is_hidden()
    assert LEFT not in page.evaluate("() => JSON.stringify({...localStorage})")


def test_signing_out_names_this_browsers_alerts(browser):
    """The server then forgets them (test_alice_console_isolation_data.py)."""
    page = browser("robin")
    page.evaluate("() => { window.consolePushEndpoint = async () => 'https://web.push.apple.com/here'; }")
    page.locator("#profileBtn").click()
    with page.expect_request("**/logout") as req:
        page.locator("#logoutBtn").click()
    assert req.value.post_data_json == {"endpoint": "https://web.push.apple.com/here"}
    page.wait_for_url("**/login")
