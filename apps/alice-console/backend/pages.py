"""Pages in the app: ``/#pages`` and ``/#page/<page>`` (frontend/page.js, pages.js).

Documents the owner and Alice write together. The rules and the files are in
``src/core/pages.py`` of Alice's code, loaded by its path like ``parts_page.py`` does with the
switches; her side is ``bin/page``. Nothing is kept here.

* ``GET  /api/pages``                       the list; ``{"on": false}`` while switched off
* ``POST /api/pages``                       ``{title, text}`` → a new page of the owner's
* ``GET  /api/pages/{page}?tag=``           the page; ``{"same": true}`` if ``tag`` is still right
* ``GET  /api/pages/{page}/versions``       what changed when, by whom and why
* ``GET  /api/pages/{page}/versions/{n}``   the page as it was then
* ``GET  /api/pages/{page}/files/{name}``   a picture of the page
* ``POST /api/pages/{page}/{what}``         one of :data:`ACTIONS`; answers with the page as it is now

Switch: ``speaking.pages`` in the mind's ``config/alice.config.json`` (on unless ``false``), and the
part ``pages`` of :mod:`.parts`. Owner only: not in ``principals.HOUSEHOLD_ROUTES``, and checked here
again. Sign-in, Origin and size limits are the middleware's, as everywhere.
"""
from __future__ import annotations

import importlib.util
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

import yaml
from fastapi import Body, Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("alice-console.pages")

CORE = "src/core/pages.py"

TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def load(repo: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("alice_console_pages", repo / CORE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _text(body: dict[str, Any], name: str) -> str:
    value = body.get(name)
    if value is not None and not isinstance(value, str):
        raise HTTPException(400, f"{name}: bad value")
    return value or ""


def _number(body: dict[str, Any], name: str) -> int:
    value = body.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise HTTPException(400, f"{name}: bad value")
    return value


def _ids(body: dict[str, Any]) -> list[str] | None:
    ids = body.get("ids")
    if ids is not None and not (isinstance(ids, list) and len(ids) <= 2000 and all(isinstance(i, str) for i in ids)):
        raise HTTPException(400, "ids: bad value")
    return ids


#: What the owner can do with a page → what it answers, if anything.
ACTIONS: dict[str, Callable[[Any, str, dict[str, Any], dict[str, Any]], Any]] = {
    "edit": lambda s, p, b, _w: s.edit(p, _text(b, "block"), _text(b, "md"), base=_number(b, "base"), edit=_text(b, "edit"),
                                       done=b.get("done") is True, after=_text(b, "after")),
    "add": lambda s, p, b, _w: s.add(p, _text(b, "after"), _text(b, "md"), key=_text(b, "key")),
    "remove": lambda s, p, b, _w: s.remove(p, _text(b, "block"), base=_number(b, "base")),
    "rename": lambda s, p, b, _w: s.rename(p, _text(b, "title")),
    "opened": lambda s, p, _b, _w: s.opened(p),
    "put-away": lambda s, p, b, _w: s.put_away(p, b.get("away") is True),
    "seen": lambda s, p, b, _w: s.saw(p, _number(b, "rev"), _ids(b)),
    "unseen": lambda s, p, b, _w: s.unsee(p, _text(b, "key")),
    "offer": lambda s, p, b, _w: s.decide(p, _text(b, "offer"), b.get("accept") is True),
    "restore": lambda s, p, b, _w: s.restore(p, _number(b, "version")),
    "comment": lambda s, p, b, w: s.comment(p, _text(b, "text"), key=_text(b, "key"), anchor=b.get("anchor"), to=_text(b, "to"), **w),
    "ask-again": lambda s, p, b, w: s.ask_again(p, _text(b, "comment"), owner=w["owner"]),
    "close-comment": lambda s, p, b, _w: s.close(p, _text(b, "comment")),
}


class Documents:
    """What the routes of the old pages (:mod:`.nav`) and reading aloud need of these."""

    def __init__(self, repo: Path, mind: Path) -> None:
        # A host may have the app's own files only; then there are no documents there.
        self.core = load(repo) if (repo / CORE).is_file() else None
        self.mind = mind
        self.pages = self.core.Pages(mind) if self.core else None

    def agent(self) -> str:
        """What the agent of this house is called (``personae.yml``)."""
        try:
            name = yaml.safe_load((self.mind / "personae.yml").read_text(encoding="utf-8"))["agent"]["name"]
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
            name = ""
        return self.core.one_line(name, 40) or "Alice"

    def on(self) -> bool:
        return self.core is not None and self.core.enabled(self.mind)

    def listed(self) -> list[dict[str, Any]]:
        return [{"slug": p["id"], "title": p["title"], "doc": True, "hidden": p["away"]} for p in self.pages.list()] if self.on() else []

    def markdown(self, page: str) -> str | None:
        """The page as one text, its title first; ``None``: it isn't one of these."""
        try:
            p = self.pages.current(page) if self.on() else None
        except self.core.PageError:
            return None
        if p is None:
            return None
        text = "\n\n".join(b["md"] for b in p["blocks"])
        return text if text.startswith("# ") else f"# {p['title']}\n\n{text}"


class Answers:
    """Alice's answers to comments, each once, for the notifications (push.py). Her command writes the files without
    the app, so they are looked at, like the chat; a page whose file hasn't changed isn't read."""

    FRESH_S = 600      # older ones came with a page that was put back, from a copy of the mind say

    def __init__(self, docs: Documents) -> None:
        self.docs = docs
        self._files: dict[str, tuple[int, int, int]] = {}
        self._seen: dict[str, set[str]] | None = None

    def reset(self) -> None:
        """Nobody is told just now: what comes until then is known from the start."""
        self._files, self._seen = {}, None

    def _old(self, at: str) -> bool:
        try:
            return (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds() > self.FRESH_S
        except (ValueError, TypeError):
            return True

    def new(self) -> list[dict[str, Any]]:
        if not self.docs.on():
            self.reset()
            return []
        first, out = self._seen is None, []
        seen = self._seen = self._seen or {}
        for f in self.docs.pages.root.glob("*/page.json"):
            page = f.parent.name
            try:
                s = f.stat()
                if self._files.get(page) == (is_now := (s.st_ino, s.st_mtime_ns, s.st_size)):
                    continue
                rows = self.docs.pages.answers(page)
            except (self.docs.core.PageError, OSError, KeyError, TypeError):
                continue                       # being put back, or damaged: the next look
            self._files[page] = is_now
            had = seen.setdefault(page, set())
            out += [r for r in rows if not first and r["id"] not in had and not self._old(r["at"])]
            had.update(r["id"] for r in rows)
        return out


def register(app: FastAPI, m: ModuleType, frontend_dir: Path, docs: Documents) -> None:
    for asset, ctype in (("page.js", "application/javascript"), ("pages.js", "application/javascript"),
                         ("page.css", "text/css")):
        def _asset(asset: str = asset, ctype: str = ctype) -> Response:
            return FileResponse(frontend_dir / asset, media_type=ctype)

        app.add_api_route(f"/{asset}", _asset, methods=["GET"], include_in_schema=False)

    core, pages = docs.core, docs.pages

    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    def on(s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        if not docs.on():
            raise HTTPException(404, "pages are switched off")
        return s

    async def do(work: Callable[[], Any]) -> Any:
        try:
            return await run_in_threadpool(work)
        except core.PageError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except OSError as exc:
            log.exception("a page couldn't be read or stored")
            raise HTTPException(507, f"Not saved: the page's file can't be written ({type(exc).__name__}).") from exc

    @app.get("/api/pages")
    async def listing(_s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        if not docs.on():
            return {"on": False, "pages": []}
        return {"on": True, "pages": await do(pages.list), "agent": docs.agent()}

    @app.post("/api/pages")
    async def page_new(body: dict[str, Any] = Body(...), _s: dict[str, Any] = Depends(on)) -> dict[str, Any]:
        made = await do(lambda: pages.create(_text(body, "title"), _text(body, "text"), by=core.OWNER))
        return {"id": made["id"]}

    @app.get("/api/pages/{page}")
    async def page(page: str, tag: str = "", _s: dict[str, Any] = Depends(on)) -> dict[str, Any]:
        return await do(lambda: {**pages.view(page, tag or None), "agent": docs.agent()})

    @app.get("/api/pages/{page}/versions")
    async def page_versions(page: str, _s: dict[str, Any] = Depends(on)) -> dict[str, Any]:
        return {"versions": await do(lambda: pages.versions(page))}

    @app.get("/api/pages/{page}/versions/{n}")
    async def page_version(page: str, n: int, _s: dict[str, Any] = Depends(on)) -> dict[str, Any]:
        return await do(lambda: pages.version(page, n))

    @app.get("/api/pages/{page}/files/{name}")
    async def page_file(page: str, name: str, _s: dict[str, Any] = Depends(on)) -> Response:
        def read() -> tuple[str, bytes]:
            data = pages.file(page, name).read_bytes()
            return core.picture_type(data), data

        kind, data = await do(read)
        if kind not in TYPES:
            raise HTTPException(404, "there is no such picture")
        return Response(data, media_type=TYPES[kind], headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/pages/{page}/{what}")
    async def page_do(page: str, what: str, body: dict[str, Any] = Body(...), s: dict[str, Any] = Depends(on)) -> dict[str, Any]:
        if what not in ACTIONS:
            raise HTTPException(404, "not found")
        who = {"owner": core.one_line(m._session_principal(s).display_name, 40), "say": m._without_secrets}

        def work() -> dict[str, Any]:
            result = ACTIONS[what](pages, page, body, who)
            return {"result": result, "page": {**pages.view(page), "agent": docs.agent()}}
        return await do(work)
