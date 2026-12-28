"""The model for Claude Code in the third arm: Anthropic's API in front, the same
address pi uses behind it.

Claude Code can't talk to the proxy (it has no ``/v1/messages``). llama-server
can, but the proxy, which shares out the model's two caches, doesn't see what
goes there directly and would give a long session's cache away. LiteLLM keeps
the text of its requests. So this translates, in the shadow's own process, and
it is also the only address Claude Code can reach.

What pi sends and Claude Code doesn't, or the other way round, ends here: the
model, the longest reply, sampling and thinking are pi's (that is: the server's
own), whatever Claude Code asks for. Images become the words pi puts for them.

Two more things happen to a request, both of them in ``policy``'s favour: the
refusal Claude Code wrote down for a call that was not carried out is exchanged
for the made-up result, and requests that are not part of the turn (a title for
the session, say) get an "ok" without asking the model.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import secrets
import socket
import time
from typing import Any, AsyncIterator, Callable, Mapping, Optional

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from kernels.tool_bridge import _Server

from .harness import ModelCall
from .loops import LoopGuard

#: pi's words for what it can't send (transform-messages.js, openai-completions.js).
IMAGE = "(image omitted: model does not support images)"
TOOL_IMAGE = "(tool image omitted: model does not support images)"
NO_OUTPUT = "(no tool output)"

_PING_S = 10.0
#: So long a refusal keeps its own HTTP status; later it has to go into the stream.
_STATUS_S = 5.0
_STOP = {"tool_calls": "tool_use", "length": "max_tokens"}


def _said(parts: list[str]) -> str:
    """One message's blocks. The chat template puts nothing between them, so
    neither does this, but behind a note of Claude Code's a new line begins."""
    return "".join(p + "\n" if p.endswith("</system-reminder>") and p is not parts[-1] else p for p in parts)


def _texts(content: Any, image: str) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    out: list[str] = []
    for b in content or []:
        if b.get("type") == "text":
            if b.get("text"):
                out.append(b["text"])
        elif b.get("type") == "image":
            if out[-1:] != [image]:  # pi says it once for several in a row
                out.append(image)
        elif b.get("type") not in ("thinking", "redacted_thinking", "tool_use", "tool_result"):
            out.append(f"({b.get('type')} omitted)")
    return out


Results = Mapping[str, tuple[str, bool]]


def to_openai(body: dict[str, Any], results: Results = {}) -> list[dict[str, Any]]:  # noqa: B006
    """The messages of an Anthropic request as pi would send them. ``results``:
    what a call is to have answered, by its id."""
    out: list[dict[str, Any]] = []
    system = "\n".join(_texts(body.get("system"), IMAGE))
    if system:
        out.append({"role": "system", "content": system})
    for m in body["messages"]:
        content = m["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if m["role"] == "assistant":
            message: dict[str, Any] = {"role": "assistant", "content": "".join(_texts(blocks, IMAGE)) or None}
            thoughts = [b["thinking"] for b in blocks if b.get("type") == "thinking" and b["thinking"].strip()]
            if thoughts:
                message["reasoning_content"] = "\n".join(thoughts)
            calls = [
                {"id": b["id"], "type": "function",
                 "function": {"name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)}}
                for b in blocks if b.get("type") == "tool_use"
            ]
            if calls:
                message["tool_calls"] = calls
            if calls or message["content"]:
                out.append(message)
            continue
        for b in blocks:
            if b.get("type") == "tool_result":
                texts = _texts(b.get("content"), TOOL_IMAGE)
                if b["tool_use_id"] in results:
                    # Behind the refusal there may be a note of the harness.
                    texts = [results[b["tool_use_id"]][0], *texts[1:]]
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": "\n".join(texts) or NO_OUTPUT})
        said = _said(_texts(blocks, IMAGE))
        if said:
            # Later "system" messages are notes of the harness, too.
            out.append({"role": "user", "content": said})
    return out


def _tools(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"type": "function", "function": {
            "name": t["name"], "description": t.get("description") or "", "parameters": t["input_schema"]}}
        for t in body.get("tools") or [] if "input_schema" in t
    ]


def _usage(raw: Mapping[str, Any]) -> dict[str, int]:
    cached = int((raw.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return {
        "read": int(raw.get("prompt_tokens") or 0) - cached,
        "cached": cached,
        "written": int(raw.get("completion_tokens") or 0),
    }


class _Reply:
    """The model's answer, from OpenAI's chunks to Anthropic's events."""

    def __init__(self) -> None:
        self.text = ""
        self.calls: list[dict[str, Any]] = []
        self.stop = ""
        self.usage: dict[str, int] = {}
        self._index = -1
        self._kind = ""  # of the block that is open: "text", "thinking" or a call's number

    def _block(self, kind: str, start: dict[str, Any]) -> list[dict[str, Any]]:
        if self._kind == kind:
            return []
        out = self._close()
        self._index += 1
        self._kind = kind
        return [*out, {"type": "content_block_start", "index": self._index, "content_block": start}]

    def _close(self) -> list[dict[str, Any]]:
        if not self._kind:
            return []
        out = []
        if self._kind == "thinking":  # Claude Code drops thoughts without one
            out.append(self._delta({"type": "signature_delta", "signature": "bG9jYWw="}))
        self._kind = ""
        return [*out, {"type": "content_block_stop", "index": self._index}]

    def _delta(self, delta: dict[str, Any]) -> dict[str, Any]:
        return {"type": "content_block_delta", "index": self._index, "delta": delta}

    def feed(self, chunk: dict[str, Any]) -> list[dict[str, Any]]:
        if chunk.get("usage"):
            self.usage = _usage(chunk["usage"])
        out: list[dict[str, Any]] = []
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if thought := delta.get("reasoning_content"):
                out += self._block("thinking", {"type": "thinking", "thinking": "", "signature": ""})
                out.append(self._delta({"type": "thinking_delta", "thinking": thought}))
            if text := delta.get("content"):
                self.text += text
                out += self._block("text", {"type": "text", "text": ""})
                out.append(self._delta({"type": "text_delta", "text": text}))
            for call in delta.get("tool_calls") or []:
                function = call.get("function") or {}
                kind = str(call["index"])
                if self._kind != kind:
                    # An id of ours: Claude Code loses the result of a "call_1_0"
                    # when there was a "call_1" before. The model never sees them.
                    call_id = f"toolu_{secrets.token_hex(12)}"
                    self.calls.append({"id": call_id, "name": function["name"], "json": ""})
                    out += self._block(
                        kind, {"type": "tool_use", "id": call_id, "name": function["name"], "input": {}})
                if part := function.get("arguments"):
                    self.calls[-1]["json"] += part
                    out.append(self._delta({"type": "input_json_delta", "partial_json": part}))
            self.stop = choice.get("finish_reason") or self.stop
        return out

    def end(self) -> list[dict[str, Any]]:
        return [
            *self._close(),
            {
                "type": "message_delta",
                "delta": {"stop_reason": _STOP.get(self.stop, "end_turn"), "stop_sequence": None},
                "usage": {
                    "input_tokens": self.usage.get("read", 0),
                    "cache_read_input_tokens": self.usage.get("cached", 0),
                    "cache_creation_input_tokens": 0,
                    "output_tokens": self.usage.get("written", 0),
                },
            },
            {"type": "message_stop"},
        ]


class UpstreamError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status

    def body(self) -> dict[str, Any]:
        kind = "invalid_request_error" if self.status == 400 else "api_error"
        return {"type": "error", "error": {"type": kind, "message": str(self)}}


class Gateway:
    """Serves one shadow turn. Use as ``async with Gateway(...) as g``."""

    def __init__(
        self,
        *,
        url: str,
        key: str,
        headers: Mapping[str, str],
        model: str,
        max_tokens: int,
        is_turn: Callable[[set[str]], bool],
        results: Results,
        guard: Optional[LoopGuard] = None,
    ) -> None:
        self._url = f"{url.rstrip('/')}/chat/completions"
        self._headers = {**headers, "authorization": f"Bearer {key}"}
        self._fixed = {
            "model": model, "stream": True, "stream_options": {"include_usage": True},
            "max_completion_tokens": max_tokens,
        }
        #: Whether a request with these tools belongs to the turn.
        self._is_turn = is_turn
        self._results = results
        self._guard = guard or LoopGuard()
        #: Called when the model doesn't stop calling (:mod:`.loops`).
        self.on_loop: Callable[[], None] = lambda: None
        self.token = secrets.token_urlsafe(32)
        self.url = ""
        self.requests: list[ModelCall] = []
        self.texts: list[str] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.offered: set[str] = set()
        self.aside = 0  # requests that never got to the model

    async def __aenter__(self) -> "Gateway":
        sock = socket.create_server(("127.0.0.1", 0))
        sock.setblocking(False)
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = Starlette(routes=[
            Route("/v1/messages", self._messages, methods=["POST"]),
            Route("/v1/messages/count_tokens", self._count, methods=["POST"]),
        ])
        config = uvicorn.Config(
            app, log_level="warning", access_log=False, lifespan="off", timeout_graceful_shutdown=1)
        self._server = _Server(config)
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=30), trust_env=False)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self._server.should_exit = True
        with contextlib.suppress(Exception):
            await self._task
        await self._client.aclose()

    def _authorized(self, request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("x-api-key", "").encode(), self.token.encode())

    async def _count(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        return JSONResponse({"input_tokens": len(await request.body()) // 4})

    async def _messages(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        body = await request.json()
        tools = _tools(body)
        names = {t["function"]["name"] for t in tools}
        if not self._is_turn(names):
            self.aside += 1
            return _made_up("ok", bool(body.get("stream")))
        if not body.get("stream"):
            return JSONResponse(UpstreamError(400, "only streams").body(), status_code=400)
        self.offered = names
        call = ModelCall(time.time())
        self.requests.append(call)
        messages = to_openai(body, self._results)
        self._note_results(body, messages)
        events = self._ask({**self._fixed, "messages": messages, "tools": tools}, call)
        first: asyncio.Queue[Any] = asyncio.Queue()
        reading = asyncio.create_task(_into(first, events))
        try:
            head = await asyncio.wait_for(first.get(), _STATUS_S)
        except TimeoutError:
            head = None
        except asyncio.CancelledError:
            reading.cancel()
            raise
        if isinstance(head, UpstreamError):
            return JSONResponse(head.body(), status_code=head.status)
        return StreamingResponse(_stream(head, first, reading), media_type="text/event-stream")

    def _note_results(self, body: dict[str, Any], messages: list[dict[str, Any]]) -> None:
        """What the model gets to see of its calls."""
        texts = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
        failed = {
            b["tool_use_id"]: bool(b.get("is_error"))
            for m in body["messages"] if isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_result"
        }
        for c in self.tool_calls:
            if c["id"] in texts:
                made_up = self._results.get(c["id"])
                c["is_error"] = made_up[1] if made_up else failed[c["id"]]
                if "result" not in c:
                    self._guard.result(c["name"], c["args"], texts[c["id"]])
                c["result"] = texts[c["id"]]

    async def _ask(self, body: dict[str, Any], call: ModelCall) -> AsyncIterator[dict[str, Any]]:
        reply = _Reply()
        try:
            async with self._client.stream("POST", self._url, json=body, headers=self._headers) as upstream:
                if upstream.status_code != 200:
                    raw = (await upstream.aread()).decode("utf-8", "replace")
                    raise UpstreamError(upstream.status_code, _reason(raw))
                async for line in upstream.aiter_lines():
                    if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                        continue
                    chunk = json.loads(line[5:])
                    if chunk.get("error"):
                        raise UpstreamError(500, _reason(line[5:]))
                    for event in reply.feed(chunk):
                        call.first = call.first or time.time()
                        yield event
            if not reply.stop:
                raise UpstreamError(502, "the model's answer broke off")
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            call.error = type(exc).__name__
            raise UpstreamError(502, f"the model can't be reached ({type(exc).__name__})") from exc
        except UpstreamError as exc:
            call.error = str(exc)
            raise
        call.ended, call.usage = time.time(), reply.usage
        call.stop = {"tool_calls": "toolUse"}.get(reply.stop, reply.stop)  # pi's word
        self.texts.append(reply.text)
        for c in reply.calls:
            self.tool_calls.append({"id": c["id"], "name": c["name"], "args": _args(c["json"])})
        self._guard.reply(len(reply.calls))
        if self._guard.over:
            self.on_loop()
        for event in reply.end():
            yield event


def _args(raw: str) -> Any:
    try:
        return json.loads(raw or "{}")
    except ValueError:
        return {"input": raw}


def _reason(raw: str) -> str:
    """The server's own words, never a request's."""
    try:
        error = json.loads(raw)["error"]
        return str(error["message"] if isinstance(error, dict) else error)[:300]
    except (ValueError, KeyError, TypeError):
        return "the model refused the request"


async def _into(queue: asyncio.Queue[Any], events: AsyncIterator[dict[str, Any]]) -> None:
    try:
        async for event in events:
            queue.put_nowait(event)
        queue.put_nowait(None)
    except UpstreamError as exc:
        queue.put_nowait(exc)
    except Exception as exc:  # noqa: BLE001 — or the reader would wait for ever
        queue.put_nowait(UpstreamError(500, type(exc).__name__))


def _start() -> dict[str, Any]:
    return {"type": "message_start", "message": {
        "id": f"msg_{secrets.token_hex(12)}", "type": "message", "role": "assistant", "model": "local",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0}}}


def _line(event: dict[str, Any]) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()


async def _stream(head: Any, queue: asyncio.Queue[Any], reading: asyncio.Task[None]) -> AsyncIterator[bytes]:
    """With a sign of life while the model reads, which can take many minutes."""
    try:
        yield _line(_start())
        event = head or {"type": "ping"}
        while event is not None:
            if isinstance(event, UpstreamError):
                yield _line(event.body())
                return
            yield _line(event)
            try:
                event = await asyncio.wait_for(queue.get(), _PING_S)
            except TimeoutError:
                event = {"type": "ping"}
    finally:
        reading.cancel()  # closes the request: the model stops


def _made_up(text: str, stream: bool) -> Response:
    message = {**_start()["message"], "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
    if not stream:
        return JSONResponse(message)
    reply = _Reply()
    events = [_start(), *reply.feed({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}), *reply.end()]
    return Response(b"".join(map(_line, events)), media_type="text/event-stream")
