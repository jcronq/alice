"""alice-llm-proxy — thin OpenAI-compatible proxy in front of the local
llama-servers (replaces LiteLLM for Alice's local models).

  /v1/chat/completions, /v1/completions, /v1/embeddings, /v1/rerank,
  /v1/models          — passthrough (SSE streamed unbuffered), alias map
                        from config.yaml, master-key auth like LiteLLM.
  /api/v1/requests/*  — METADATA ONLY (ids, times, tokens, slot, phase).
  /requests/<id>      — Jason's viewer: metadata + prompt + response,
                        behind a login. Bodies live in a separate DB.

Privacy: message content is stored (bodies.db) and rendered only by the
authenticated viewer. Nothing else in this module logs or returns it.
The conversation key used for slot affinity is a hash held in memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from . import viewer
from .affinity import Lease, SlotPool, conversation_key, estimate_tokens
from .auth import SESSION_COOKIE, SESSION_TTL_S, ViewerAuth, bearer_ok
from .config import Backend, Config, load_config
from .store import META_COLUMNS, Store

log = logging.getLogger("alice_llm_proxy")

PASSTHROUGH_ENDPOINTS = {
    "chat/completions": "chat",
    "completions": "completion",
    "embeddings": "embedding",
    "rerank": "rerank",
    "reranking": "rerank",
}
AFFINITY_ENDPOINTS = {"chat", "completion"}
ERROR_MAX = 300
SLOTS_TIMEOUT_S = 0.6


def _err(
    status: int,
    message: str,
    typ: str = "invalid_request_error",
    rid: str | None = None,
) -> JSONResponse:
    headers = {"X-Request-ID": rid} if rid else None
    return JSONResponse(
        {
            "error": {
                "message": message,
                "type": typ,
                "param": None,
                "code": str(status),
            }
        },
        status_code=status,
        headers=headers,
    )


@dataclass
class InFlight:
    """Live state for one request. `lease` never leaves the process."""

    meta: dict[str, Any]
    phase: str = "queued"
    chunks: int = 0
    lease: Lease | None = field(default=None, repr=False)


class SSEScanner:
    """Incremental scan of an OpenAI SSE stream for timing/usage metadata."""

    def __init__(self) -> None:
        self._buf = b""
        self.first_token = False
        self.chunks = 0
        self.usage: dict[str, Any] | None = None
        self.timings: dict[str, Any] | None = None

    def feed(self, data: bytes) -> bool:
        """Returns True the first time a content-bearing chunk is seen."""
        self._buf += data
        newly = False
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("usage"), dict):
                self.usage = obj["usage"]
            if isinstance(obj.get("timings"), dict):
                self.timings = obj["timings"]
            for ch in obj.get("choices") or []:
                if not isinstance(ch, dict):
                    continue
                d = ch.get("delta") if isinstance(ch.get("delta"), dict) else ch
                if (
                    d.get("content")
                    or d.get("reasoning_content")
                    or d.get("tool_calls")
                    or d.get("text")
                ):
                    self.chunks += 1
                    if not self.first_token:
                        self.first_token = True
                        newly = True
        return newly


def usage_fields(
    usage: dict[str, Any] | None, timings: dict[str, Any] | None
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(usage, dict):
        if isinstance(usage.get("prompt_tokens"), int):
            out["prompt_tokens"] = usage["prompt_tokens"]
        if isinstance(usage.get("completion_tokens"), int):
            out["completion_tokens"] = usage["completion_tokens"]
        det = usage.get("prompt_tokens_details")
        if isinstance(det, dict) and isinstance(det.get("cached_tokens"), int):
            out["cached_tokens"] = det["cached_tokens"]
    if isinstance(timings, dict):
        if "cached_tokens" not in out and isinstance(timings.get("cache_n"), int):
            out["cached_tokens"] = timings["cache_n"]
        if "prompt_tokens" not in out and isinstance(timings.get("prompt_n"), int):
            out["prompt_tokens"] = timings["prompt_n"] + int(
                timings.get("cache_n") or 0
            )
        if "completion_tokens" not in out and isinstance(
            timings.get("predicted_n"), int
        ):
            out["completion_tokens"] = timings["predicted_n"]
    return out


def _upstream_error_message(status: int, body: bytes) -> str:
    """Short, structural error string. Takes only error.message/type from a
    JSON error body (llama errors are things like 'context size exceeded')."""
    msg = f"upstream HTTP {status}"
    try:
        obj = json.loads(body)
        e = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(e, dict):
            m = e.get("message") or e.get("type")
            if m:
                msg += f": {str(m)[:200]}"
    except Exception:
        pass
    return msg[:ERROR_MAX]


class Proxy:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        master_key: str | None,
        viewer_auth: ViewerAuth,
        public_url: str = "",
        client: httpx.AsyncClient | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.master_key = master_key
        self.viewer_auth = viewer_auth
        self.public_url = public_url.rstrip("/")
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=3600.0, write=120.0, pool=30.0),
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=32),
        )
        self.inflight: dict[str, InFlight] = {}
        # In-memory: who has called which endpoint (incl. /v1/models, which
        # isn't in the request log). Metadata only.
        self.clients_seen: dict[str, dict[str, Any]] = {}
        self.pools: dict[str, SlotPool] = {}
        self._slots_cache: dict[str, tuple[float, list[dict[str, Any]] | None]] = {}
        self._slots_locks: dict[str, asyncio.Lock] = {}
        for b in cfg.backends.values():
            if b.affinity:
                self.pools[b.name] = SlotPool(
                    b.slots,
                    self._make_probe(b),
                    wait_s=cfg.affinity_wait_s,
                    poll_s=cfg.affinity_poll_s,
                    name=b.name,
                )

    def note_client(self, request: Request, endpoint: str, status: int) -> None:
        # Keyed by IP (existing consumers read clients[ip]); one IP can host
        # several callers (Bazzite: Hermes + Bazzite Alice), so per-name
        # endpoint counts live under "callers". client_name = latest caller.
        ip = request.client.host if request.client else "?"
        name = self.cfg.request_client_name(
            request.client.host if request.client else None, request.headers
        )
        c = self.clients_seen.setdefault(ip, {"endpoints": {}, "callers": {}})
        c["client_name"] = name
        now = time.time()
        for eps in (
            c["endpoints"],
            c["callers"].setdefault(name, {"endpoints": {}})["endpoints"],
        ):
            e = eps.setdefault(endpoint, {"count": 0})
            e["count"] += 1
            e["last_ts"] = now
            e["last_status"] = status

    # ---------- llama /slots (numeric allowlist only) ----------
    async def backend_slots(
        self, b: Backend, max_age: float
    ) -> list[dict[str, Any]] | None:
        now = time.monotonic()
        cached = self._slots_cache.get(b.name)
        if cached and now - cached[0] <= max_age:
            return cached[1]
        lock = self._slots_locks.setdefault(b.name, asyncio.Lock())
        async with lock:
            cached = self._slots_cache.get(b.name)
            if cached and time.monotonic() - cached[0] <= max_age:
                return cached[1]
            out: list[dict[str, Any]] | None = None
            pool = self.pools.get(b.name)
            try:
                r = await self.client.get(f"{b.url}/slots", timeout=SLOTS_TIMEOUT_S)
                if r.status_code == 200:
                    out = []
                    for s in r.json():
                        nt = s.get("next_token")
                        if isinstance(nt, list):
                            nt = nt[0] if nt else {}
                        nt = nt if isinstance(nt, dict) else {}
                        out.append(
                            {
                                "id": s.get("id"),
                                "id_task": s.get("id_task"),
                                "is_processing": bool(s.get("is_processing")),
                                "n_prompt_tokens": s.get("n_prompt_tokens"),
                                "n_prompt_tokens_processed": s.get(
                                    "n_prompt_tokens_processed"
                                ),
                                "n_prompt_tokens_cache": s.get("n_prompt_tokens_cache"),
                                "n_decoded": nt.get("n_decoded"),
                            }
                        )
                    if pool is not None:
                        pool.backend_report([s["id_task"] for s in out])
                elif r.status_code == 503 and pool is not None:
                    pool.backend_down("backend is loading its model")
            except httpx.ConnectError:
                if pool is not None:
                    pool.backend_down("backend unreachable")
            except Exception:  # e.g. a slow answer during a long prefill
                out = None
            self._slots_cache[b.name] = (time.monotonic(), out)
            return out

    def _make_probe(self, b: Backend):
        async def probe() -> list[bool] | None:
            slots = await self.backend_slots(b, max_age=0.0)
            if slots is None:
                return None
            busy = [False] * b.slots
            for s in slots:
                i = s.get("id")
                if isinstance(i, int) and 0 <= i < b.slots:
                    busy[i] = bool(s.get("is_processing"))
            return busy

        return probe

    # ---------- request lifecycle ----------
    def _finish(self, fl: InFlight, **fields: Any) -> None:
        """Close the request's books and free its slot. Safe to call twice."""
        if fl.phase == "done":
            return
        rid = fl.meta["request_id"]
        fields.setdefault("end_ts", time.time())
        fl.meta.update(fields)
        fl.phase = "done"
        try:
            self.store.update(rid, **fields)
        except Exception as e:  # pragma: no cover
            log.warning("store update failed for %s: %r", rid, e)
        pool = self.pools.get(fl.meta.get("backend") or "")
        if pool is not None and fl.lease is not None:
            total = (fl.meta.get("prompt_tokens") or 0) + (
                fl.meta.get("completion_tokens") or 0
            )
            pool.release(fl.lease, total or None)
        self.inflight.pop(rid, None)

    async def handle(self, request: Request, endpoint: str) -> Response:
        rid = uuid.uuid4().hex
        t0 = time.time()
        if not bearer_ok(request.headers, self.master_key):
            return _err(
                401,
                "Authentication Error, invalid or missing API key",
                "auth_error",
                rid,
            )
        raw = await request.body()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return _err(400, "request body must be a JSON object", rid=rid)
        alias = body.get("model")
        resolved = self.cfg.resolve(alias)
        if resolved is None:
            names = ", ".join(m.name for m in self.cfg.listed_models())
            return _err(
                400,
                f"Invalid model name passed in model={alias}. Call /v1/models to view available models: {names}",
                rid=rid,
            )
        _model, backend = resolved
        kind = PASSTHROUGH_ENDPOINTS[endpoint]
        stream = bool(body.get("stream")) and kind in AFFINITY_ENDPOINTS
        ip = request.client.host if request.client else None
        self.note_client(request, endpoint, 0)
        meta: dict[str, Any] = {
            "request_id": rid,
            "endpoint": endpoint,
            "client_ip": ip,
            "client_name": self.cfg.request_client_name(ip, request.headers),
            "alias": alias,
            "backend": backend.name,
            "backend_port": backend.port,
            "slot": None,
            "affinity": None,
            "stream": 1 if stream else 0,
            "start_ts": t0,
            "status": "in_flight",
            "request_bytes": len(raw),
        }
        fl = InFlight(meta=meta)
        self.store.insert(meta)
        self.inflight[rid] = fl
        try:
            return await self._forward(request, fl, endpoint, backend, raw, body)
        except BaseException as e:
            # Whatever happened (e.g. this task was cancelled): free the slot.
            self._finish(
                fl, status="error", error=f"proxy error: {type(e).__name__}"[:ERROR_MAX]
            )
            raise

    async def _forward(
        self,
        request: Request,
        fl: InFlight,
        endpoint: str,
        backend: Backend,
        raw: bytes,
        body: dict[str, Any],
    ) -> Response:
        meta = fl.meta
        rid = meta["request_id"]
        kind = PASSTHROUGH_ENDPOINTS[endpoint]
        stream = bool(meta["stream"])
        pool = self.pools.get(backend.name)
        try:
            # Without this row the answer isn't stored either.
            if request.headers.get("x-alice-store", "").lower() != "off":
                await asyncio.to_thread(self.store.put_request_body, rid, raw)
        except Exception as e:  # pragma: no cover
            log.warning("body store failed for %s: %r", rid, e)

        try:
            # ---- slot affinity ----
            if pool is not None and kind in AFFINITY_ENDPOINTS:
                if request.headers.get("x-alice-affinity", "").lower() == "off":
                    meta["affinity"] = "off"
                elif isinstance(body.get("id_slot"), int) and body["id_slot"] >= 0:
                    meta["affinity"] = "client"
                    meta["slot"] = body["id_slot"]
                else:
                    key = conversation_key(str(meta["alias"]), body)
                    est = estimate_tokens(body)

                    async def take() -> Lease:
                        # Stored in the same step as it is taken, so that
                        # _finish frees it even if we're cancelled right now.
                        fl.lease = await pool.acquire(key, est)
                        return fl.lease

                    lease = await self._race_disconnect(request, take())
                    body["id_slot"] = lease.slot
                    meta["slot"] = lease.slot
                    meta["affinity"] = lease.decision
            if backend.model:
                body["model"] = backend.model
            meta["dispatch_ts"] = time.time()
            fl.phase = "prompt"
            self.store.update(
                rid,
                slot=meta["slot"],
                affinity=meta["affinity"],
                dispatch_ts=meta["dispatch_ts"],
            )

            url = f"{backend.url}/v1/{endpoint}"
            headers = {
                "Content-Type": "application/json",
                "Accept": request.headers.get("accept", "*/*"),
            }
            req = self.client.build_request(
                "POST", url, content=json.dumps(body).encode(), headers=headers
            )
            upstream = await self._race_disconnect(
                request, self.client.send(req, stream=True)
            )
        except _Disconnected:
            # slot acquired? _finish releases it.
            self._finish(
                fl,
                status="cancelled",
                error="client disconnected before upstream response"
                if meta.get("dispatch_ts")
                else "client disconnected while waiting for a slot",
            )
            return Response(status_code=499)
        except httpx.HTTPError as e:
            self._finish(
                fl,
                status="error",
                http_status=502,
                error=f"upstream unreachable: {type(e).__name__}"[:ERROR_MAX],
            )
            if pool is not None and isinstance(e, httpx.ConnectError):
                pool.backend_down("backend unreachable")
            return _err(
                502,
                f"backend {backend.name} unreachable: {type(e).__name__}",
                "upstream_error",
                rid,
            )
        except Exception as e:
            self._finish(
                fl,
                status="error",
                http_status=500,
                error=f"proxy error: {type(e).__name__}"[:ERROR_MAX],
            )
            return _err(500, f"proxy error: {type(e).__name__}", "proxy_error", rid)

        if upstream.status_code >= 400 or not stream:
            return await self._finish_buffered(request, fl, upstream)
        return self._stream(fl, upstream)

    def _note_broken_response(self, fl: InFlight, e: httpx.HTTPError) -> None:
        """A connection that breaks off in mid-response means the server
        died. (A timeout doesn't.)"""
        pool = self.pools.get(fl.meta["backend"])
        if pool is not None and isinstance(
            e, (httpx.NetworkError, httpx.RemoteProtocolError)
        ):
            pool.reset("backend broke off a response")

    async def _finish_buffered(
        self, request: Request, fl: InFlight, upstream: httpx.Response
    ) -> Response:
        rid = fl.meta["request_id"]
        try:
            data = await self._race_disconnect(request, upstream.aread())
        except _Disconnected:
            await upstream.aclose()
            self._finish(fl, status="cancelled", error="client disconnected")
            return Response(status_code=499)
        except httpx.HTTPError as e:
            await upstream.aclose()
            self._finish(
                fl,
                status="error",
                http_status=502,
                error=f"upstream read failed: {type(e).__name__}",
            )
            self._note_broken_response(fl, e)
            return _err(502, "upstream read failed", "upstream_error", rid)
        await upstream.aclose()
        fields: dict[str, Any] = {
            "http_status": upstream.status_code,
            "response_bytes": len(data),
        }
        if upstream.status_code >= 400:
            fields.update(
                status="error",
                error=_upstream_error_message(upstream.status_code, data),
            )
        else:
            fields["status"] = "ok"
            try:
                obj = json.loads(data)
                if isinstance(obj, dict):
                    fields.update(usage_fields(obj.get("usage"), obj.get("timings")))
                    t = obj.get("timings")
                    if (
                        isinstance(t, dict)
                        and isinstance(t.get("prompt_ms"), (int, float))
                        and fl.meta.get("dispatch_ts")
                    ):
                        fields["first_token_ts"] = (
                            fl.meta["dispatch_ts"] + float(t["prompt_ms"]) / 1000.0
                        )
            except ValueError:
                pass
        try:
            await asyncio.to_thread(self.store.put_response_body, rid, data, False)
        except Exception as e:  # pragma: no cover
            log.warning("response body store failed for %s: %r", rid, e)
        self._finish(fl, **fields)
        headers = {"X-Request-ID": rid}
        ct = upstream.headers.get("content-type")
        if ct:
            headers["Content-Type"] = ct
        return Response(content=data, status_code=upstream.status_code, headers=headers)

    def _stream(self, fl: InFlight, upstream: httpx.Response) -> StreamingResponse:
        rid = fl.meta["request_id"]
        scanner = SSEScanner()
        fl.phase = "prompt"

        async def gen():
            captured = bytearray()
            status, error = "ok", None
            broken: httpx.HTTPError | None = None
            try:
                async for chunk in upstream.aiter_raw():
                    captured += chunk
                    if scanner.feed(chunk):
                        fl.meta["first_token_ts"] = time.time()
                        fl.phase = "generating"
                        self.store.update(rid, first_token_ts=fl.meta["first_token_ts"])
                    fl.chunks = scanner.chunks
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                status, error = "cancelled", "client disconnected"
                raise
            except httpx.HTTPError as e:
                status, error = "error", f"upstream stream broke: {type(e).__name__}"
                broken = e
            finally:
                with contextlib.suppress(BaseException):
                    await upstream.aclose()
                fields = {
                    "status": status,
                    "error": error,
                    "http_status": upstream.status_code,
                    "response_bytes": len(captured),
                }
                fields.update(usage_fields(scanner.usage, scanner.timings))
                try:
                    self.store.put_response_body(rid, bytes(captured), True)
                except Exception as e:  # pragma: no cover
                    log.warning("response body store failed for %s: %r", rid, e)
                self._finish(fl, **fields)
                if broken is not None:
                    self._note_broken_response(fl, broken)

        async def on_end() -> None:
            # A client that left before the first chunk: gen() never ran.
            self._finish(
                fl,
                status="cancelled",
                http_status=upstream.status_code,
                error="client disconnected",
            )
            with contextlib.suppress(Exception):
                await upstream.aclose()

        headers = {
            "X-Request-ID": rid,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
        return _GuardedStream(
            gen(),
            on_end,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "text/event-stream"),
            headers=headers,
        )

    async def _race_disconnect(self, request: Request, aw: Awaitable[Any]) -> Any:
        """Await `aw` unless the client disconnects first (then cancel it)."""
        task = asyncio.ensure_future(aw)
        watcher = asyncio.ensure_future(_wait_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                {task, watcher}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            task.cancel()
            watcher.cancel()
            raise
        if task in done:
            watcher.cancel()
            with contextlib.suppress(BaseException):
                await watcher
            return task.result()
        task.cancel()
        with contextlib.suppress(BaseException):
            res = await task
            # A send() that completed in the same tick leaves an open response.
            if isinstance(res, httpx.Response):
                await res.aclose()
        raise _Disconnected()

    # ---------- metadata views ----------
    def viewer_url(self, rid: str) -> str:
        return f"{self.public_url}/requests/{rid}"

    def _meta_out(self, row: dict[str, Any]) -> dict[str, Any]:
        out = {k: row.get(k) for k in META_COLUMNS}
        st, ft, et = out.get("start_ts"), out.get("first_token_ts"), out.get("end_ts")
        # Time in the proxy (mostly waiting for a slot) before llama got it.
        sent = out.get("dispatch_ts") or et
        out["wait_s"] = round(sent - st, 3) if st and sent else None
        out["ttft_s"] = round(ft - st, 3) if st and ft else None
        out["duration_s"] = round(et - st, 3) if st and et else None
        out["viewer_url"] = self.viewer_url(out["request_id"])
        return out

    async def inflight_view(self) -> list[dict[str, Any]]:
        now = time.time()
        by_backend: dict[str, list[dict[str, Any]] | None] = {}
        for fl in list(self.inflight.values()):
            b = fl.meta.get("backend")
            if b and b not in by_backend and self.cfg.backends[b].slots:
                by_backend[b] = await self.backend_slots(
                    self.cfg.backends[b], max_age=1.0
                )
        out = []
        for fl in list(self.inflight.values()):
            row = self._meta_out(fl.meta)
            row["phase"] = fl.phase
            row["elapsed_s"] = round(now - fl.meta["start_ts"], 1)
            row["stream_chunks"] = fl.chunks
            live = None
            slots = by_backend.get(fl.meta.get("backend") or "")
            if slots and isinstance(fl.meta.get("slot"), int):
                live = next((s for s in slots if s.get("id") == fl.meta["slot"]), None)
                if live and fl.phase == "prompt" and (live.get("n_decoded") or 0) > 0:
                    row["phase"] = "generating"
            row["slot_live"] = live
            out.append(row)
        out.sort(key=lambda r: r["start_ts"])
        return out

    async def slots_view(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        inflight = list(self.inflight.values())
        for b in self.cfg.backends.values():
            if not b.slots:
                continue
            live = await self.backend_slots(b, max_age=1.0)
            pool = self.pools.get(b.name)
            snap = pool.snapshot() if pool else []
            tiles = []
            for i in range(b.slots):
                reqs = [
                    fl.meta["request_id"]
                    for fl in inflight
                    if fl.meta.get("backend") == b.name
                    and fl.meta.get("slot") == i
                    and fl.phase != "done"
                ]
                tiles.append(
                    {
                        "slot": i,
                        "request_ids": reqs,
                        "viewer_urls": [self.viewer_url(r) for r in reqs],
                        "llama": next(
                            (s for s in (live or []) if s.get("id") == i), None
                        ),
                        "affinity": snap[i] if i < len(snap) else None,
                    }
                )
            out[b.name] = {
                "port": b.port,
                "slots": tiles,
                "llama_ok": live is not None,
                "affinity_stats": dict(pool.stats) if pool else None,
            }
        return out


class _Disconnected(Exception):
    pass


class _GuardedStream(StreamingResponse):
    """Always ends the generator, then calls `on_end`, however sending went.
    A generator that was never started doesn't run its own `finally`."""

    def __init__(self, gen: Any, on_end: Callable[[], Awaitable[None]], **kw: Any):
        super().__init__(gen, **kw)
        self._gen, self._on_end = gen, on_end

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._gen.aclose()
            finally:
                await self._on_end()


async def _wait_disconnect(request: Request) -> None:
    while True:
        msg = await request.receive()
        if msg.get("type") == "http.disconnect":
            return


def create_app(
    cfg: Config | None = None,
    data_dir: Path | None = None,
    master_key: str | None = None,
    auth_file: Path | None = None,
    public_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> FastAPI:
    cfg = cfg or load_config()
    data_dir = Path(
        data_dir
        or os.environ.get("ALICE_LLM_PROXY_DATA")
        or Path.home() / ".local/state/alice-llm-proxy"
    )
    if master_key is None:
        master_key = os.environ.get("ALICE_LLM_PROXY_MASTER_KEY") or None
    auth_file = Path(
        auth_file
        or os.environ.get("ALICE_LLM_PROXY_AUTH")
        or Path.home() / ".config/alice-llm-proxy/auth.json"
    )
    public_url = (
        public_url
        if public_url is not None
        else os.environ.get("ALICE_LLM_PROXY_PUBLIC_URL", "http://10.20.30.177:4100")
    )
    store = Store(data_dir)
    proxy = Proxy(cfg, store, master_key, ViewerAuth(auth_file), public_url, client)

    app = FastAPI(
        title="alice-llm-proxy", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.proxy = proxy

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        n = store.mark_orphans()
        if n:
            log.info("marked %d orphaned in-flight rows interrupted", n)

        async def prune_loop() -> None:
            while True:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        store.prune, cfg.bodies_days, cfg.metadata_days
                    )
                await asyncio.sleep(6 * 3600)

        task = asyncio.create_task(prune_loop())
        try:
            yield
        finally:
            task.cancel()
            await proxy.client.aclose()

    app.router.lifespan_context = lifespan

    # ---------- OpenAI-compatible ----------
    for prefix in ("/v1", ""):
        for ep in PASSTHROUGH_ENDPOINTS:

            async def _h(request: Request, _ep: str = ep) -> Response:
                return await proxy.handle(request, _ep)

            app.add_api_route(
                f"{prefix}/{ep}", _h, methods=["POST"], include_in_schema=False
            )

        async def _models(request: Request) -> Response:
            ok = bearer_ok(request.headers, proxy.master_key)
            proxy.note_client(request, "models", 200 if ok else 401)
            if not ok:
                return _err(
                    401,
                    "Authentication Error, invalid or missing API key",
                    "auth_error",
                )
            return JSONResponse(
                {
                    "data": [
                        {
                            "id": m.name,
                            "object": "model",
                            "created": 1677610602,
                            "owned_by": "openai",
                        }
                        for m in cfg.listed_models()
                    ],
                    "object": "list",
                }
            )

        async def _model_one(request: Request, model_id: str) -> Response:
            if not bearer_ok(request.headers, proxy.master_key):
                return _err(
                    401,
                    "Authentication Error, invalid or missing API key",
                    "auth_error",
                )
            m = cfg.models.get(model_id)
            if m is None:
                return _err(404, f"model {model_id} not found")
            return JSONResponse(
                {
                    "id": m.name,
                    "object": "model",
                    "created": 1677610602,
                    "owned_by": "openai",
                }
            )

        app.add_api_route(
            f"{prefix}/models", _models, methods=["GET"], include_in_schema=False
        )
        app.add_api_route(
            f"{prefix}/models/{{model_id}}",
            _model_one,
            methods=["GET"],
            include_in_schema=False,
        )

    @app.get("/api/v1/clients")
    async def api_clients() -> dict[str, Any]:
        return {"ok": True, "now": time.time(), "clients": proxy.clients_seen}

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "alice-llm-proxy",
            "inflight": len(proxy.inflight),
        }

    # ---------- metadata APIs (no content, no auth — like alice-hostinfo) ----------
    @app.get("/api/v1/requests/inflight")
    async def api_inflight() -> dict[str, Any]:
        return {"ok": True, "now": time.time(), "rows": await proxy.inflight_view()}

    @app.get("/api/v1/requests/recent")
    async def api_recent(limit: int = 50, since: float | None = None) -> dict[str, Any]:
        rows = store.recent(limit=max(1, min(limit, 500)), since=since)
        live = {fl.meta["request_id"]: fl for fl in proxy.inflight.values()}
        out = []
        for r in rows:
            o = proxy._meta_out(r)
            fl = live.get(r["request_id"])
            o["phase"] = fl.phase if fl else "done"
            out.append(o)
        return {"ok": True, "now": time.time(), "rows": out}

    @app.get("/api/v1/requests/{rid}/meta")
    async def api_meta(rid: str) -> Response:
        fl = proxy.inflight.get(rid)
        row = fl.meta if fl else store.get(rid)
        if not row:
            return _err(404, "unknown request id")
        o = proxy._meta_out(row)
        o["phase"] = fl.phase if fl else "done"
        return JSONResponse(o)

    @app.get("/api/v1/slots")
    async def api_slots() -> dict[str, Any]:
        return {"ok": True, "now": time.time(), "backends": await proxy.slots_view()}

    # ---------- viewer (auth) ----------
    def _session(request: Request) -> dict[str, Any] | None:
        return proxy.viewer_auth.verify(request.cookies.get(SESSION_COOKIE))

    def _safe_next(n: str | None) -> str:
        if not n or not n.startswith("/") or n.startswith("//"):
            return "/requests"
        return n

    @app.get("/login", include_in_schema=False)
    async def login_form(next: str | None = None, bad: int = 0) -> HTMLResponse:
        return HTMLResponse(
            viewer.login_page(_safe_next(next), bool(bad), proxy.viewer_auth.configured)
        )

    @app.post("/login", include_in_schema=False)
    async def login_post(request: Request) -> Response:
        form = await request.form()
        user, pw = str(form.get("username") or ""), str(form.get("password") or "")
        nxt = _safe_next(str(form.get("next") or ""))
        if not proxy.viewer_auth.configured or not proxy.viewer_auth.check_password(
            user, pw
        ):
            return RedirectResponse(f"/login?bad=1&next={nxt}", status_code=303)
        resp = RedirectResponse(nxt, status_code=303)
        resp.set_cookie(
            SESSION_COOKIE,
            proxy.viewer_auth.issue(user),
            max_age=SESSION_TTL_S,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/logout", include_in_schema=False)
    async def logout() -> Response:
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.get("/", include_in_schema=False)
    async def root() -> Response:
        return RedirectResponse("/requests", status_code=302)

    @app.get("/requests", include_in_schema=False)
    async def requests_list(request: Request) -> Response:
        if _session(request) is None:
            return RedirectResponse("/login?next=/requests", status_code=302)
        rows = [proxy._meta_out(r) for r in store.recent(limit=200)]
        return HTMLResponse(viewer.list_page(rows))

    @app.get("/requests/{rid}", include_in_schema=False)
    async def request_page(request: Request, rid: str) -> Response:
        if _session(request) is None:
            return RedirectResponse(f"/login?next=/requests/{rid}", status_code=302)
        fl = proxy.inflight.get(rid)
        row = fl.meta if fl else store.get(rid)
        if not row:
            return HTMLResponse(viewer.not_found_page(rid), status_code=404)
        meta = proxy._meta_out(row)
        meta["phase"] = fl.phase if fl else "done"
        bodies = await asyncio.to_thread(store.get_bodies, rid)
        return HTMLResponse(viewer.request_page(meta, bodies))

    @app.get("/requests/{rid}/raw/{which}", include_in_schema=False)
    async def request_raw(request: Request, rid: str, which: str) -> Response:
        if _session(request) is None:
            return RedirectResponse(f"/login?next=/requests/{rid}", status_code=302)
        if which not in ("request", "response"):
            return Response(status_code=404)
        bodies = await asyncio.to_thread(store.get_bodies, rid)
        data = (bodies or {}).get(f"{which}_body")
        if data is None:
            return Response(status_code=404)
        return Response(content=data, media_type="text/plain; charset=utf-8")

    return app
