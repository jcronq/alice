"""What needs somebody's yes: shown, and answered, here (frontend/approvals.js, the iPhone app).

Alice's code writes requests into a folder that her container and this console share (``src/core/approvals.py`` there; this
is the other side of it, on a host that may not have that file). An answer is signed here, with a key that only this
console has: ``approvals-key.json`` next to the auth file. Her container doesn't see that folder. The public key goes to
``~/.config/alice/approvals.pub``, which her container has read-only.

* ``GET  /api/approvals``                    what is open for whoever is signed in
* ``GET  /api/approvals/{id}``               one of theirs, with its ``digest``; settled ones for a week
* ``GET  /api/approvals/{id}/file/{file}``   a file of it, if it still is the one that was asked about
* ``POST /api/approvals/{id}/seen``          they have it open
* ``POST /api/approvals/{id}/answer``        ``{action, digest}``: to exactly what stood under that digest, once

Everybody signed in has these routes, and in them only what is addressed to them. Every answer is a line in
``approvals-log.jsonl`` next to the auth file.

Off unless ``ALICE_CONSOLE_APPROVALS_DIR`` names that folder.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse

from . import push, task_alerts

log = logging.getLogger("alice-console.approvals")

ID_RE = re.compile(r"[0-9]{8}-[0-9a-f]{16}")
FILE_RE = re.compile(r"[0-9]{2}-[^/\\\x00-\x1f]{1,120}")
ACTIONS = ("approve", "decline")
POLL_S = 2.0
FIELDS = ("title", "does", "why", "text")
#: Shown on the page itself or in a tab of its own. Everything else is only offered as a download.
SHOWN = ("image/png", "image/jpeg", "image/gif", "image/webp", "audio/mpeg", "audio/mp4", "audio/wav", "audio/x-wav", "audio/ogg", "video/mp4",
         "video/quicktime", "video/webm", "application/pdf", "text/plain")


def signed_words(rid: str, digest: str, action: str, by: str, at: float) -> bytes:
    return "\n".join(("alice-approval-1", rid, digest, action, by, repr(float(at)))).encode()


def kind_of(name: str) -> tuple[str, str]:
    """(how the page shows it, its type)"""
    ctype = "text/plain" if name.lower().endswith((".txt", ".md")) else mimetypes.guess_type(name)[0] or ""
    if ctype not in SHOWN:
        return "other", "application/octet-stream"
    top = ctype.split("/")[0]
    return top if top in ("image", "audio", "video") else "document", ctype


def _json(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


class Approvals:
    def __init__(self, folder: Callable[[], Path | None], private: Callable[[], Path], public_key: Callable[[], Path],
                 clock: Callable[[], float] = time.time) -> None:
        """``private``: the folder with the auth file."""
        self._folder, self._private, self._public, self.clock = folder, private, public_key, clock
        self._key: Any = None

    @property
    def on(self) -> bool:
        return self._folder() is not None

    # ─── the key ───

    def _signer(self) -> Any:
        from cryptography.hazmat.primitives import serialization as s  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: PLC0415

        if self._key is None:
            path = self._private() / "approvals-key.json"
            if not path.exists():
                raw = Ed25519PrivateKey.generate().private_bytes(s.Encoding.Raw, s.PrivateFormat.Raw, s.NoEncryption())
                push._write_private_json(path, {"private": raw.hex(), "created": push._now_iso()})
            self._key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(json.loads(path.read_text())["private"]))
        return self._key

    def prepare(self) -> None:
        """The folder, the key, and its public half where Alice's code looks for it."""
        from cryptography.hazmat.primitives import serialization as s  # noqa: PLC0415

        folder = self._folder()
        if folder is None:
            return
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        public = self._signer().public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw).hex()
        path = self._public()
        if not path.exists() or path.read_text().strip() != public:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
            tmp.write_text(public + "\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)

    # ─── requests ───

    def _read(self, rid: str) -> tuple[dict[str, Any], str, Path] | None:
        folder = self._folder()
        if folder is None or not ID_RE.fullmatch(rid):
            return None
        here = folder / rid
        try:
            raw = (here / "request.json").read_bytes()
            d = json.loads(raw)
            if d["id"] != rid or d["v"] != 1 or not all(isinstance(d[k], str) for k in (*FIELDS, "for", "kind")) or not isinstance(d["files"], list):
                return None
            float(d["created"]), float(d["expires"])
            for f in d["files"]:
                if not FILE_RE.fullmatch(f["id"]) or not isinstance(f["name"], str) or not isinstance(f["sha256"], str):
                    return None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return d, hashlib.sha256(raw).hexdigest(), here

    def _counts(self, d: dict, digest: str, a: dict) -> bool:
        """Whether that file is an answer. One "by Signal" only settles it: Alice's side knows whether it was a yes."""
        if a.get("id") != d["id"] or a.get("digest") != digest or a.get("action") not in ACTIONS:
            return False
        if a.get("via") == "signal":
            return True
        try:
            self._signer().public_key().verify(bytes.fromhex(a["sig"]), signed_words(d["id"], digest, a["action"], d["for"], float(a["at"])))
            return True
        except Exception:  # noqa: BLE001 — somebody else's writing
            return False

    def view(self, rid: str, person: str) -> dict[str, Any] | None:
        """As the page shows it, if it is addressed to ``person`` ("" is the primary owner)."""
        got = self._read(rid)
        if got is None or got[0]["for"] != person:
            return None
        d, digest, here = got
        a = _json(here / "answer.json")
        answer = {"action": a["action"], "at": a.get("at"), "via": a.get("via")} if a and self._counts(d, digest, a) else None
        now = self.clock()
        state = (("approved" if answer["action"] == "approve" else "declined") if answer else "withdrawn" if (here / "closed.json").exists()
                 else "expired" if now >= d["expires"] else "open")
        return {"id": rid, "digest": digest, "state": state, **{k: d[k] for k in FIELDS}, "created": d["created"], "expires": d["expires"],
                "urgent": d.get("urgent") is True, "night": d.get("night") is True, "look_first": d.get("look_first") is not False, "answer": answer,
                "replaced_by": str(_json(here / "closed.json").get("replaced_by") or ""),
                "files": [{"id": f["id"], "name": f["name"], "bytes": f.get("bytes"), "kind": kind_of(f["name"])[0]} for f in d["files"]]}

    def open_ones(self, person: str) -> list[dict[str, Any]]:
        folder = self._folder()
        try:
            names = [p.name for p in folder.iterdir() if ID_RE.fullmatch(p.name)] if folder else []
        except OSError:
            names = []
        views = [v for n in names if (v := self.view(n, person)) and v["state"] == "open"]
        return sorted(views, key=lambda v: (not v["urgent"], v["created"]))

    def file(self, rid: str, fid: str, person: str) -> tuple[Path, str] | None:
        """Only as long as it is what was asked about."""
        got = self._read(rid)
        if got is None or got[0]["for"] != person:
            return None
        f = next((f for f in got[0]["files"] if f["id"] == fid), None)
        if f is None:
            return None
        path = got[2] / "files" / fid
        try:
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != f["sha256"]:
                return None
        except OSError:
            return None
        return path, f["name"]

    def answer(self, rid: str, person: str, by: str, action: str, digest: str) -> dict[str, Any]:
        v = self.view(rid, person)
        if v is None:
            raise HTTPException(404, "There is no such request.")
        if v["state"] != "open":
            raise HTTPException(409, {"approved": "You approved this already.", "declined": "You declined this already.",
                                      "withdrawn": "This isn't needed any more.", "expired": "The time for this is over, so it is a no."}[v["state"]])
        if digest != v["digest"]:
            raise HTTPException(409, "This changed after it was shown to you. Have another look first.")
        if action == "approve" and any(self.file(rid, f["id"], person) is None for f in v["files"]):
            raise HTTPException(409, "A file of this changed after you were asked, so it can't be approved.")
        at, folder = self.clock(), self._folder()
        assert folder is not None
        doc = {"id": rid, "digest": digest, "action": action, "for": person, "by": by, "via": "app", "at": at,
               "sig": self._signer().sign(signed_words(rid, digest, action, person, at)).hex()}
        path = folder / rid / "answer.json"
        tmp = path.with_name(f".answer.{secrets.token_hex(4)}")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            json.dump(doc, fh)
        try:
            os.link(tmp, path)             # the first answer stands
        except FileExistsError:
            old = _json(path)
            got = self._read(rid)
            if got is None or self._counts(got[0], got[1], old):
                raise HTTPException(409, "This is answered already.") from None
            os.replace(tmp, path)          # not an answer: nobody signed it
        finally:
            tmp.unlink(missing_ok=True)
        log_file = self._private() / "approvals-log.jsonl"
        with os.fdopen(os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": push._now_iso(), "by": by, "action": action, "id": rid, "digest": digest, "title": v["title"], "does": v["does"]},
                                ensure_ascii=False) + "\n")
        return {"ok": True, "state": "approved" if action == "approve" else "declined"}

    def told(self, rid: str) -> None:
        """A phone has it, or he has it open: Alice's side needn't write to him on Signal."""
        folder = self._folder()
        if folder is None or not ID_RE.fullmatch(rid):
            return
        try:
            with open(folder / rid / "told.json", "x") as fh:
                json.dump({"at": self.clock()}, fh)
        except OSError:
            pass

    # ─── the notification ───

    @staticmethod
    def task(v: dict[str, Any]) -> task_alerts.Task:
        """What he has to look at first says nothing of itself on a locked screen but its title."""
        look = v["look_first"]
        return task_alerts.Task(task_alerts.YES + v["id"], v["title"], f"/approve/{v['id']}", urgent=v["urgent"] or v["night"],
                                says="Alice needs your yes. Have a look first." if look else v["does"],
                                ask={"digest": v["digest"], "buttons": not look})


async def watch_loop(a: Approvals, alerts: task_alerts.Alerts, people: Callable[[], dict[str, str]], interval: float = POLL_S) -> None:
    """``people()``: ``{user name: person}``, "" for the primary owner."""
    before: set[str] = set(people())       # the first round tidies up after the last run
    while True:
        await asyncio.sleep(interval)
        try:
            for user, person in people().items():
                waiting = await asyncio.to_thread(a.open_ones, person)
                if not waiting and user not in before:
                    continue
                (before.add if waiting else before.discard)(user)
                alerts.update(user, [a.task(v) for v in waiting], book=task_alerts.YES, settle=0.0)
                await alerts.send(user)
                for v in waiting:
                    if alerts.reached(user, task_alerts.YES + v["id"]):
                        a.told(v["id"])
        except Exception:  # noqa: BLE001 — one bad round must not end the next ones
            log.warning("approvals: a round failed", exc_info=True)


def build_router(require_session: Callable, a: Approvals, person_of: Callable[[dict], str], alerts: task_alerts.Alerts) -> APIRouter:
    r = APIRouter(prefix="/api/approvals")
    private = {"Cache-Control": "no-store"}

    @r.get("")
    async def waiting(response: Response, s: dict = Depends(require_session)) -> dict:
        response.headers.update(private)
        return {"on": a.on, "open": await asyncio.to_thread(a.open_ones, person_of(s))}

    @r.get("/{rid}")
    async def one(rid: str, response: Response, s: dict = Depends(require_session)) -> dict:
        response.headers.update(private)
        if (v := a.view(rid, person_of(s))) is None:
            raise HTTPException(404, "There is no such request.")
        return v

    @r.get("/{rid}/file/{fid}")
    async def file(rid: str, fid: str, request: Request, s: dict = Depends(require_session)) -> Response:
        got = await asyncio.to_thread(a.file, rid, fid, person_of(s))
        if got is None:
            raise HTTPException(404, "This file isn't there, or it changed after you were asked.")
        path, name = got
        kind, ctype = kind_of(name)
        return FileResponse(path, media_type=ctype, filename=name, content_disposition_type="attachment" if kind == "other" else "inline", headers=private)

    @r.post("/{rid}/seen")
    async def seen(rid: str, s: dict = Depends(require_session)) -> dict:
        """They have the page open: its notification goes everywhere, and nothing comes by Signal."""
        if a.view(rid, person_of(s)) is None:
            raise HTTPException(404, "There is no such request.")
        alerts.seen(str(s.get("u") or ""), task_alerts.YES + rid, 1)
        a.told(rid)
        return {"ok": True}

    @r.post("/{rid}/answer")
    async def answer(rid: str, body: dict = Body(...), s: dict = Depends(require_session)) -> dict:
        action, digest = body.get("action"), body.get("digest")
        if action not in ACTIONS or not isinstance(digest, str):
            raise HTTPException(400, "bad answer")
        user = str(s.get("u") or "")
        out = await asyncio.to_thread(a.answer, rid, person_of(s), user, action, digest)
        alerts.update(user, [a.task(v) for v in a.open_ones(person_of(s))], book=task_alerts.YES, settle=0.0)     # it goes everywhere, now
        return out

    return r
