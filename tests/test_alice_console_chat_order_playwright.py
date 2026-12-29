"""What the chat shows is in the order of the server's log, live and after opening it again.

A quick conversation held somewhere else (the phone app): his messages reach the page only
through the history, sometimes after the first words of an answer; he interrupts; some of her
turns are silent ("…", which stay visible: he wants to see that she heard it). The history goes through the console's own sort, with a ``datetime`` as
strict as in Python 3.10. All of it local and made up.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import HTMLResponse, StreamingResponse  # noqa: E402
from test_alice_console_chat import Datetime310, main  # noqa: E402

from web_components.alice_chat.mount import mount_alice_chat  # noqa: E402
from web_components.alice_chat.tests import fake_backend  # noqa: E402

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>html, body { margin: 0; height: 100%; }
  alice-chat { height: 100%; display: block; }</style></head><body>
  <alice-chat endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream" poll-ms="60000"></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script></body></html>"""
SHOWN = """() => [...document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble')]
  .filter(e => e.offsetParent !== null).map(e => e.querySelector('.body').textContent.trim())"""


class World:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def add(self, who: str, text: str, s: int, **more) -> None:
        zone = "-0500" if who == "jason" else "-05:00"
        row = {"id": f"r{len(self.rows)}", "from": who, "at": f"2026-12-29T14:{10 + s // 60}:{s % 60:02d}{zone}", "text": text, **more}
        self.rows.append(row | ({"client_id": f"APP-{len(self.rows)}", "input": "voice"} if who == "jason" else {"kind": "reply"}))

    def tell(self, ev: dict) -> None:
        for loop, q in self.queues:
            loop.call_soon_threadsafe(q.put_nowait, ev)

    def draft(self, turn: str, text: str) -> None:
        self.tell({"type": "chat.draft", "turn_id": turn, "reply_index": 0, "text": text})

    def news(self) -> None:
        self.tell({"type": "section.update", "name": "page:chat"})

    @property
    def visible(self) -> list[str]:
        return [r["text"] for r in self.rows]


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(main, "datetime", Datetime310)
    w, app = World(), FastAPI()
    mount_alice_chat(app)

    @app.get("/")
    async def page():
        return HTMLResponse(PAGE)

    @app.get("/api/chat")
    async def chat():
        return {"messages": main._sort_messages_chrono(w.rows)}

    @app.get("/api/chat/stream")
    async def stream():
        async def gen():
            me = (asyncio.get_running_loop(), asyncio.Queue())
            w.queues.append(me)
            try:
                yield 'data: {"type": "snapshot"}\n\n'
                while True:
                    yield f"data: {json.dumps(await me[1].get())}\n\n"
            finally:
                w.queues.remove(me)
        return StreamingResponse(gen(), media_type="text/event-stream")
    return w, app


def test_the_chat_is_in_the_servers_order(world):
    w, app = world
    base, stop = fake_backend.serve(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(viewport={"width": 390, "height": 844})

            def shows(want: list[str]) -> None:
                try:
                    page.wait_for_function(f"(want) => JSON.stringify(({SHOWN})()) === want",
                                           arg=json.dumps(want, separators=(",", ":"), ensure_ascii=False), timeout=5000)
                except sync_api.TimeoutError:
                    assert page.evaluate(SHOWN) == want

            w.add("jason", "one", 0)
            w.add("alice", "answer one", 4)
            page.goto(base)
            shows(["one", "answer one"])
            for n in range(5):                                       # question, a silent turn, question, answer
                t = 10 + 20 * n
                w.add("jason", f"q{n}", t)
                w.add("alice", "…", t + 2, turn_id=f"s{n}", reply_index=0)
                w.add("jason", f"q{n} more", t + 4)
                w.news()
                w.draft(f"s{n}", "…")
                w.draft(f"a{n}", f"answer {n}")                      # while it is being written…
                shows(w.visible + [f"answer {n}"])
                w.add("jason", f"wait {n}", t + 6)                   # …he interrupts, and it is stored after that
                w.add("alice", f"answer {n} cut", t + 8, turn_id=f"a{n}", reply_index=0)
                w.news()
                shows(w.visible)
            before = w.visible
            w.draft("late", "answer before")                         # her first words are here before his question is
            shows([*before, "answer before"])
            w.add("jason", "late question", 200)
            w.add("alice", "answer before his question came", 204, turn_id="late", reply_index=0)
            w.news()
            shows(w.visible)
            assert w.visible[-2] == "late question"
            page.reload()
            shows(w.visible)
            browser.close()
    finally:
        stop()
