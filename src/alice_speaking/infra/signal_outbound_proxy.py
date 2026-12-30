"""Logging pass-through proxy in front of signal-cli's HTTP daemon.

Listens where signal-cli used to (``0.0.0.0:8080``) and forwards every
request verbatim to signal-cli on a loopback port. For ``POST
/api/v1/rpc`` bodies containing ``send`` calls it appends a capture
record to the outbound JSONL (see :mod:`alice_speaking.signal_outbound`)
*after* the upstream replies. Capture failures are swallowed — the
proxy must never change what clients see.

Run: ``python -m alice_speaking.infra.signal_outbound_proxy``.
Env:
  SIGNAL_PROXY_LISTEN    host:port to bind      (default 0.0.0.0:8080)
  SIGNAL_PROXY_UPSTREAM  signal-cli base URL    (default http://127.0.0.1:18080)
  ALICE_SIGNAL_OUTBOUND_LOG  JSONL path         (default /state/worker/signal-outbound.jsonl)
  SIGNAL_DOOR            1: ask :mod:`.signal_door` before anything passes. The upstream is then signal-cli's
                         socket (``unix:/run/alice-door/signal-cli.sock``), which no other program can open.
  SIGNAL_DOOR_CALLS      with it, the socket for the console's calls, if there are any
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import pathlib
from typing import Optional

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from alice_speaking import signal_outbound
from alice_speaking.infra import signal_door

log = logging.getLogger("signal_outbound_proxy")

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def _fwd_headers(headers) -> dict:
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


def build_app(
    upstream: str,
    log_path: pathlib.Path,
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    door: Optional[signal_door.Door] = None,
) -> Starlette:
    socket = upstream.removeprefix("unix:") if upstream.startswith("unix:") else ""
    client = httpx.AsyncClient(
        base_url="http://signal-cli" if socket else upstream,
        transport=transport,
        # signal-cli sends can take several seconds; /api/v1/events is a
        # long-lived SSE stream, so no read timeout.
        timeout=httpx.Timeout(connect=10.0, read=None, write=60.0, pool=None),
    )

    def _capture(
        body: bytes, resp_body: Optional[bytes], client_host: Optional[str]
    ) -> None:
        try:
            parsed = json.loads(body)
        except ValueError:
            return
        resp = None
        if resp_body:
            try:
                resp = json.loads(resp_body)
            except ValueError:
                resp = None
        try:
            recs = signal_outbound.records_from_rpc(parsed, resp, client=client_host)
            signal_outbound.append_records(recs, log_path)
        except Exception:  # noqa: BLE001 — capture must never break sends
            log.exception("outbound capture failed")

    async def through_the_door(request: Request, raw: bytes) -> Response:
        """Asked first, then sent on as it was understood here."""
        assert door is not None
        path = request.url.path.rstrip("/")
        if path != "/api/v1/rpc" or request.method != "POST":
            if path == "/api/v1/check" and request.method in ("GET", "HEAD"):
                return Response(status_code=200)
            return Response(status_code=404)
        try:
            parsed = signal_door.strict(raw)
        except ValueError:
            return Response("not readable", status_code=400)
        calls = parsed if isinstance(parsed, list) else [parsed]
        who = request.client.host if request.client else ""
        why = door.refuses(calls, request.headers.get(signal_door.HEADER, ""), raw, where=who)
        if why or not calls or not all(isinstance(c, dict) for c in calls):
            answers = [signal_door.answer(c, why or "it can't be read") for c in calls]
        else:
            answers = []
            for call in calls:
                try:
                    if socket:
                        answers.append(await signal_door.over_socket(socket, call))
                    else:
                        answers.append((await client.post("/api/v1/rpc", json=call)).json())
                except (OSError, httpx.HTTPError, ValueError, TimeoutError) as exc:
                    _capture(raw, None, who)
                    return Response(f"signal-cli upstream error: {type(exc).__name__}", status_code=502)
        got = answers if isinstance(parsed, list) else answers[0]
        if not why:
            _capture(raw, json.dumps(got).encode(), who)
        return Response(json.dumps(got), media_type="application/json")

    async def proxy(request: Request) -> Response:
        body = await request.body()
        if door is not None:
            return await through_the_door(request, body)
        path = request.url.path
        url = (
            httpx.URL(path=path, query=request.url.query.encode())
            if request.url.query
            else path
        )
        req = client.build_request(
            request.method, url, headers=_fwd_headers(request.headers), content=body
        )
        client_host = request.client.host if request.client else None
        is_rpc = request.method == "POST" and path.rstrip("/") == "/api/v1/rpc"
        if is_rpc and b'"send"' in body:
            # Buffer RPC replies so we can record ok/error.
            try:
                upstream_resp = await client.send(req)
            except httpx.HTTPError as exc:
                _capture(body, None, client_host)
                return Response(f"signal-cli upstream error: {exc}", status_code=502)
            _capture(body, upstream_resp.content, client_host)
            return Response(
                upstream_resp.content,
                status_code=upstream_resp.status_code,
                headers=_fwd_headers(upstream_resp.headers),
            )
        try:
            upstream_resp = await client.send(req, stream=True)
        except httpx.HTTPError as exc:
            return Response(f"signal-cli upstream error: {exc}", status_code=502)
        return StreamingResponse(
            upstream_resp.aiter_raw(),
            status_code=upstream_resp.status_code,
            headers=_fwd_headers(upstream_resp.headers),
            background=BackgroundTask(upstream_resp.aclose),
        )

    methods = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
    app = Starlette(routes=[Route("/{path:path}", proxy, methods=methods)])
    app.state.client = client
    return app


def _with_calls(calls: signal_door.CallsSocket):
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        for _ in range(60):                    # signal-cli takes a moment
            with contextlib.suppress(OSError):
                server = await calls.serve()
                break
            await asyncio.sleep(1)
        else:
            raise RuntimeError("the socket for calls can't be made")
        yield
        server.close()

    return lifespan


def main() -> None:
    import uvicorn

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    listen = os.environ.get("SIGNAL_PROXY_LISTEN", "0.0.0.0:8080")
    host, _, port = listen.rpartition(":")
    upstream = os.environ.get("SIGNAL_PROXY_UPSTREAM", "http://127.0.0.1:18080")
    log_path = signal_outbound.DEFAULT_LOG_PATH
    log.info(
        "signal outbound proxy %s -> %s, logging to %s", listen, upstream, log_path
    )
    door = None
    if os.environ.get("SIGNAL_DOOR") == "1":
        mind = pathlib.Path(os.environ.get("ALICE_MIND") or pathlib.Path.home() / "alice-mind")
        door = signal_door.Door(mind, signal_door.take_key(), lambda **kw: log.warning("door: %s", json.dumps(kw)))
        if door._key is None:
            log.error("the Signal door has no key: with the wall on, not even the daemon gets a message to anybody else through")
    app = build_app(upstream, log_path, door=door)
    if door is not None and (calls := os.environ.get("SIGNAL_DOOR_CALLS")) and upstream.startswith("unix:"):
        socket_for_calls = signal_door.CallsSocket(door, calls, upstream.removeprefix("unix:"))
        app.router.lifespan_context = _with_calls(socket_for_calls)
    uvicorn.run(
        app,
        host=host or "0.0.0.0",
        port=int(port),
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
