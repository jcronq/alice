"""The household's side of the line: hands a request over and looks how far it is. Only httpx, no A2A SDK."""

from __future__ import annotations

import json
import uuid
from typing import Any, Optional

import httpx

from . import ticket
from .settings import Subject

TIMEOUT_S = 10.0


class Unreachable(RuntimeError):
    """The agent isn't running, or doesn't answer."""


async def call(subject: Subject, method: str, params: dict[str, Any], *, transport: Optional[httpx.AsyncBaseTransport] = None,
               **asker: str) -> dict[str, Any]:
    body = json.dumps({"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}).encode()
    headers = {"content-type": "application/json", "a2a-version": "1.0",
               ticket.HEADER: ticket.sign(ticket.key(subject.kept), body, to=subject.name, **asker)}
    try:
        async with httpx.AsyncClient(transport=transport or httpx.AsyncHTTPTransport(uds=str(subject.socket)), timeout=TIMEOUT_S,
                                     base_url="http://subject", trust_env=False) as client:
            answer = await client.post("/", content=body, headers=headers)
            got = answer.json()
    except (httpx.HTTPError, ValueError, OSError) as exc:
        raise Unreachable(type(exc).__name__) from exc
    if answer.status_code != 200 or "error" in got:
        why = got.get("error")
        raise Unreachable(str(why.get("message") if isinstance(why, dict) else why))
    return got["result"]


async def ask(subject: Subject, text: str, *, asked_by: str, way: str, conversation: str, kind: str, **kw: Any) -> dict[str, Any]:
    """The task, accepted or declined."""
    message = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": text}]}
    got = await call(subject, "SendMessage", {"message": message, "configuration": {"returnImmediately": True}},
                     asked_by=asked_by, way=way, conversation=conversation, kind=kind, **kw)
    return got["task"]


async def look(subject: Subject, request: str, **kw: Any) -> dict[str, Any]:
    return await call(subject, "GetTask", {"id": request}, **kw)


async def recent(subject: Subject, *, context: str = "", size: int = 20, **kw: Any) -> list[dict[str, Any]]:
    params = {"pageSize": size, **({"contextId": context} if context else {})}
    return (await call(subject, "ListTasks", params, **kw)).get("tasks") or []


def said(task: dict[str, Any]) -> str:
    parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
    return "".join(p.get("text") or "" for p in parts)


def asked(task: dict[str, Any]) -> str:
    first = (task.get("history") or [{}])[0]
    return "".join(p.get("text") or "" for p in first.get("parts") or [])
