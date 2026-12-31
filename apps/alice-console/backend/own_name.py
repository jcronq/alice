"""The two names of the owner: the one they sign in with, and what Alice calls them.

* **Sign-in name**: ``username`` in ``auth.json``. Nothing is kept under it. What belongs to the
  owner (picture, alerts, recordings, private calls, passkeys, chat) is kept under their id
  (principals.py), and changing the name writes that id down if it wasn't yet, so all of it stays.
  The names from before stay in ``earlier_names``: a session signed with one goes on, here and on
  the other devices, and signing it out still ends every copy of it.
  It takes the password or a passkey, each time. The file is not in Alice's container.
* **What Alice calls them**: ``user.called`` in the mind's ``personae.yml``, which she reads
  when she starts, and ``status-server/called`` for the texts around a chat message. ``user.name`` in
  personae.yml is left alone: by it her address book knows whose Alice she is.

Only the primary owner has these two. Everybody else signs in with their id.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import principals as pr
from .first_run import login_name

log = logging.getLogger("alice-console.own-name")

SHAPE = "One word, please: letters from a to z and digits, beginning with a letter. For example: robin"
CALLED = re.compile(r"[\w .'-]{1,40}")            # as status_site/owner.py has it: it goes into her prompt


# ─── the sign-in name ────────────────────────────────────────────────


def taken(m: ModuleType, name: str) -> str:
    """Why the owner can't sign in as ``name``. "": they can."""
    path = pr.principals_file(m.AUTH_FILE)
    if not path.exists():
        return ""
    unreadable = "The list of people who can sign in can't be read, so nobody can say whether that name is free. Nothing was changed."
    try:
        text = path.read_text()
        people = pr.parse(text, "")
    except (OSError, UnicodeDecodeError, pr.PrincipalsError):
        return unreadable
    for p in people.values():
        if p.primary:
            continue
        theirs = {p.id, login_name(p.display_name)}
        try:
            theirs.add(str(m._load_auth_for(p).get("username") or ""))
        except (OSError, ValueError):
            pass                                  # no sign-in yet: their id is reserved all the same
        if name in theirs:
            return f"{p.display_name} is already here under that name. Please choose another one."
    try:
        pr.parse(text, name)
    except pr.PrincipalsError:
        return "That name is too much like somebody else's here. Please choose another one."
    return ""


def earlier(auth: dict[str, Any] | None, new: str) -> dict[str, Any]:
    """``earlier_names`` for the next auth.json. The first one stays the first (ended.py)."""
    if not auth:
        return {}
    names = [n for n in dict.fromkeys(pr.names_of(auth)) if n]
    return {"earlier_names": names} if names and names != [new] else {}


def settle(m: ModuleType) -> None:
    """Picture and alerts from when they were kept under the sign-in name, where that isn't the id.
    Not after a change of name: by then they are where they belong, and what has the new name may be
    somebody else's."""
    from . import avatar

    auth = pr.primary_auth(m.AUTH_FILE)
    old = str(auth.get("username") or "")
    if not old or auth.get("earlier_names"):
        return
    me = pr.primary(m._principals_map()).id
    if old == me or old in m._principals_map():
        return
    was, now = avatar.avatar_path(m, old), avatar.avatar_path(m, me)
    try:
        if was.exists() and not now.exists():
            os.replace(was, now)
        m.app.state.push.store.rename(old, me)
    except OSError as e:
        log.error("what is kept under the sign-in name can't be moved (%s)", type(e).__name__)


# ─── what Alice calls them ───────────────────────────────────────────


def _personae(m: ModuleType) -> tuple[Path, Any]:
    """The file, and what is in it; ``None``: there is nothing here to change."""
    path = Path(m.ALICE_MIND) / "personae.yml"
    try:
        doc = m._ruamel().load(path.read_text(encoding="utf-8"))
        user = doc["user"]
        # With ``works_for`` she serves several people by the names listed there.
        if not str(user["name"] or "").strip() or doc["agent"].get("works_for"):
            return path, None
    except Exception:  # noqa: BLE001 — missing, not YAML, or of another shape
        return path, None
    return path, doc


def called(m: ModuleType) -> str | None:
    doc = _personae(m)[1]
    return None if doc is None else str(doc["user"].get("called") or doc["user"]["name"]).strip()


def _somebody_else(m: ModuleType, name: str, owner: str) -> bool:
    """Is that how she knows another person, here or in her address book?"""
    want = name.casefold()
    if any(want in (p.id, p.display_name.casefold()) for p in m._principals_map().values() if not p.primary):
        return True
    try:
        book = m._ruamel().load((Path(m.ALICE_MIND) / "config" / "principals.yaml").read_text(encoding="utf-8"))["principals"]
        known = [{str(pid).casefold(), str((who or {}).get("display_name") or "").casefold()} for pid, who in book.items()]
    except Exception:  # noqa: BLE001 — none, or not readable: the daemon looks again (domain/principals.py)
        return False
    return any(want in names and owner.casefold() not in names for names in known)


def call_them(m: ModuleType, raw: Any) -> str:
    name = " ".join(str(raw or "").split())
    if not CALLED.fullmatch(name) or not re.search(r"[^\W\d_]", name):
        raise HTTPException(status_code=400, detail="A name of up to 40 letters, please. Spaces, dots, hyphens and apostrophes are fine.")
    path, doc = _personae(m)
    if doc is None:
        raise HTTPException(status_code=409, detail="Alice's own file about who you are (personae.yml) can't be changed from here.")
    user, known = doc["user"], str(doc["user"]["name"]).strip()
    if _somebody_else(m, name, known):
        raise HTTPException(status_code=409, detail=f"Alice knows somebody else as {name}. She would mix you up; please choose another name.")
    if name == known:
        user.pop("called", None)
    elif "called" in user:
        user["called"] = name
    else:
        user.insert(list(user).index("name") + 1, "called", name)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            m._ruamel().dump(doc, fh)
        tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        log.error("personae.yml can't be written (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="It couldn't be saved. Nothing was changed.") from None
    # The status site sees only its own folder of the mind, and reads this on every use (status_site/owner.py).
    line = Path(m.ALICE_MIND) / "inner" / "status-server" / "called"
    try:
        if line.parent.is_dir():
            line.write_text(name + "\n", encoding="utf-8")
    except OSError as e:
        log.warning("status-server/called can't be written (%s): the chat goes on with the old name", type(e).__name__)
    return name


# ─── routes ──────────────────────────────────────────────────────────


def register(app: FastAPI, m: ModuleType) -> None:
    def primary(s: dict[str, Any]) -> Any:
        p = m._session_principal(s)
        if not p.primary:
            raise HTTPException(status_code=403, detail="Only the owner's name can be changed here.")
        return p

    async def asked(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="bad request")
        return body

    @app.on_event("startup")
    async def _settle() -> None:
        if m.AUTH_FILE.exists():
            settle(m)

    @app.get("/api/account/name")
    async def names(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        """``called`` is ``null`` where she has no single person to call something."""
        primary(s)
        return {"sign_in": s["u"], "called": called(m), "passkey_only": m.passkey_only()}

    @app.post("/api/account/sign-in-name")
    async def change_sign_in_name(request: Request, s: dict[str, Any] = Depends(m.require_session)) -> Response:
        """``{"name", "current"}`` or ``{"name", "passkey"}``."""
        p = primary(s)
        body = await asked(request)
        name = str(body.get("name") or "").strip().lower()
        if not pr.ID_RE.match(name):
            raise HTTPException(status_code=400, detail=SHAPE)
        if name == s["u"]:
            raise HTTPException(status_code=400, detail="That is your sign-in name already.")
        if why := taken(m, name):
            raise HTTPException(status_code=409, detail=why)
        await app.state.prove(request, p, body)
        settle(m)
        auth = m._load_auth_for(p)               # from here on nothing waits: no other change gets in between
        auth = {**auth, "id": p.id, "username": name, **earlier(auth, name)}
        m._security.write_private_json(m._auth_file_for(p), auth)
        pr.REGISTRY.clear()
        log.warning("the owner's sign-in name was changed")
        resp = JSONResponse({"ok": True, "sign_in": name})
        m._issue_session(request, resp, auth, m._principals_map()[p.id], auth_at=s.get("at"))
        return resp

    @app.post("/api/account/called")
    async def change_called(request: Request, s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        primary(s)
        return {"ok": True, "called": call_them(m, (await asked(request)).get("name"))}
