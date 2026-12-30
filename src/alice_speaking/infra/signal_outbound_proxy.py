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
  SIGNAL_FILE_LOCK       1, with SIGNAL_DOOR: a file for anybody but the owner waits for his yes (:mod:`.file_lock`)
  SIGNAL_FILE_LOCK_OWNER his number and his Signal account id, with a comma between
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
from alice_speaking.infra import file_lock, signal_door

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
    files: Optional[file_lock.FileLock] = None,
) -> Starlette:
    assert files is None or door is not None, "the file lock stands in the door"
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

    async def forward(call: dict) -> dict:
        if socket:
            return await signal_door.over_socket(socket, call, *((600.0,) if call.get("id") == file_lock.RPC_ID else ()))
        return (await client.post("/api/v1/rpc", json=call)).json()

    async def of_the_lock(call: dict) -> dict:
        """What the file lock sends by itself: the question, and the file after the yes."""
        got = None
        try:
            got = await forward(call)
            return got
        finally:
            _capture(json.dumps({**call, "params": {**call.get("params", {}), "attachments": [""] * len(call.get("params", {}).get("attachments", ()))}}).encode(),
                     json.dumps(got).encode(), None)

    if files is not None:
        files.forward = of_the_lock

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
                if files is not None and (stopped := await files.stops(call)) is not None:
                    answers.append(stopped)
                    continue
                try:
                    answers.append(await forward(call))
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


def _beside(calls: Optional[signal_door.CallsSocket], files: Optional[file_lock.FileLock], socket: str):
    """What runs as long as the proxy does: the socket for calls, and listening for the owner's yes."""
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        listening = [asyncio.create_task(t) for t in (files.listen(socket), files.watch())] if files is not None else []
        server = None
        for _ in range(60 if calls is not None else 0):    # signal-cli takes a moment
            with contextlib.suppress(OSError):
                server = await calls.serve()
                break
            await asyncio.sleep(1)
        if calls is not None and server is None:
            raise RuntimeError("the socket for calls can't be made")
        yield
        if server is not None:
            server.close()
        for t in listening:
            t.cancel()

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
    files = None
    if os.environ.get("SIGNAL_FILE_LOCK") == "1":
        if door is None or not upstream.startswith("unix:"):
            raise SystemExit("SIGNAL_FILE_LOCK=1 needs SIGNAL_DOOR=1")
        try:
            from core import approvals              # the yes in the app; Signal is enough without it
            box = approvals.at()
        except Exception as exc:  # noqa: BLE001
            log.info("no questions in the app: %s", type(exc).__name__)
            box = None
        files = file_lock.FileLock(os.environ.get("SIGNAL_FILE_LOCK_OWNER", "").split(","), door.name_of, box=box)
    app = build_app(upstream, log_path, door=door, files=files)
    if door is not None and upstream.startswith("unix:"):
        socket = upstream.removeprefix("unix:")
        calls = os.environ.get("SIGNAL_DOOR_CALLS")
        for_calls = signal_door.CallsSocket(door, calls, socket, always=files is not None) if calls else None
        app.router.lifespan_context = _beside(for_calls, files, socket)
    uvicorn.run(
        app,
        host=host or "0.0.0.0",
        port=int(port),
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
