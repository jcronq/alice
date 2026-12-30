"""Takes requests in: A2A over a unix socket that only this user can open and nobody in a box.

Each call has to carry a ticket (:mod:`.ticket`). A request is accepted or declined at once; the work comes later, and whoever
asked looks after it with ``GetTask``.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from a2a.helpers import get_message_text, new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from alice_speaking.transports import a2a as _patched  # noqa: F401 — mends the SDK for this protobuf
from core.events import EventEmitter

from .people import Records
from .settings import Subject
from .store import DECLINED, WAITING, Requests, about, status
from .ticket import HEADER, Checker, Refused

log = logging.getLogger(__name__)

#: What the ticket said, for the code behind the check. Whatever a caller sends under this name is thrown away.
_ASKER = "x-alice-asker"
MAX_TEXT = 40_000
MAX_BODY = 1 << 20
MAX_WAITING = 20


class _Take(AgentExecutor):
    def __init__(self, subject: Subject, requests: Requests, records: Records, wake: Callable[[], None], events: EventEmitter) -> None:
        self._subject, self._requests, self._records = subject, requests, records
        self._wake, self._events = wake, events

    def _refusal(self, asker: dict[str, Any], text: str) -> str:
        kind = self._subject.kinds.get(asker["kind"])
        if kind is None:
            return f"nothing of the kind {asker['kind']!r} can be asked here, only {', '.join(self._subject.kinds)}"
        if why := self._records.refusal(asker["person"], asker["way"], kind.needs, self._subject.may_at_all):
            return why
        if not text:
            return "there is nothing in the request"
        if len(text) > MAX_TEXT:
            return f"the request is too long (over {MAX_TEXT} characters)"
        theirs = [t for t in self._requests.open() if about(t).get("person") == asker["person"]]
        if len(theirs) >= MAX_WAITING:
            return f"{len(theirs)} requests of theirs are waiting already"
        return ""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        asker = json.loads(context.call_context.state["headers"][_ASKER])
        text = (get_message_text(context.message) or "").strip() if context.message else ""
        task = new_task_from_user_message(context.message)
        why = self._refusal(asker, text)
        task.status.CopyFrom(status(DECLINED, why) if why else status(WAITING, "accepted"))
        task.metadata.Clear()       # what the caller put there counts for nothing
        task.metadata.update({k: asker[k] for k in ("person", "way", "conversation", "kind")} | {"at": time.time()})
        self._events.emit("subject_request", agent=self._subject.name, request=task.id, person=asker["person"],
                          kind=asker["kind"], outcome="declined" if why else "accepted", why=why)
        await event_queue.enqueue_event(task)
        await self._requests.save(task)         # the server does it, too, but later
        if not why:
            self._wake()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("a request can't be taken back yet")


class _Checked:
    """Before anything of a call is read, its ticket is."""

    def __init__(self, app: Any, checker: Checker, events: EventEmitter) -> None:
        self._app, self._checker, self._events = app, checker, events

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self._app(scope, receive, send)
        request, body = Request(scope, receive), b""
        async for part in request.stream():
            body += part
            if len(body) > MAX_BODY:
                return await JSONResponse({"error": "too large"}, 413)(scope, receive, send)
        try:
            asker = self._checker.check(request.headers.get(HEADER, ""), body)
        except Refused as exc:
            self._events.emit("subject_ticket_refused", why=str(exc))
            return await JSONResponse({"error": str(exc)}, 401)(scope, receive, send)
        given = False

        async def again() -> dict[str, Any]:
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": body, "more_body": False}

        headers = [(k, v) for k, v in scope["headers"] if k.lower() != _ASKER.encode()]
        headers.append((_ASKER.encode(), json.dumps(asker).encode()))
        await self._app({**scope, "headers": headers}, again, send)


def card(subject: Subject) -> AgentCard:
    return AgentCard(
        name=f"alice-{subject.name}", description=f"{subject.title}. Answers only the household's Alice.", version="1",
        capabilities=AgentCapabilities(streaming=False), default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        supported_interfaces=[AgentInterface(url="http://subject/", protocol_binding="JSONRPC", protocol_version="1.0")],
        skills=[AgentSkill(id=k.name, name=k.name, description=k.about or k.needs, tags=[k.needs]) for k in subject.kinds.values()])


def app(subject: Subject, requests: Requests, records: Records, checker: Checker, *, wake: Callable[[], None],
        events: EventEmitter) -> Any:
    this = card(subject)
    handler = DefaultRequestHandler(agent_executor=_Take(subject, requests, records, wake, events), task_store=requests, agent_card=this)
    return _Checked(Starlette(routes=[*create_agent_card_routes(this), *create_jsonrpc_routes(handler, "/")]), checker, events)


__all__ = ["app", "card"]
