"""alice-llm-proxy — alias routing, streaming passthrough, disconnects,
request logging, slot affinity. Runs against a fake llama-server; every
prompt here is synthetic."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

_APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-llm-proxy"
sys.path.insert(0, str(_APP_DIR))
try:
    uvicorn = importlib.import_module("uvicorn")
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse

    proxy_app = importlib.import_module("alice_llm_proxy.app")
    affinity = importlib.import_module("alice_llm_proxy.affinity")
    config_mod = importlib.import_module("alice_llm_proxy.config")
    auth_mod = importlib.import_module("alice_llm_proxy.auth")
except ImportError as e:  # pragma: no cover
    pytest.skip(f"alice-llm-proxy deps missing: {e}", allow_module_level=True)

KEY = "sk-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}


# ───────────────────────── fake llama-server ─────────────────────────


class FakeLlama:
    def __init__(self) -> None:
        self.received: list[dict] = []
        self.slots_busy = [False, False]
        self.cancelled = threading.Event()
        self.app = FastAPI()
        app = self.app

        @app.get("/slots")
        async def slots():
            return [
                {"id": i, "id_task": 1, "is_processing": b, "n_prompt_tokens": 10}
                for i, b in enumerate(self.slots_busy)
            ]

        @app.post("/v1/chat/completions")
        async def chat(request: Request):
            body = await request.json()
            self.received.append(body)
            mode = body.get("x_mode")
            if mode == "fail":
                return JSONResponse(
                    {"error": {"message": "context size exceeded", "type": "x"}},
                    status_code=400,
                )
            if mode == "slow_nonstream":
                for _ in range(100):
                    if await request.is_disconnected():
                        self.cancelled.set()
                        return JSONResponse({})
                    await asyncio.sleep(0.05)
                return JSONResponse({})
            if body.get("stream"):
                n = int(body.get("x_chunks", 3))
                delay = float(body.get("x_delay", 0.0))

                async def gen():
                    try:
                        yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
                        for i in range(n):
                            await asyncio.sleep(delay)
                            chunk = {"choices": [{"delta": {"content": f"t{i} "}}]}
                            yield f"data: {json.dumps(chunk)}\n\n".encode()
                        fin = {
                            "choices": [{"delta": {}, "finish_reason": "stop"}],
                            "usage": {
                                "prompt_tokens": 40,
                                "completion_tokens": n,
                                "prompt_tokens_details": {"cached_tokens": 30},
                            },
                            "timings": {"cache_n": 30, "prompt_n": 10},
                        }
                        yield f"data: {json.dumps(fin)}\n\n".encode()
                        yield b"data: [DONE]\n\n"
                    except asyncio.CancelledError:
                        self.cancelled.set()
                        raise

                return StreamingResponse(gen(), media_type="text/event-stream")
            return {
                "id": "x",
                "model": body.get("model"),
                "choices": [
                    {"message": {"role": "assistant", "content": "synthetic ok"}}
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 8},
                },
                "timings": {"cache_n": 8, "prompt_n": 4, "prompt_ms": 20.0},
            }

        @app.post("/v1/embeddings")
        async def emb(request: Request):
            body = await request.json()
            self.received.append(body)
            return {"data": [{"embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 3}}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _Server:
    def __init__(self, app) -> None:
        self.port = _free_port()
        cfg = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on"
        )
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(5)


@pytest.fixture
def stack(tmp_path):
    fake = FakeLlama()
    with _Server(fake.app) as up:
        raw = {
            "backends": {
                "swift": {
                    "url": f"http://127.0.0.1:{up.port}",
                    "model": "upstream-swift",
                    "slots": 2,
                    "affinity": True,
                },
                "embed": {"url": f"http://127.0.0.1:{up.port}", "model": "up-embed"},
            },
            "models": [
                {"name": "swift-listed", "backend": "swift", "listed": True},
                {"name": "qwen-local", "backend": "swift"},
                {"name": "emb", "backend": "embed"},
            ],
            "clients": {"127.0.0.1": "aimax-local"},
            "affinity": {"wait_s": 0.3, "poll_s": 0.05},
        }
        cfg = config_mod.parse_config(raw)
        app = proxy_app.create_app(
            cfg=cfg,
            data_dir=tmp_path / "data",
            master_key=KEY,
            auth_file=tmp_path / "auth.json",
            public_url="http://proxy.test",
        )
        with _Server(app) as px:
            yield fake, f"http://127.0.0.1:{px.port}", app, tmp_path


def _chat(**kw):
    body = {
        "model": "qwen-local",
        "messages": [
            {"role": "system", "content": "synthetic system A"},
            {"role": "user", "content": "synthetic hello"},
        ],
    }
    body.update(kw)
    return body


def _wait_status(base, rid, want, timeout=5.0):
    deadline = time.time() + timeout
    row = None
    while time.time() < deadline:
        row = httpx.get(f"{base}/api/v1/requests/{rid}/meta").json()
        if row.get("status") == want:
            return row
        time.sleep(0.05)
    raise AssertionError(f"status never became {want}: {row}")


# ───────────────────────── routing + auth ─────────────────────────


def test_models_lists_only_listed_entries(stack):
    _, base, *_ = stack
    r = httpx.get(f"{base}/v1/models", headers=AUTH)
    assert r.status_code == 200
    assert [m["id"] for m in r.json()["data"]] == ["swift-listed"]
    seen = httpx.get(f"{base}/api/v1/clients").json()["clients"]["127.0.0.1"]
    assert seen["client_name"] == "aimax-local"
    assert seen["endpoints"]["models"]["count"] == 1


def test_auth_required_like_litellm(stack):
    _, base, *_ = stack
    assert httpx.get(f"{base}/v1/models").status_code == 401
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat())
    assert r.status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert httpx.get(f"{base}/v1/models", headers=bad).status_code == 401


def test_alias_routes_and_rewrites_model(stack):
    fake, base, *_ = stack
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=AUTH)
    assert r.status_code == 200
    assert r.headers["x-request-id"]
    assert fake.received[-1]["model"] == "upstream-swift"
    # no /v1 prefix works too (LiteLLM accepts both)
    r2 = httpx.post(f"{base}/chat/completions", json=_chat(), headers=AUTH)
    assert r2.status_code == 200


def test_unknown_model_400(stack):
    _, base, *_ = stack
    r = httpx.post(
        f"{base}/v1/chat/completions", json=_chat(model="nope"), headers=AUTH
    )
    assert r.status_code == 400
    assert "swift-listed" in r.json()["error"]["message"]


def test_embeddings_passthrough_no_slot(stack):
    fake, base, *_ = stack
    r = httpx.post(
        f"{base}/v1/embeddings", json={"model": "emb", "input": "syn"}, headers=AUTH
    )
    assert r.status_code == 200
    assert fake.received[-1]["model"] == "up-embed"
    assert "id_slot" not in fake.received[-1]
    row = _wait_status(base, r.headers["x-request-id"], "ok")
    assert row["prompt_tokens"] == 3 and row["slot"] is None


def test_upstream_error_passthrough_and_logged(stack):
    _, base, *_ = stack
    r = httpx.post(
        f"{base}/v1/chat/completions", json=_chat(x_mode="fail"), headers=AUTH
    )
    assert r.status_code == 400
    row = _wait_status(base, r.headers["x-request-id"], "error")
    assert row["http_status"] == 400
    assert "context size exceeded" in row["error"]


# ───────────────────────── logging ─────────────────────────


def test_a_client_can_ask_that_the_text_is_not_kept(stack):
    _, base, app, data = stack
    for stream in (False, True):
        r = httpx.post(
            f"{base}/v1/chat/completions",
            json=_chat(stream=stream),
            headers={**AUTH, "x-alice-store": "off"},
        )
        rid = r.headers["x-request-id"]
        assert _wait_status(base, rid, "ok")["prompt_tokens"]
        assert app.state.proxy.store.get_bodies(rid) is None
    for f in (data / "data").glob("bodies.db*"):
        assert b"synthetic" not in f.read_bytes()


def test_nonstream_logging_fields(stack):
    _, base, app, _ = stack
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=AUTH)
    rid = r.headers["x-request-id"]
    row = _wait_status(base, rid, "ok")
    assert row["alias"] == "qwen-local"
    assert row["backend"] == "swift"
    assert row["client_name"] == "aimax-local"
    assert row["prompt_tokens"] == 12
    assert row["completion_tokens"] == 2
    assert row["cached_tokens"] == 8
    assert row["slot"] in (0, 1)
    assert row["start_ts"] <= row["dispatch_ts"] <= row["end_ts"]
    assert row["first_token_ts"] is not None
    assert row["viewer_url"] == f"http://proxy.test/requests/{rid}"
    # bodies are stored separately; metadata DB never holds content
    store = app.state.proxy.store
    assert store.get_bodies(rid)["request_body"] is not None
    assert b"synthetic ok" in store.get_bodies(rid)["response_body"]
    meta_db = (stack[3] / "data" / "meta.db").read_bytes()
    assert b"synthetic hello" not in meta_db
    # recent API is metadata only
    rec = httpx.get(f"{base}/api/v1/requests/recent").json()["rows"]
    assert rec[0]["request_id"] == rid
    assert "synthetic" not in json.dumps(rec)


# ───────────────────────── streaming ─────────────────────────


def test_streaming_is_unbuffered_and_logged(stack):
    _, base, *_ = stack
    body = _chat(stream=True, x_chunks=4, x_delay=0.3)
    t0 = time.time()
    arrivals = []
    with httpx.stream(
        "POST", f"{base}/v1/chat/completions", json=body, headers=AUTH, timeout=10
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        rid = r.headers["x-request-id"]
        for chunk in r.iter_raw():
            if b"t0" in chunk or b"t1" in chunk:
                arrivals.append(time.time() - t0)
    total = time.time() - t0
    # first content chunk long before the stream ended → not buffered
    assert arrivals and arrivals[0] < total - 0.5
    row = _wait_status(base, rid, "ok")
    assert row["stream"] == 1
    assert row["prompt_tokens"] == 40
    assert row["completion_tokens"] == 4
    assert row["cached_tokens"] == 30
    assert row["first_token_ts"] > row["dispatch_ts"]


def test_streaming_client_disconnect_cancels_upstream(stack):
    fake, base, *_ = stack
    body = _chat(stream=True, x_chunks=50, x_delay=0.1)
    with httpx.stream(
        "POST", f"{base}/v1/chat/completions", json=body, headers=AUTH, timeout=10
    ) as r:
        rid = r.headers["x-request-id"]
        for chunk in r.iter_raw():
            if b"t1" in chunk:
                break
    assert fake.cancelled.wait(5), "upstream stream was not cancelled"
    row = _wait_status(base, rid, "cancelled")
    assert row["error"] == "client disconnected"
    # slot released
    pool = stack[2].state.proxy.pools["swift"]
    assert sum(pool.inflight) == 0


def test_nonstream_client_disconnect_cancels_upstream(stack):
    fake, base, app, _ = stack
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(
            f"{base}/v1/chat/completions",
            json=_chat(x_mode="slow_nonstream"),
            headers=AUTH,
            timeout=httpx.Timeout(5.0, read=0.5),
        )
    assert fake.cancelled.wait(5), "upstream non-stream request was not cancelled"
    deadline = time.time() + 5
    while time.time() < deadline and app.state.proxy.inflight:
        time.sleep(0.05)
    assert not app.state.proxy.inflight
    rows = httpx.get(f"{base}/api/v1/requests/recent").json()["rows"]
    assert rows[0]["status"] == "cancelled"


def test_inflight_api_exposes_slot_and_phase(stack):
    _, base, *_ = stack
    body = _chat(stream=True, x_chunks=10, x_delay=0.2)
    seen = {}

    def run():
        with httpx.stream(
            "POST", f"{base}/v1/chat/completions", json=body, headers=AUTH, timeout=10
        ) as r:
            seen["rid"] = r.headers["x-request-id"]
            for _ in r.iter_raw():
                pass

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 5
    rows = []
    while time.time() < deadline:
        rows = httpx.get(f"{base}/api/v1/requests/inflight").json()["rows"]
        if rows and rows[0]["phase"] == "generating":
            break
        time.sleep(0.05)
    t.join()
    assert rows and rows[0]["phase"] == "generating"
    assert rows[0]["slot"] in (0, 1)
    assert rows[0]["backend_port"] is not None
    assert rows[0]["request_id"] == seen["rid"]
    assert "messages" not in json.dumps(rows)


# ───────────────────────── affinity (via proxy) ─────────────────────────


def test_affinity_pins_conversation_and_separates_aux(stack):
    fake, base, *_ = stack
    long_conv = _chat()
    aux = _chat(
        messages=[
            {"role": "system", "content": "synthetic title generator"},
            {"role": "user", "content": "x"},
        ]
    )
    httpx.post(f"{base}/v1/chat/completions", json=long_conv, headers=AUTH)
    s_main = fake.received[-1]["id_slot"]
    # report a big cache for the main conversation
    httpx.post(f"{base}/v1/chat/completions", json=long_conv, headers=AUTH)
    assert fake.received[-1]["id_slot"] == s_main
    for _ in range(3):
        httpx.post(f"{base}/v1/chat/completions", json=aux, headers=AUTH)
        assert fake.received[-1]["id_slot"] != s_main
    httpx.post(f"{base}/v1/chat/completions", json=long_conv, headers=AUTH)
    assert fake.received[-1]["id_slot"] == s_main


def test_affinity_off_header_lets_server_choose(stack):
    fake, base, *_ = stack
    h = dict(AUTH, **{"X-Alice-Affinity": "off"})
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=h)
    assert r.status_code == 200
    assert "id_slot" not in fake.received[-1]


def test_affinity_falls_back_when_sticky_slot_externally_busy(stack):
    fake, base, *_ = stack
    httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=AUTH)
    s = fake.received[-1]["id_slot"]
    fake.slots_busy[s] = True  # someone else (e.g. LiteLLM traffic) on it
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=AUTH)
    assert fake.received[-1]["id_slot"] == 1 - s
    row = _wait_status(base, r.headers["x-request-id"], "ok")
    assert row["affinity"] == "moved"


# ───────────────────────── backend restarts, leaks ─────────────────────────


class RestartableLlama:
    """Bare-socket llama-server that can die in mid-stream and come back on
    the same port. Task ids start again with every new process."""

    def __init__(self) -> None:
        self.port = _free_port()
        self.prompt_tokens = 40
        self.hang = False  # stream one chunk, then nothing
        self.start()

    def start(self) -> None:
        self.tasks: list[int | None] = [None, None]
        self.running = [0, 0]
        self.next_task = 0
        self.conns: list[socket.socket] = []
        self.sock = socket.create_server(("127.0.0.1", self.port))
        threading.Thread(target=self._accept, args=(self.sock,), daemon=True).start()

    def kill(self) -> None:
        for c in (self.sock, *self.conns):
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)
        self.sock.close()

    def _accept(self, sock) -> None:
        while True:
            try:
                c, _ = sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c) -> None:
        with contextlib.suppress(OSError, ValueError), c, c.makefile("rb") as f:
            line = f.readline()
            size = 0
            while (h := f.readline().strip().lower()) != b"":
                if h.startswith(b"content-length:"):
                    size = int(h.split(b":")[1])
            head = b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
            if line.startswith(b"GET"):
                slots = []
                for i in (0, 1):
                    s = {"id": i, "is_processing": self.running[i] > 0}
                    if self.tasks[i] is not None:
                        s["id_task"] = self.tasks[i]
                    slots.append(s)
                data = json.dumps(slots).encode()
                c.sendall(head + b"Content-Length: %d\r\n\r\n" % len(data) + data)
                return
            slot = json.loads(f.read(size))["id_slot"]
            running = self.running
            running[slot] += 1
            self.next_task += 1
            self.tasks[slot] = self.next_task
            c.sendall(
                head + b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            usage = {"prompt_tokens": self.prompt_tokens, "completion_tokens": 1}
            for obj in (
                {"choices": [{"delta": {"content": "t0"}}]},
                {"choices": [], "usage": usage},
            ):
                d = f"data: {json.dumps(obj)}\n\n".encode()
                c.sendall(b"%x\r\n" % len(d) + d + b"\r\n")
                if self.hang:
                    c.recv(1)  # until killed or the client goes
                    running[slot] -= 1
                    return
            c.sendall(b"0\r\n\r\n")
            running[slot] -= 1


@pytest.fixture
def restartable(tmp_path):
    llama = RestartableLlama()
    cfg = config_mod.parse_config(
        {
            "backends": {
                "swift": {
                    "url": f"http://127.0.0.1:{llama.port}",
                    "slots": 2,
                    "affinity": True,
                }
            },
            "models": [{"name": "qwen-local", "backend": "swift"}],
            "affinity": {"wait_s": 1.0, "poll_s": 0.05},
        }
    )
    app = proxy_app.create_app(
        cfg=cfg,
        data_dir=tmp_path / "data",
        master_key=KEY,
        auth_file=tmp_path / "auth.json",
        public_url="http://proxy.test",
    )
    with _Server(app) as px:
        yield llama, f"http://127.0.0.1:{px.port}", app.state.proxy
    llama.kill()


def _conv(name, **kw):
    return _chat(
        stream=True, messages=[{"role": "user", "content": f"synthetic {name}"}], **kw
    )


def _ask(base, name, timeout=5.0):
    return httpx.post(
        f"{base}/v1/chat/completions", json=_conv(name), headers=AUTH, timeout=timeout
    )


def _fill_both_slots(llama, base, pool):
    llama.prompt_tokens = 100_000
    for name in ("big one", "big two"):
        assert _ask(base, name).status_code == 200
    assert pool.value == [100_001, 100_001]
    llama.prompt_tokens = 40


def test_restart_between_requests_drops_protection_of_dead_caches(restartable, caplog):
    """The outage of 2026-12-28: both slots owned by big conversations, the
    backend was restarted while nobody asked, and every later small request
    waited longer for the dead caches than its client had patience."""
    llama, base, proxy = restartable
    pool = proxy.pools["swift"]
    _fill_both_slots(llama, base, pool)
    httpx.get(f"{base}/api/v1/slots")  # the proxy has seen the task ids
    llama.kill()
    llama.start()
    t0 = time.monotonic()
    r = _ask(base, "small")
    assert r.status_code == 200
    assert time.monotonic() - t0 < 0.9  # not even the stickiness wait
    row = _wait_status(base, r.headers["x-request-id"], "ok")
    assert row["affinity"] == "new" and row["wait_s"] < 0.9
    lines = [x.getMessage() for x in caplog.records if "slot state" in x.getMessage()]
    assert len(lines) == 1 and "backend restarted" in lines[0]
    assert "synthetic" not in lines[0]


def test_backend_dies_in_mid_stream_and_comes_back(restartable):
    llama, base, proxy = restartable
    pool = proxy.pools["swift"]
    _fill_both_slots(llama, base, pool)
    llama.hang = True
    with httpx.stream(
        "POST", f"{base}/v1/chat/completions", json=_conv("big one"), headers=AUTH
    ) as r:
        rid = r.headers["x-request-id"]
        chunks = r.iter_raw()
        next(chunks)
        assert sum(pool.inflight) == 1
        llama.kill()
        for _ in chunks:
            pass
    assert "stream broke" in _wait_status(base, rid, "error")["error"]
    assert pool.owner == [None, None] and pool.inflight == [0, 0]
    assert _ask(base, "small").status_code == 502  # at once, not after a wait
    assert pool.owner == [None, None] and pool.inflight == [0, 0]
    llama.hang = False
    llama.start()
    t0 = time.monotonic()
    assert _ask(base, "small").status_code == 200
    assert time.monotonic() - t0 < 0.9


def test_client_that_leaves_while_waiting_holds_nothing(restartable):
    llama, base, proxy = restartable
    pool = proxy.pools["swift"]
    llama.running[:] = [1, 1]  # someone else's requests
    with pytest.raises(httpx.ReadTimeout):
        _ask(base, "small", timeout=0.4)
    deadline = time.time() + 5
    while proxy.inflight and time.time() < deadline:
        time.sleep(0.02)
    row = httpx.get(f"{base}/api/v1/requests/recent").json()["rows"][0]
    assert row["status"] == "cancelled" and row["slot"] is None
    assert row["error"] == "client disconnected while waiting for a slot"
    assert row["wait_s"] >= 0.3
    assert pool.inflight == [0, 0]


def _direct(tmp_path, upstream):
    """A Proxy without a server, for steps a real client can't time."""
    cfg = config_mod.parse_config(
        {
            "backends": {"b": {"url": "http://llama", "slots": 2, "affinity": True}},
            "models": [{"name": "qwen-local", "backend": "b"}],
        }
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app = proxy_app.create_app(
        cfg, tmp_path / "d", KEY, tmp_path / "auth.json", "http://p", client
    )
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {KEY}".encode())],
        "client": ("127.0.0.1", 1),
    }
    return app.state.proxy, scope


def _receiver(body, gone):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps(body).encode()}
        await gone.wait()
        return {"type": "http.disconnect"}

    return receive


def test_cancelled_right_after_taking_a_slot_frees_it(tmp_path):
    async def go():
        proxy, scope = _direct(tmp_path, lambda r: httpx.Response(200, json=[]))
        pool = proxy.pools["b"]
        real = pool.acquire
        task = None

        async def acquire(key, est):
            lease = await real(key, est)
            task.cancel()  # lands between acquire and dispatch
            return lease

        pool.acquire = acquire
        req = Request(scope, _receiver(_chat(), asyncio.Event()))
        task = asyncio.create_task(proxy.handle(req, "chat/completions"))
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool.stats == {"new": 1}
        assert pool.inflight == [0, 0] and not proxy.inflight

    asyncio.run(go())


def test_client_gone_before_the_first_chunk_frees_the_slot(tmp_path):
    def upstream(req):
        if req.url.path == "/slots":
            return httpx.Response(200, json=[])
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    async def go():
        proxy, scope = _direct(tmp_path, upstream)
        pool = proxy.pools["b"]
        gone = asyncio.Event()
        receive = _receiver(_chat(stream=True), gone)
        resp = await proxy.handle(Request(scope, receive), "chat/completions")
        assert pool.inflight != [0, 0]

        async def send(_msg):
            raise OSError("client gone")

        gone.set()
        with contextlib.suppress(Exception):
            await resp(scope, receive, send)
        assert pool.inflight == [0, 0] and not proxy.inflight

    asyncio.run(go())


def test_client_chosen_slot_does_not_free_somebody_elses(stack):
    _, base, app, _ = stack
    pool = app.state.proxy.pools["swift"]
    held = pool._take(0, "someone", "new")
    for slot in (held.slot, 7):
        r = httpx.post(
            f"{base}/v1/chat/completions", json=_chat(id_slot=slot), headers=AUTH
        )
        assert r.status_code == 200
    assert pool.inflight[held.slot] == 1
    assert not app.state.proxy.inflight


# ───────────────────────── SlotPool unit ─────────────────────────


def _pool(busy=None, n=2):
    state = {"busy": busy or [False] * n}

    async def probe():
        return list(state["busy"])

    pool = affinity.SlotPool(
        n, probe, wait_s=0.1, poll_s=0.01, protect_wait_s=0.3, max_wait_s=0.5
    )
    return pool, state


def test_pool_new_key_takes_cheapest_free_slot():
    async def go():
        pool, _ = _pool()
        big = await pool.acquire("big")
        assert big.decision == "new"
        pool.release(big, 100_000)
        aux = await pool.acquire("aux1")
        assert aux.slot != big.slot
        pool.release(aux, 500)
        aux2 = await pool.acquire("aux2")
        assert aux2.slot == aux.slot  # evicts the cheap cache, not the big one
        pool.release(aux2, 300)
        again = await pool.acquire("big")
        assert (again.slot, again.decision) == (big.slot, "hit")

    asyncio.run(go())


def test_pool_waits_for_sticky_then_moves():
    async def go():
        pool, st = _pool()
        first = await pool.acquire("a")
        pool.release(first, 1000)
        st["busy"][first.slot] = True
        t0 = time.monotonic()
        second = await pool.acquire("a")
        assert second.decision == "moved" and second.slot != first.slot
        assert time.monotonic() - t0 >= 0.1
        # mapping follows the conversation to its new slot
        pool.release(second, 1000)
        st["busy"][first.slot] = False
        third = await pool.acquire("a")
        assert (third.slot, third.decision) == (second.slot, "hit")

    asyncio.run(go())


def test_pool_all_busy_queues_on_cheapest_slot():
    async def go():
        pool, st = _pool()
        big = (await pool.acquire("big", est_tokens=50_000)).slot
        aux = (await pool.acquire("aux0", est_tokens=500)).slot
        assert aux != big
        st["busy"] = [True, True]
        t0 = time.monotonic()
        got = await pool.acquire("aux1", est_tokens=500)
        assert got.decision == "queued"
        assert got.slot == aux  # never queue small work on big cache
        assert time.monotonic() - t0 >= 0.5
        # the big conversation keeps its slot ownership
        assert pool.sticky_slot("big") == big

    asyncio.run(go())


def test_pool_small_request_waits_rather_than_evict_big_cache():
    async def go():
        pool, st = _pool()
        big = await pool.acquire("big", est_tokens=50_000)
        pool.release(big, 50_000)
        aux = await pool.acquire("aux0", est_tokens=500)  # stays in flight
        st["busy"][aux.slot] = True

        async def free_aux_soon():
            await asyncio.sleep(0.05)
            pool.release(aux, 600)
            st["busy"][aux.slot] = False

        t = asyncio.create_task(free_aux_soon())
        got = await pool.acquire("aux1", est_tokens=500)
        await t
        assert (got.slot, got.decision) == (aux.slot, "new")  # waited for it
        # still running: after the short wait, evict the idle big cache
        st["busy"][aux.slot] = True
        got = await pool.acquire("aux2", est_tokens=500)
        assert (got.slot, got.decision) == (big.slot, "evict")

    asyncio.run(go())


def test_pool_does_not_evict_between_two_turns_of_a_conversation():
    async def go():
        pool, st = _pool()
        st["busy"][1] = True
        lease = await pool.acquire("big", est_tokens=50_000)
        waiter = asyncio.create_task(pool.acquire("aux", est_tokens=500))
        st["busy"][0] = True
        await asyncio.sleep(0.15)  # past wait_s
        st["busy"][0] = False
        pool.release(lease, 50_000)
        await asyncio.sleep(0.04)  # a gap between two turns
        assert not waiter.done()
        assert (await pool.acquire("big", 50_000)).decision == "hit"
        st["busy"][0] = True
        waiter.cancel()

    asyncio.run(go())


def test_pool_wait_for_a_free_slot_ignores_the_cache_size():
    """However big the idle caches are, a client that gives up after 30 s
    gets one of the slots."""

    async def go():
        pool, _ = _pool()
        for k in ("a", "b"):
            pool.release(await pool.acquire(k, est_tokens=90_000), 1_000_000)
        t0 = time.monotonic()
        got = await pool.acquire("small", est_tokens=500)
        assert got.decision == "evict"
        assert time.monotonic() - t0 < 0.3

    asyncio.run(go())
    shipped = affinity.SlotPool(2, None)
    assert shipped.wait_s <= shipped.protect_wait_s <= 10


def test_pool_believes_the_server_over_its_own_count():
    async def go():
        pool, st = _pool()
        lost = [await pool.acquire("a"), await pool.acquire("b")]
        got = await pool.acquire("c")  # server says: both idle
        assert got.decision == "new"
        # late releases of the dropped leases don't touch the new one
        for x in lost:
            pool.release(x, 5)
        assert pool.inflight[got.slot] == 1
        pool.release(got, 5)
        pool.release(got, 5)
        assert pool.inflight == [0, 0]

    asyncio.run(go())


def test_pool_resets_when_task_ids_start_again(caplog):
    async def go():
        pool, _ = _pool()
        pool.backend_report([None, None])
        pool.release(await pool.acquire("a", 50_000), 50_000)
        pool.backend_report([7, None])
        pool.backend_report([7, 9])
        pool.backend_report([12, 9])
        assert pool.value[0] == 50_000 and not caplog.records
        old = await pool.acquire("a", 50_000)
        pool.backend_report([None, 3])
        assert pool.owner == [None, None]
        assert pool.inflight == pool.value == [0, 0]
        new = await pool.acquire("b")
        pool.release(old, 50_000)
        assert pool.inflight[new.slot] == 1 and pool.value[0] == 0
        pool.release(new, 1)
        # an outage logs once, however many requests run into it
        for _ in range(3):
            pool.backend_down("backend unreachable")
            pool.release(await pool.acquire("b"), None)
        pool.backend_report([None, None])
        assert pool.owner == [None, None]

    asyncio.run(go())
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "backend restarted (forgot 1 owned slots, 50000 cached" in lines[0]
    assert "backend unreachable" in lines[1]


def test_pool_big_new_conversation_may_take_any_free_slot():
    async def go():
        pool, _ = _pool()
        a = await pool.acquire("a", est_tokens=20_000)
        pool.release(a, 20_000)
        b = await pool.acquire("b", est_tokens=30_000)
        pool.release(b, 30_000)
        assert a.slot != b.slot
        c = await pool.acquire("c", est_tokens=40_000)
        assert c.decision == "new" and c.slot == a.slot  # cheapest of the two

    asyncio.run(go())


def test_estimate_tokens_ignores_image_payloads():
    img = {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + "A" * 400_000},
    }
    body = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "x" * 400}, img]}
        ]
    }
    assert 1000 <= affinity.estimate_tokens(body) <= 1200


def test_pool_concurrent_acquires_get_distinct_slots():
    async def go():
        pool, _ = _pool()
        a, b = await asyncio.gather(pool.acquire("p"), pool.acquire("q"))
        assert a.slot != b.slot

    asyncio.run(go())


def test_conversation_key_stable_across_turns():
    base = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "first"},
    ]
    k1 = affinity.conversation_key("m", {"messages": base})
    k2 = affinity.conversation_key(
        "m",
        {
            "messages": base
            + [
                {"role": "assistant", "content": "a"},
                {"role": "user", "content": "second"},
            ]
        },
    )
    k3 = affinity.conversation_key(
        "m", {"messages": [base[0], {"role": "user", "content": "other"}]}
    )
    assert k1 == k2 and k1 != k3
    assert "sys" not in k1


def test_sse_scanner_split_chunks():
    sc = proxy_app.SSEScanner()
    payload = (
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n'
        b"data: [DONE]\n\n"
    )
    firsts = [sc.feed(payload[i : i + 7]) for i in range(0, len(payload), 7)]
    assert firsts.count(True) == 1
    assert sc.usage == {"prompt_tokens": 5, "completion_tokens": 1}


# ───────────────────────── viewer auth ─────────────────────────


def test_viewer_requires_login_and_shows_content(stack):
    _, base, _, tmp = stack
    r = httpx.post(f"{base}/v1/chat/completions", json=_chat(), headers=AUTH)
    rid = r.headers["x-request-id"]
    page = httpx.get(f"{base}/requests/{rid}")
    assert page.status_code == 302 and "/login" in page.headers["location"]
    assert httpx.get(f"{base}/requests/{rid}/raw/request").status_code == 302
    doc = auth_mod.make_auth_doc("jason", "synthetic-pw")
    (tmp / "auth.json").write_text(json.dumps(doc))
    with httpx.Client(base_url=base) as c:
        bad = c.post(
            "/login",
            data={"username": "jason", "password": "wrong", "next": "/"},
        )
        assert "bad=1" in bad.headers["location"]
        ok = c.post(
            "/login",
            data={
                "username": "jason",
                "password": "synthetic-pw",
                "next": f"/requests/{rid}",
            },
        )
        assert ok.status_code == 303
        page = c.get(f"/requests/{rid}")
        assert page.status_code == 200
        assert "synthetic hello" in page.text and "synthetic ok" in page.text
        assert c.get("/login?next=//evil.example").status_code == 200
        evil = c.post(
            "/login",
            data={
                "username": "jason",
                "password": "synthetic-pw",
                "next": "//evil.example",
            },
        )
        assert evil.headers["location"] == "/requests"


# ───────────────────────── caller attribution ─────────────────────────

_BAZZITE_RULES = {
    "10.20.30.199": [
        {"name": "Bazzite Alice", "ua_contains": ["OpenAI/JS"]},
        {"name": "Bazzite / Hermes", "ua_contains": ["OpenAI/Python"]},
        {"name": "Bazzite"},
    ],
    "127.0.0.1": "aimax-local",
    "172.18.": "alice container",
}


def _attr_cfg():
    return config_mod.parse_config(
        {"backends": {}, "models": [], "clients": _BAZZITE_RULES}
    )


def test_client_name_ua_rules_split_two_callers_on_one_ip():
    cfg = _attr_cfg()
    ip = "10.20.30.199"
    assert cfg.client_name(ip, "OpenAI/JS 6.26.0") == "Bazzite Alice"
    assert cfg.client_name(ip, "OpenAI/Python 2.54.0") == "Bazzite / Hermes"
    assert cfg.client_name(ip, "AsyncOpenAI/Python 2.54.0") == "Bazzite / Hermes"
    assert cfg.client_name(ip, "openai/js 7.0.0") == "Bazzite Alice"  # case-insensitive
    assert cfg.client_name(ip, "curl/8.18.0") == "Bazzite"
    assert cfg.client_name(ip, None) == "Bazzite"
    assert cfg.client_name(ip) == "Bazzite"


def test_client_name_explicit_header_wins_and_is_sanitised():
    cfg = _attr_cfg()
    ip = "10.20.30.199"
    assert (
        cfg.client_name(ip, "OpenAI/Python 2.54.0", "Bazzite Alice") == "Bazzite Alice"
    )
    assert cfg.client_name("10.9.9.9", None, "  probe \x00") == "probe"
    assert cfg.client_name(ip, "OpenAI/JS 6", "   ") == "Bazzite Alice"
    assert len(cfg.client_name(ip, None, "x" * 500)) == 60
    assert cfg.client_name(None, None, "named") == "named"


def test_client_name_plain_and_prefix_entries_unchanged():
    cfg = _attr_cfg()
    assert cfg.client_name("127.0.0.1", "OpenAI/JS 6") == "aimax-local"
    assert cfg.client_name("172.18.0.5", "OpenAI/Python 2") == "alice container"
    assert cfg.client_name("10.9.9.9", "OpenAI/JS 6") == "10.9.9.9"
    assert cfg.client_name(None) == "unknown"


def test_client_rules_without_fallback_return_ip():
    cfg = config_mod.parse_config(
        {"clients": {"10.0.0.2": [{"name": "Only JS", "ua_contains": "OpenAI/JS"}]}}
    )
    assert cfg.client_name("10.0.0.2", "OpenAI/JS 6") == "Only JS"
    assert cfg.client_name("10.0.0.2", "OpenAI/Python 2") == "10.0.0.2"


def test_client_rules_reject_bad_config():
    with pytest.raises(ValueError):
        config_mod.parse_config({"clients": {"10.0.0.2": [{"ua_contains": ["x"]}]}})
    with pytest.raises(ValueError):
        config_mod.parse_config({"clients": {"10.0.0.2": []}})


def test_shipped_config_labels_bazzite_callers():
    cfg = config_mod.load_config(str(_APP_DIR / "config.yaml"))
    ip = "10.20.30.199"
    assert cfg.client_name(ip, "OpenAI/JS 6.26.0") == "Bazzite Alice"
    assert cfg.client_name(ip, "OpenAI/Python 2.54.0") == "Bazzite / Hermes"
    assert cfg.client_name(ip, "curl/8.18.0") == "Bazzite"


def test_request_log_and_clients_api_attribute_per_caller(stack):
    _, base, app, _ = stack
    app.state.proxy.cfg.clients["127.0.0.1"] = config_mod._parse_client_rules(
        "127.0.0.1",
        [
            {"name": "JS caller", "ua_contains": ["OpenAI/JS"]},
            {"name": "Py caller", "ua_contains": ["OpenAI/Python"]},
            {"name": "local"},
        ],
    )
    names = []
    for hdrs in (
        {"User-Agent": "OpenAI/JS 6.26.0"},
        {"User-Agent": "OpenAI/Python 2.54.0"},
        {"User-Agent": "OpenAI/Python 2.54.0", "X-Alice-Client": "Explicit"},
        {"User-Agent": "curl/8"},
    ):
        r = httpx.post(
            f"{base}/v1/chat/completions", json=_chat(), headers={**AUTH, **hdrs}
        )
        names.append(_wait_status(base, r.headers["x-request-id"], "ok")["client_name"])
    assert names == ["JS caller", "Py caller", "Explicit", "local"]
    seen = httpx.get(f"{base}/api/v1/clients").json()["clients"]["127.0.0.1"]
    assert seen["endpoints"]["chat/completions"]["count"] == 4
    assert set(seen["callers"]) == {"JS caller", "Py caller", "Explicit", "local"}
    assert seen["callers"]["JS caller"]["endpoints"]["chat/completions"]["count"] == 1
