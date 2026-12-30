"""The Secrets page (frontend/secrets.js): one entry for each service Alice uses, with
its fields, whether the key works, and its colour. No route gives a value out.

* ``GET  /api/secrets``                  the services, the other secrets, how fresh the sign-in is
* ``POST /api/secrets/service/save``     ``{service, values: {field: value}, anyway}``: tested, then saved
* ``POST /api/secrets/service/test``     ``{service}``: ask the service about the saved one
* ``POST /api/secrets/service/old``      ``{service, gone}``: is the key that got out refused by now?
* ``POST /api/secrets/service/delete``   ``{service}``
* ``POST /api/secrets/save``             ``{name, value, replace}``: anything else
* ``POST /api/secrets/delete``           ``{name}``

A value comes in the body of one request and goes straight to the service's own test
(``secret_checks.py``) and into its file (``secret_store.py``). Bodies are read by hand:
FastAPI's own check would quote what it doesn't like in its answer. Errors are logged by
their kind only.

Owner only (not in ``principals.HOUSEHOLD_ROUTES``, and checked here again). All but
the test of a saved key need a sign-in from the last minutes (``security.require_fresh``; the
page renews it with ``/api/account/fresh/*``), https, and a request that the browser
says comes from this page.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import secret_services, secret_store, security
from .secret_store import Exists, SecretError, SecretStore

log = logging.getLogger("alice-console.secrets")

#: Room for the JSON around a value of the full length, every character escaped.
MAX_BODY = 8 * secret_store.MAX_BYTES


def tell_alice(surface_dir: Path, name: str, what: str, size: int | None = None, *, service: dict[str, Any] | None = None) -> bool:
    """A turn for Alice that says what happened and when, and never the value."""
    text = f"Secret {name} {what}, {time.strftime('%Y-%m-%d %H:%M')}"
    if size is not None:
        text += f", {size} bytes"
    if service:
        text += f".\n\nThis is the key for {service['name']}. {service['check']['text']}"
    text = text.rstrip(".")
    if what != "deleted":
        text += f".\n\nUse it with `alice-secret use {name} -- <command>`; the file is never opened or printed"
        if service:
            text += (f". Where it has to be put as well, by paths only: `alice-secret apply {service['service']} --dry-run`, on the host")
        text += (f". If a key is ever printed, or stands where it doesn't belong: `alice-secret mark {service['service'] if service else name} "
                 f"yellow --why \"...\"` in the same turn (`alice-secret mark --help` says when it is red)")
    return secret_services.surface(surface_dir, name, text + ".")


def register(app: FastAPI, m: ModuleType) -> None:
    def tell(name: str, what: str, size: int | None = None, **kw: Any) -> bool:
        return tell_alice(m.ALICE_MIND / "inner/surface", name, what, size, **kw)

    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    async def change(request: Request, s: dict[str, Any], do: Callable[[SecretStore, dict], dict], *, fresh: bool = True) -> dict:
        if not m._session_transport_ok(request):
            raise HTTPException(403, f"This needs https. Open {security.HOME_URL}")
        # The middleware has compared Origin with Host. Here it has to be there.
        if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, "cross-origin request refused")
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "JSON only")
        if fresh:
            security.require_fresh(s)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "bad request")
        try:
            return await run_in_threadpool(do, SecretStore(secret_store.folder()), body)
        except secret_services.Refused as e:
            return {"saved": False, "check": e.result}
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
        try:
            view = secret_services.view(SecretStore(secret_store.folder()), m.ALICE_MIND)
        except Exception as e:  # noqa: BLE001 — a trace may show what is in a file
            log.error("the secrets can't be listed: %s", type(e).__name__)
            raise HTTPException(500, "The list can't be read on the server.") from None
        return {**view, "fresh_for": max(0, int(left)),
                "password": not m.passkey_only()}

    @app.post("/api/secrets/save")
    async def save(request: Request, s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        def do(store: SecretStore, body: dict) -> dict:
            name, value = secret_store.checked_name(body.get("name")), body.get("value")
            data = secret_store.tidy(value if isinstance(value, str) else "")
            for x in secret_services.catalogue()["services"]:
                if name in secret_services.files(x):
                    raise SecretError(f"{name} is the key for {x['name']}. Save it there, in the list.")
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

    def of_service(what: str) -> Callable[[SecretStore, dict], dict]:
        def do(store: SecretStore, body: dict) -> dict:
            sid = body.get("service")
            if what == "save":
                r = secret_services.save(store, m.ALICE_MIND, sid, body.get("values"), anyway=body.get("anyway") is True)
                log.info("secret for %s saved (%s), test: %s", r["service"], r["state"], r["check"]["state"])
                r["told"] = tell(r["files"][0], "received" if r["state"] == "new" else "received, replaces the old one", r["bytes"], service=r)
                return {"saved": True, **r}
            if what == "test":
                r = secret_services.test(store, m.ALICE_MIND, sid)
                log.info("secret for %s tested: %s", r["service"], r["check"]["state"])
                return r
            if what == "old":
                r = secret_services.old_one(store, m.ALICE_MIND, sid, gone=body.get("gone") is True)
                log.info("old secret for %s: %s", r["service"], r["state"])
                return r
            r = secret_services.forget(store, m.ALICE_MIND, sid)
            log.info("secret for %s deleted", r["service"])
            return {**r, "told": tell(r["files"][0], "deleted")}
        return do

    def route(what: str) -> None:
        async def handler(request: Request, s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
            return await change(request, s, of_service(what), fresh=what != "test")

        app.add_api_route(f"/api/secrets/service/{what}", handler, methods=["POST"], name=f"secret_service_{what}")

    for what in ("save", "test", "old", "delete"):
        route(what)
