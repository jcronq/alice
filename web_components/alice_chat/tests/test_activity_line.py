"""The "what Alice is doing" line at the top of the chat.

Pure rules under node, then the real element in a browser against the LOCAL
fake backend. ``ALICE_CHAT_SHOTS=<dir>`` saves screenshots.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

HELPERS = Path(__file__).resolve().parent.parent / "src" / "chat-helpers.js"
SHOTS = os.environ.get("ALICE_CHAT_SHOTS")


def _js(expr: str):
    code = f"import * as h from {json.dumps(HELPERS.as_uri())}; console.log(JSON.stringify({expr}));"
    out = subprocess.run(
        ["node", "--input-type=module", "-e", code], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@needs_node
def test_time_counts_on_the_servers_clock():
    # The device clock is a day off; 5 s have passed since the event arrived.
    v = _js("h.activityView({state:'working', text:'Reading files', now:1000, since:940,"
            " jobs:[{text:'A', since:400}, {since:1}]}, {now: 86405000, at: 86400000})")
    assert v == {"state": "working", "text": "Reading files", "time": "1m 5s",
                 "jobs": [{"text": "A", "time": "10m 5s"}]}


@needs_node
def test_nothing_old_is_ever_current():
    ev = "{state:'working', text:'Reading files', now:1000, since:940}"
    for lost, text in ((0, "Checking what Alice is doing…"), (60000, "Can't tell what Alice is doing right now")):
        assert _js(f"h.activityView({ev}, {{now: 9, at: 1, lostFor: {lost}}})") == {
            "state": "unknown", "text": text, "time": "", "jobs": []}
    assert _js("[h.activityLost({now: 26000, at: 500}), h.activityLost({now: 20000, at: 500}),"
               " h.activityLost({now: 20000, at: 19000, errAt: 16000}), h.activityLost({now: 5})]") == [
        True, False, True, True]


@needs_node
def test_hidden_until_asked_for_or_known():
    assert _js("[h.activityView(null, {now: 1}), h.activityView({state:'unknown', text:'', now: 1}, {now: 1}),"
               " h.activityView(null, {now: 1, lostFor: 0, expected: true}).text]") == [
        None, None, "Checking what Alice is doing…"]


@needs_node
def test_offline_says_when_she_was_last_seen():
    v = _js("h.activityView({state:'offline', text:\"Alice isn't responding\", now:1000, since:880}, {now: 1, at: 1})")
    assert v["time"] == "last seen 2m 0s ago"


# ── browser ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module", params=["phone", "desktop"])
def page(request, tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    pytest.importorskip("uvicorn")
    from web_components.alice_chat.tests import fake_backend

    url, stop = fake_backend.serve(fake_backend.make_app(tmp_path_factory.mktemp("s"), seed=30))
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            stop()
            pytest.skip(f"chromium can't launch: {e}")
        phone = request.param == "phone"
        ctx = b.new_context(
            viewport={"width": 390, "height": 844} if phone else {"width": 1440, "height": 900},
            is_mobile=phone, has_touch=phone)
        pg = ctx.new_page()
        pg.kind = request.param
        # Lets a test jump ahead in time.
        pg.add_init_script("{const r = Date.now.bind(Date); window.__skew = 0; Date.now = () => r() + window.__skew;}")
        pg.goto(url + "/")
        pg.locator("alice-chat .chat-bubble").first.wait_for()
        pg.url_base = url
        yield pg
        b.close()
    stop()


def _push(pg, **ev):
    pg.request.post(pg.url_base + "/test/event", data={"type": "alice.activity", "now": time.time(), **ev})


def _shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"activity-{pg.kind}-{name}.png"), full_page=True)


def test_line_jobs_long_text_and_silence(page):
    line, text = page.locator("alice-chat .activity"), page.locator("alice-chat .activity-text")
    assert line.is_hidden()  # this host didn't ask for it and nothing came yet

    _push(page, state="working", text="Checking the power readings", since=time.time() - 65,
          jobs=[{"text": "Fixing the MUD take button", "since": time.time() - 600},
                {"text": "<img src=x onerror=alert(1)>", "since": None}])
    line.wait_for()
    assert text.inner_text() == "Checking the power readings"
    assert page.locator("alice-chat .activity-line .activity-time").inner_text().startswith("1m ")
    jobs = page.locator("alice-chat .activity-jobs li")
    assert jobs.first.is_hidden()
    page.locator("alice-chat .activity-line").click()
    assert jobs.count() == 2 and jobs.first.is_visible()
    assert "10m" in jobs.first.inner_text()
    assert page.locator("alice-chat .activity-jobs img").count() == 0  # text, never markup
    _shot(page, "jobs")
    page.locator("alice-chat .activity-line").click()

    long = "Comparing the temperatures of every room with yesterday's readings and the weather outside today"
    _push(page, state="working", text=long, since=time.time() - 7300, jobs=[{"text": long, "since": time.time()}])
    page.wait_for_function(
        "document.querySelector('alice-chat').shadowRoot.querySelector('.activity-text').textContent.startsWith('Comparing')")
    _shot(page, "long")
    box = line.bounding_box()
    assert box["height"] <= 48, "one line until it's tapped"
    page.locator("alice-chat .activity-line").click()
    assert text.evaluate("e => e.scrollWidth <= e.clientWidth"), "tapped: all of it"
    _shot(page, "long-open")
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    page.locator("alice-chat .activity-line").click()

    _push(page, state="idle", text="Idle", since=time.time() - 5)
    page.wait_for_function(
        "document.querySelector('alice-chat').shadowRoot.querySelector('.activity-text').textContent === 'Idle'")
    assert page.locator("alice-chat .activity-more").is_hidden()

    _push(page, state="working", text="Reading files", since=time.time())
    page.evaluate("window.__skew += 30000")  # 30 s without a word
    page.wait_for_function(
        "document.querySelector('alice-chat').shadowRoot.querySelector('.activity-text').textContent.startsWith('Checking what')")
    page.evaluate("window.__skew += 30000")
    page.wait_for_function(
        "document.querySelector('alice-chat').shadowRoot.querySelector('.activity-text').textContent.startsWith(\"Can't tell\")")
    assert line.get_attribute("data-state") == "unknown"
    _shot(page, "lost")
