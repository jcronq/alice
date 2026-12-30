"""The Secrets page (frontend/secrets.js): the owner saves, replaces or deletes a
secret on the server, and sees names, dates and sizes. No route gives a value out.

* ``GET  /api/secrets``         the list, and whether the sign-in is fresh enough
* ``POST /api/secrets/save``    ``{name, value, replace}``
* ``POST /api/secrets/delete``  ``{name}``

A value comes in the body of one request and goes straight into its file
(``secret_store.py``). Bodies are read by hand: FastAPI's own check would quote what
it doesn't like in its answer. Errors are logged by their kind only.

Owner only (not in ``principals.HOUSEHOLD_ROUTES``, and checked here again). Both
POST routes need a sign-in from the last minutes (``security.require_fresh``; the
page renews it with ``/api/account/fresh/*``), https, and a request that the browser
says comes from this page.
"""
from __future__ import annotations

import logging
import os
import secrets
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import secret_store, security
from .secret_store import Exists, SecretError, SecretStore

log = logging.getLogger("alice-console.secrets")

#: Room for the JSON around a value of the full length, every character escaped.
MAX_BODY = 8 * secret_store.MAX_BYTES


def tell_alice(surface_dir: Path, name: str, what: str, size: int | None = None) -> bool:
    """A turn for Alice that says what happened and when, and never the value."""
    now = time.localtime()
    # An id of its own, or a second change on the same day would pass for a repeat.
    slug = f"secret-{name}-{secrets.token_hex(3)}"
    text = f"Secret {name} {what}, {time.strftime('%Y-%m-%d %H:%M', now)}"
    if size is not None:
        text += f", {size} bytes"
    if what != "deleted":
        text += f".\n\nUse it with `alice-secret use {name} -- <command>`; the file is never opened or printed"
    try:
        if not surface_dir.is_dir():
            return False
        path = surface_dir / f"{time.strftime('%Y-%m-%d-%H%M%S', now)}-{slug}.md"
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(f"---\ntype: secret\nsource: console\nsource-id: {slug}\nreply_expected: false\n"
                       f"created: {time.strftime('%Y-%m-%dT%H:%M:%S%z', now)}\n---\n\n{text}.\n")
        os.replace(tmp, path)
        return True
    except OSError as e:
        log.warning("Alice couldn't be told about a secret: %s", type(e).__name__)
        return False


def register(app: FastAPI, m: ModuleType) -> None:
    def tell(name: str, what: str, size: int | None = None) -> bool:
        return tell_alice(m.ALICE_MIND / "inner/surface", name, what, size)

    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    async def change(request: Request, s: dict[str, Any], do: Callable[[SecretStore, dict], dict]) -> dict:
        if not m._session_transport_ok(request):
            raise HTTPException(403, f"This needs https. Open {security.HOME_URL}")
        # The middleware has compared Origin with Host. Here it has to be there.
        if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, "cross-origin request refused")
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "JSON only")
        security.require_fresh(s)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "bad request")
        try:
            return await run_in_threadpool(do, SecretStore(secret_store.folder()), body)
        except Exists as e:
            raise HTTPException(409, str(e)) from None
        except SecretError as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # noqa: BLE001 — a trace may show what was being saved
            log.error("a secret couldn't be changed: %s", type(e).__name__)
            raise HTTPException(500, "That didn't work on the server. Look at the list before you try again.") from None

    @app.get("/api/secrets")
    def listed(s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        left = security.FRESH_AUTH_S - (time.time() - (s.get("at") or 0))
        return {"secrets": SecretStore(secret_store.folder()).names(), "fresh_for": max(0, int(left)),
                "password": not m.passkey_only()}

    @app.post("/api/secrets/save")
    async def save(request: Request, s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        def do(store: SecretStore, body: dict) -> dict:
            name, value = secret_store.checked_name(body.get("name")), body.get("value")
            data = secret_store.tidy(value if isinstance(value, str) else "")
            what = store.put(name, data, replace=body.get("replace") is True)
            log.info("secret %s saved (%s)", name, what)
            told = tell(name, "received" if what == "new" else "received, replaces the old one", len(data))
            return {"name": name, "state": what, "bytes": len(data), "told": told}

        return await change(request, s, do)

    @app.post("/api/secrets/delete")
    async def delete(request: Request, s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        def do(store: SecretStore, body: dict) -> dict:
            name = secret_store.checked_name(body.get("name"))
            store.remove(name)
            log.info("secret %s deleted", name)
            return {"name": name, "state": "deleted", "told": tell(name, "deleted")}

        return await change(request, s, do)
