"""The people file, for the owner alone. There is no page for it yet, only these:

* ``GET  /api/people``         who there is, their rings, roles and ways in; ``seen``, which a change has to bring back
* ``POST /api/people/change``  ``{seen, do, id, fields | mode}`` (``core/people/edit.py``):
  ``add``, ``change``, ``remove`` somebody, ``mode``, ``takes_over``

A change needs a sign-in from the last minutes, https, and a request that the browser says comes from this page
(``security.from_this_page``). The first file is made on the host with ``bin/alice-people propose``.
"""
from __future__ import annotations

import logging
import sys
from types import ModuleType
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import people, security

log = logging.getLogger("alice-console.people")


def register(app: FastAPI, m: ModuleType) -> None:
    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    def parts() -> tuple[ModuleType, ModuleType, ModuleType]:
        if (c := people.core()) is None:
            raise HTTPException(404, "this host has no record of the people")
        __import__(f"{c.__name__}.edit")
        return c, sys.modules[f"{c.__name__}.edit"], sys.modules[f"{c.__name__}.record"]

    @app.get("/api/people")
    def there(s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        c, edit, record = parts()
        path = c.file_in(m.ALICE_MIND)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"there": False, "mode": c.OFF}
        try:
            record.parse(text)
            doc = record.load_doc(text)
        except record.Broken as e:
            return {"there": True, "mode": record.mode_in(text), "broken": str(e)}
        cat = record.catalogue()
        return {"there": True, "seen": edit.digest(text), **doc, "mode": record.mode_of(doc.get("mode")),
                "catalogue": {"permissions": cat.permissions, "roles": {k: sorted(v) for k, v in cat.roles.items()},
                              "home_admins_only": sorted(cat.home_admins_only), "rings": record.RINGS[1:]}}

    @app.post("/api/people/change")
    async def change(request: Request, s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        body = await security.from_this_page(m, request, s)
        c, edit, record = parts()
        path = c.file_in(m.ALICE_MIND)
        me = m._session_principal(s).id
        try:
            seen = await run_in_threadpool(lambda: edit.write(path, body, seen=str(body.get("seen") or ""), by=me))
        except edit.Changed:
            raise HTTPException(409, "It has been changed meanwhile. Look at it again.") from None
        except record.Broken as e:
            raise HTTPException(400, str(e)) from None
        except FileNotFoundError:
            raise HTTPException(404, "There is no people file yet.") from None
        except Exception as e:  # noqa: BLE001 — a trace may show addresses
            log.error("the people file couldn't be changed: %s", type(e).__name__)
            raise HTTPException(500, "That didn't work on the server. Look at the list before you try again.") from None
        log.info("people: %s by %s", body.get("do"), me)
        return {"ok": True, "seen": seen}
