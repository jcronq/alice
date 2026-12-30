"""A chat stream or a socket that stays open ends when its session is gone, and only then.

A real console and a real status site on this machine, with made-up people: Robin owns the
place, Sam and Kim live there.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import json
import secrets
import sys
import threading
import time
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")
uvicorn = pytest.importorskip("uvicorn")
websockets = pytest.importorskip("websockets")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
try:
    main = importlib.import_module("backend.main")
    principals = importlib.import_module("backend.principals")
    still_here = importlib.import_module("backend.still_here")
    voice = importlib.import_module("backend.voice")
    security = importlib.import_module("backend.security")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

from status_site._sse import SectionBroadcaster  # noqa: E402
from status_site.server import Config, handle_chat, make_server, section_renderers  # noqa: E402
from tests.test_console_conversation import Desk, house, run, until  # noqa: E402,F401

PEOPLE = "principals:\n  robin: {role: owner, primary: true}\n  sam: {role: household}\n  kim: {role: household}\n"


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def quicker(monkeypatch):
    for name, s in (("EVERY_S", 0.1), ("AGAIN_S", 0.05), ("LEAVE_S", 1.0)):
        monkeypatch.setattr(still_here, name, s)


class World:
    def __init__(self, tmp, monkeypatch):
        self.tmp = tmp
        status = tmp / "status"
        status.mkdir()
        (status / "index.md").write_text("# Overview\n")
        self.site = Config(status_dir=status, surface_dir=tmp / "surface", upload_dir=tmp / "up", key="k", port=0,
                           host="127.0.0.1", heartbeat_seconds=0.1)
        self.site.broadcaster = SectionBroadcaster(section_renderers(self.site), tick_seconds=0.05)
        self.site.broadcaster.start()
        self.srv = make_server(self.site)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        (tmp / "key").write_text("k")
        self.files = {p: tmp / "cfg" / ("auth.json" if p == "robin" else f"users/{p}/auth.json") for p in ("robin", "sam", "kim")}
        for p, f in self.files.items():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"username": p, "salt": "eA", "hash": "eA", "session_key": b64(secrets.token_bytes(32))}))
        self.people(PEOPLE)
        monkeypatch.setattr(main, "AUTH_FILE", self.files["robin"])
        monkeypatch.setattr(main, "STATUS_KEY_FILE", tmp / "key")
        monkeypatch.setattr(main, "STATUS_SITE_URL", f"http://127.0.0.1:{self.srv.server_address[1]}")
        monkeypatch.setattr(main, "_CHAT_CLIENT", None)
        monkeypatch.setattr(main, "CHAT_MODE", "statussite")
        monkeypatch.setattr(main, "CHAT_STATUS_DIR", status)
        monkeypatch.setattr(voice, "engines", lambda: (voice.FakeSTT(), None))
        main.app.dependency_overrides.pop(main.require_session, None)
        self.console = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
        threading.Thread(target=self.console.run, daemon=True).start()
        while not self.console.started:
            time.sleep(0.01)
        self.at = f"127.0.0.1:{self.console.servers[0].sockets[0].getsockname()[1]}"

    def people(self, text):
        path = self.tmp / "cfg/principals.yaml"
        new = path.with_name("p.tmp")
        new.write_text(text)
        new.replace(path)
        principals.REGISTRY.clear()

    def cookie(self, p, ttl=3600):
        now = int(time.time())
        key = main._b64d(json.loads(self.files[p].read_text())["session_key"])
        return main._sign_session(key, {"u": p, "p": p, "iat": now, "exp": now + ttl, "nonce": "x", "at": now})

    def revoke(self, p):
        """What "sign out everywhere else" does to every cookie there is."""
        d = json.loads(self.files[p].read_text())
        security.write_private_json(self.files[p], {**d, "session_key": b64(secrets.token_bytes(32))})

    def remove(self, p):
        self.people("".join(line for line in PEOPLE.splitlines(True) if f"  {p}:" not in line))

    def says(self, p, text):
        handle_chat(self.site, {"key": "k", "text": text, **({} if p == "robin" else {"thread": p})})

    def close(self):
        self.console.should_exit = self.console.force_exit = True
        self.site.broadcaster.stop.set()
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def world(tmp_path, monkeypatch):
    quicker(monkeypatch)
    w = World(tmp_path, monkeypatch)
    yield w
    w.close()


class Open:
    """One open chat stream, read in a thread of its own."""

    def __init__(self, w, p, cookie=None):
        self.got, self.ended = [], threading.Event()
        self._c = httpx.Client(base_url=f"http://{w.at}", cookies={main.SESSION_COOKIE: cookie or w.cookie(p)}, timeout=20)
        threading.Thread(target=self._read, daemon=True).start()
        self.wait(lambda: self.got)

    def _read(self):
        with contextlib.suppress(httpx.HTTPError):
            with self._c.stream("GET", "/api/chat/stream") as r:
                assert r.status_code == 200
                for line in r.iter_lines():
                    self.got.append(line)
        self.ended.set()

    def wait(self, what, s=10.0):
        end = time.monotonic() + s
        while not what():
            assert time.monotonic() < end, self.got[-3:]
            time.sleep(0.02)

    def has(self, text):
        return any(text in line for line in self.got)


GOES = {"signed out": lambda w, p: w.revoke(p), "removed": lambda w, p: w.remove(p)}


@pytest.mark.parametrize("p, how", [("sam", "signed out"), ("sam", "removed"), ("robin", "signed out")])
def test_the_chat_stream_ends_with_the_session(world, p, how):
    mine, kims = Open(world, p), Open(world, "kim")
    GOES[how](world, p)
    assert mine.ended.wait(5)
    world.says(p, "AFTER-THAT")
    world.says("kim", "KIMS-OWN")
    kims.wait(lambda: kims.has("KIMS-OWN"))
    assert not mine.has("AFTER-THAT") and not kims.ended.is_set()


def test_a_stream_ends_when_the_session_runs_out_or_the_role_changes(world):
    short, sam = Open(world, "kim", world.cookie("kim", ttl=2)), Open(world, "sam")
    assert short.ended.wait(6) and not sam.ended.is_set()
    # Sam becomes an owner: another set of rights, so a new request has to say so.
    world.people(PEOPLE.replace("sam: {role: household}", "sam: {role: owner}"))
    assert sam.ended.wait(5)


def test_a_normal_session_is_never_cut(world, monkeypatch):
    robin, sam = Open(world, "robin"), Open(world, "sam")
    # Somebody else goes, a file is written, and now and then one can't be read.
    world.remove("kim")
    looks = []
    real = main._session_payload

    def sometimes(cookie):
        looks.append(1)
        return None if len(looks) % 3 == 0 else real(cookie)

    monkeypatch.setattr(main, "_session_payload", sometimes)
    time.sleep(2.0)
    monkeypatch.setattr(main, "_session_payload", real)
    assert len(looks) > 20
    world.says("sam", "STILL-HERE")
    sam.wait(lambda: sam.has("STILL-HERE"))
    assert not robin.ended.is_set() and not sam.ended.is_set()


async def closed(ws, s=5.0):
    async def drain():
        with contextlib.suppress(websockets.ConnectionClosed):
            async for _ in ws:
                pass

    await asyncio.wait_for(drain(), s)
    return ws.close_code


def socket(w, p):
    return websockets.connect(f"ws://{w.at}/api/voice/stream",
                              additional_headers={"Cookie": f"{main.SESSION_COOKIE}={w.cookie(p)}"})


@pytest.mark.parametrize("how", GOES)
def test_the_voice_stream_ends_with_the_session(world, how):
    world.people(PEOPLE.replace("sam: {role: household}", "sam: {role: owner}"))   # only owners may use it

    async def go():
        async with socket(world, "sam") as his, socket(world, "robin") as robins:
            for ws in (his, robins):
                assert json.loads(await ws.recv())["type"] == "settings"
            await asyncio.sleep(0.6)
            assert his.close_code is None                       # looked at several times by now
            GOES[how](world, "sam")
            assert await closed(his) == 1008
            await robins.send(json.dumps({"type": "start", "id": "a"}))
            await asyncio.sleep(0.6)
            assert robins.close_code is None

    asyncio.run(go())


def test_the_conversation_ends_with_the_session(house, monkeypatch):  # noqa: F811
    """Its own tests run without the console's gate; here the gate stands before it."""
    quicker(monkeypatch)
    here, config = {"robin": True, "sam": True}, uvicorn.Config

    def gated(app, **kw):
        return config(security.SecurityMiddleware(
            app, session_ok=lambda c: True, cookie_name="c",
            holder=lambda c, path: who if here.get(who := "robin" if c is None else c) else None), **kw)

    monkeypatch.setattr(uvicorn, "Config", gated)

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await asyncio.sleep(0.6)
            assert c.id and not c.why and c.ws.close_code is None
            here["robin"] = False
            await until(lambda: c.ws.close_code is not None)
            assert c.ws.close_code == 1008

    run(go())


def test_a_handler_that_never_listens_ends_as_well(monkeypatch):
    quicker(monkeypatch)
    monkeypatch.setattr(still_here, "LEAVE_S", 0.1)
    sent, here = [], {"who": "robin"}

    async def app(scope, receive, send):
        while True:
            await send({"type": "websocket.send", "text": "x"})
            await asyncio.sleep(0.01)

    async def send(message):
        sent.append(message)

    async def go():
        check = still_here.StillHere(lambda: here["who"])
        asyncio.get_running_loop().call_later(0.2, here.clear)
        await asyncio.wait_for(still_here.socket_while_here(app, {}, asyncio.Event().wait, send, check), 3)

    asyncio.run(go())
    assert sent[-1] == {"type": "websocket.close", "code": 1008} and len(sent) > 3


def test_what_goes_wrong_in_a_handler_is_still_told():
    async def app(scope, receive, send):
        raise ValueError("x")

    async def go():
        with pytest.raises(ValueError):
            await still_here.socket_while_here(app, {}, None, None, still_here.StillHere(lambda: 1))

    asyncio.run(go())


def test_what_the_console_asks_the_site_by_itself_it_asks_with_the_key(world):
    """Without it a call would think that the site doesn't know calls, and no alert would go out."""
    import asyncio

    world.says("robin", "the walrus is back")

    async def ask():
        return await main._calls_known(), await main._quick_known(), await main.push_recent_rows()

    calls, quick, rows = asyncio.run(ask())
    assert calls and quick and rows[-1]["text"] == "the walrus is back"
