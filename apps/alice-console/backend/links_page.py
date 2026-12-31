"""Config → Another Alice: messages between two households (frontend/links.js).

* ``GET  /api/links``  how it stands: on or off, an open invitation, the partners
* ``POST /api/links``  ``{"do": "switch" | "invite" | "withdraw" | "join" | "confirm" | "pause" | "move" | "remove", …}``
  → how it stands then

Alice's daemon does it and keeps it (``src/alice_speaking/links``); this passes the request on, the way an edited message
goes. The key of the connection never comes here. The invitation code does, for the owner to send, and is not logged.

Owner only (not in ``principals.HOUSEHOLD_ROUTES``, and checked here again), and only from this page.
"""
from __future__ import annotations

import logging
from types import ModuleType
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("alice-console.links")

DO = frozenset({"switch", "invite", "withdraw", "join", "confirm", "pause", "move", "remove"})
FIELDS = ("on", "id", "name", "address", "code")


def register(app: FastAPI, m: ModuleType) -> None:
    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    async def ask(do: str, **more: Any) -> dict[str, Any]:
        status, body = await run_in_threadpool(m._daemon_context_call, {"action": "link", "do": do, **more})
        if status == 200 and "partners" in body:
            return body
        if status == 409:
            raise HTTPException(409, str(body.get("error") or "That didn't work."))
        log.warning("links: %s: %s", do, status)
        if status == 503:
            raise HTTPException(503, "Alice isn't running, or is just starting. Try again in a moment.")
        # An Alice from before this page takes it for a request about the chat.
        raise HTTPException(502, "Alice gave no answer to this. She may have to be updated or restarted.")

    @app.get("/api/links")
    async def links_get(_s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        return await ask("view")

    @app.post("/api/links")
    async def links_do(request: Request, _s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        # The middleware has compared Origin with Host. Here it has to be there.
        if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, "cross-origin request refused")
        try:
            body = await request.json()
            do = body["do"]
        except (ValueError, KeyError, TypeError):
            raise HTTPException(400, "not a request") from None
        if not isinstance(do, str) or do not in DO:
            raise HTTPException(400, "not a request")
        given = {k: body[k] for k in FIELDS if isinstance(body.get(k), (str, bool)) and len(str(body[k])) <= 1000}
        got = await ask(do, **given)
        log.info("links: %s", do)
        return got
