"""Console principals: who can sign in, their role, where their credentials
live, and what a non-owner may reach.

One file, ``principals.yaml`` next to ``auth.json`` (override with
``ALICE_CONSOLE_PRINCIPALS``). It holds no secrets, but it does hold
household emails, so it lives on the host and never in the repo
(template: ``config/principals.yaml.example``)::

    principals:
      jason:
        role: owner
        primary: true          # credentials = the original auth.json + passkeys.json
        display_name: Jason
      katie:
        role: household
        display_name: Katie
        email: katie@example.com   # her Cloudflare Access identity (away-from-home setup)

* **primary** (exactly one, must be ``owner``): its credentials are the
  pre-multi-user files ``auth.json`` / ``passkeys.json``, untouched. Its
  chat is the default thread. Its existing session cookies (no ``p``
  claim) keep verifying against ``auth.json``'s ``session_key``.
* Everyone else: ``users/<id>/auth.json`` + ``users/<id>/passkeys.json``
  (mode 600, created by ``scripts/add_principal.py``), login username =
  the id, chat thread = the id.
* No file: a single user, the owner. Their id is ``id`` in ``auth.json``, written with the first
  sign-in and never changed again; before there was one it was the sign-in name, and still is where
  nobody has changed that (:func:`primary_id`).
* What is kept for a person is kept under their id, never under the name they sign in with
  (``username`` in ``auth.json``), which the primary can change (own_name.py).
  A broken file **fails safe**: logged, and only the primary can sign in.

Roles: ``owner`` reaches everything. ``household`` is deny-by-default:
only ``HOUSEHOLD_ROUTES`` (chat, their own account, their own to-dos,
push-to-talk).
``email`` (optional) is the person's Cloudflare Access identity: an
away-from-home passkey setup link only works when Access says it's them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("alice-console.principals")

ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ROLES = ("owner", "household")
#: A person's id names their chat. These name something else there: the owner's own chat and who
#: wrote a message (status_site.server.chat_thread), and the files beside it (``.chat-trace.jsonl``).
NOT_A_THREAD = frozenset({"jason", "user", "alice", "trace", "status", "reactions"})


@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    display_name: str
    primary: bool
    email: str = ""

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    @property
    def chat_thread(self) -> str:
        """status-site chat thread: "" = the default (primary's) thread."""
        return "" if self.primary else self.id


class PrincipalsError(ValueError):
    pass


def principals_file(auth_file: Path) -> Path:
    env = os.environ.get("ALICE_CONSOLE_PRINCIPALS")
    return Path(env) if env else auth_file.with_name("principals.yaml")


def auth_path(auth_file: Path, p: Principal) -> Path:
    return auth_file if p.primary else auth_file.parent / "users" / p.id / "auth.json"


def passkeys_path(auth_file: Path, p: Principal) -> Path:
    if p.primary:
        return auth_file.with_name("passkeys.json")
    return auth_file.parent / "users" / p.id / "passkeys.json"


def primary_auth(auth_file: Path) -> dict[str, Any]:
    try:
        doc = json.loads(auth_file.read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _primary_username(auth_file: Path) -> str:
    u = primary_auth(auth_file).get("username")
    return u if isinstance(u, str) and u else "owner"


def primary_id(auth_file: Path) -> str:
    """The owner's id where no principals.yaml says it."""
    pid = primary_auth(auth_file).get("id")
    if isinstance(pid, str) and ID_RE.match(pid):
        return pid
    u = _primary_username(auth_file)
    return u if ID_RE.match(u) else "owner"


def names_of(auth: dict[str, Any]) -> list[str]:
    """Every name somebody has signed in with, the first one first, today's last."""
    earlier = auth.get("earlier_names")
    return [*(n for n in (earlier if isinstance(earlier, list) else ()) if isinstance(n, str) and n), str(auth.get("username") or "")]


def _legacy(auth_file: Path) -> dict[str, Principal]:
    pid = primary_id(auth_file)
    return {pid: Principal(pid, "owner", _primary_username(auth_file).capitalize(), True)}


def parse(text: str, primary_username: str) -> dict[str, Principal]:
    """Validate a principals.yaml body. Raises PrincipalsError."""
    import yaml  # noqa: PLC0415

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise PrincipalsError(f"not YAML: {e}") from None
    raw = doc.get("principals") if isinstance(doc, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise PrincipalsError("expected a non-empty 'principals' mapping")
    out: dict[str, Principal] = {}
    for pid, spec in raw.items():
        if not isinstance(pid, str) or not ID_RE.match(pid):
            raise PrincipalsError(f"bad principal id {pid!r}")
        if not isinstance(spec, dict):
            raise PrincipalsError(f"{pid}: expected a mapping")
        role = spec.get("role")
        if role not in ROLES:
            raise PrincipalsError(f"{pid}: role must be one of {ROLES}")
        primary = spec.get("primary", False)
        if not isinstance(primary, bool):
            raise PrincipalsError(f"{pid}: primary must be true/false")
        name = spec.get("display_name") or pid.capitalize()
        if not isinstance(name, str):
            raise PrincipalsError(f"{pid}: display_name must be a string")
        email = spec.get("email") or ""
        if not isinstance(email, str) or (email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
            raise PrincipalsError(f"{pid}: bad email")
        out[pid] = Principal(pid, role, name[:40], primary, email.strip().lower())
    primaries = [p for p in out.values() if p.primary]
    if len(primaries) != 1:
        raise PrincipalsError("exactly one principal must be primary: true")
    if not primaries[0].is_owner:
        raise PrincipalsError("the primary principal must be an owner")
    # Login usernames must be unambiguous: a non-primary's username is its
    # id, the primary's is auth.json's. Never let one shadow the other, also
    # where only the lower-case form is used (the picture's file name).
    for p in out.values():
        if not p.primary and p.id == re.sub(r"[^a-z0-9_-]", "_", primary_username.lower()):
            raise PrincipalsError(f"{p.id}: collides with the primary's login username")
        if not p.primary and p.id in NOT_A_THREAD:
            raise PrincipalsError(f"{p.id}: this name has a meaning in the chat, choose another id")
    return out


class Registry:
    """principals.yaml, re-read when its mtime changes (a demotion or a
    removal takes effect on the next request, no restart)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._cache: dict[str, Principal] = {}

    def load(self, auth_file: Path) -> dict[str, Principal]:
        path = principals_file(auth_file)
        try:
            st = path.stat()
            key: tuple = (str(path), st.st_mtime_ns, st.st_size, str(auth_file))
        except FileNotFoundError:
            key = (str(path), None, None, str(auth_file))
        with self._lock:
            if key == self._key:
                return self._cache
            if key[1] is None:
                result = _legacy(auth_file)
            else:
                try:
                    result = parse(path.read_text(), _primary_username(auth_file))
                except (OSError, PrincipalsError) as e:
                    log.error("principals.yaml rejected (%s): only the primary can sign in", e)
                    result = _legacy(auth_file)
            self._key, self._cache = key, result
            return result

    def clear(self) -> None:
        with self._lock:
            self._key, self._cache = None, {}


REGISTRY = Registry()


def primary(ps: dict[str, Principal]) -> Principal:
    return next(p for p in ps.values() if p.primary)


# ─── route access by role ────────────────────────────────────────────

_R = re.compile

# Non-owner (household) principals: everything not listed is 403,
# server-side, whatever the UI shows. Adding a route here is a security
# decision: it must only expose the caller's own data.
HOUSEHOLD_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
    (frozenset({"GET"}), _R(r"/api/me")),
    # Chat: the caller's own thread (backend/main.py scopes every proxy).
    (frozenset({"GET", "POST"}), _R(r"/api/chat")),
    (frozenset({"GET"}), _R(r"/api/chat/stream")),
    (frozenset({"GET"}), _R(r"/api/chat/attachments/.+")),
    # Their own account: password, passkeys, sessions, profile picture.
    (frozenset({"POST"}), _R(r"/api/account/password")),
    (frozenset({"POST"}), _R(r"/api/account/sessions/revoke")),
    (frozenset({"GET"}), _R(r"/api/account/passkeys")),
    (frozenset({"POST"}), _R(r"/api/account/passkeys/register/(?:options|verify)")),
    (frozenset({"POST"}), _R(r"/api/account/passkeys/[A-Za-z0-9_-]+/delete")),
    (frozenset({"POST"}), _R(r"/api/account/setup-link/remote")),
    (frozenset({"GET"}), _R(r"/api/account/avatar")),
    (frozenset({"POST"}), _R(r"/api/account/avatar(?:/preview|/save|/delete)?")),
    (frozenset({"GET"}), _R(r"/api/account/avatar/preview/[A-Za-z0-9_-]+")),
    # Their own to-dos (items marked ``for: <id>``; backend/nav.py scopes
    # both the list and Done / Snooze to the caller's own items).
    (frozenset({"GET"}), _R(r"/api/nav/tasks")),
    # The iPhone app's menu: only the views named above.
    (frozenset({"GET"}), _R(r"/api/nav/app")),
    (frozenset({"POST"}), _R(r"/api/nav/task-action")),
    # The words of their own private calls: what there is, and deleting it.
    (frozenset({"GET"}), _R(r"/api/calls/private")),
    (frozenset({"POST"}), _R(r"/api/calls/private/delete")),
    # Push-to-talk in chat: speech → text, replies read aloud.
    (frozenset({"GET"}), _R(r"/api/voice/status")),
    (frozenset({"POST"}), _R(r"/api/voice/(?:transcribe|speakable|speak)")),
    # Their own recordings from it (backend/clips.py: a folder per person).
    (frozenset({"GET", "DELETE"}), _R(r"/api/voice/clips")),
    (frozenset({"GET"}), _R(r"/api/voice/clips/(?:list|[0-9A-Za-z-]+/audio)")),
    (frozenset({"DELETE"}), _R(r"/api/voice/clips/[0-9A-Za-z-]+")),
    (frozenset({"POST"}), _R(r"/api/voice/clips/[0-9A-Za-z-]+/outcome")),
)

def _match(rules: tuple, method: str, path: str) -> bool:
    m = "GET" if method == "HEAD" else method
    return any(m in methods and rx.fullmatch(path) for methods, rx in rules)


def route_allowed(payload: dict[str, Any] | None, method: str, path: str) -> bool:
    """Whether a verified session ``payload`` (see main._session_payload:
    carries ``role``) may reach ``method path``."""
    if not payload:
        return False
    if payload.get("role") == "owner":
        return True
    return _match(HOUSEHOLD_ROUTES, method, path)
