"""Web Push: notify Jason's devices when Alice replies in the console chat.

Standard Web Push (RFC 8030 + VAPID RFC 8292 + aes128gcm RFC 8291), which
iOS 16.4+ supports for home-screen apps. Pieces:

* **VAPID key** — one P-256 key per host, generated on first use and kept
  next to the auth file (``<auth dir>/vapid.json``, mode 600, never in git).
  aimax1 ``~/.config/alice-console/``, Bazzite
  ``~/.config/alice-console-experimental/``. Same layout as passkeys/avatars,
  so each host is its own push origin; nothing is shared or committed.
* **Subscriptions** — ``<auth dir>/push-subscriptions.json`` (mode 600):
  ``{id, user, endpoint, keys{p256dh,auth}, label, created, last_ok}`` per
  device. A user only sees / deletes their own. 404/410 from the push
  service prunes the entry.
* **Presence** — every open console page posts ``visible`` on
  ``visibilitychange`` and a heartbeat while visible. A user is *watching*
  while any of their pages reported visible in the last ``PRESENCE_TTL_S``;
  no push then (he's looking at it).
* **Coalescing** — at most one push per device per ``COALESCE_S``; replies
  inside the window replace the pending one (newest wins) and go out when
  the window ends, if he still isn't watching.
* **Watcher** — polls the newest chat rows (status-site ``/api/chat`` or the
  podman-exec log) every ``POLL_S`` while any subscription exists; new Alice
  rows feed the notifier. Runs in the console process, so it works with no
  tab open.

* **Pages** — Alice's answer to a comment (:class:`backend.pages.Answers`) goes the same way, to the
  same person. It is held back only while that very page is in view. It waits ``COALESCE_S``, and
  what comes to the same thread meanwhile makes one notification with it; each thread has its own.

``pywebpush`` is imported lazily (like py_webauthn): the module and its
tests load without it; only real delivery needs it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

from . import parts as _parts
from .calls.private import SAID

log = logging.getLogger("alice-console.push")

PRESENCE_TTL_S = 40.0  # page heartbeat is 15 s; two missed beats = gone
COALESCE_S = 30.0
POLL_S = 4.0
WATCH_ROWS = 30
PREVIEW_CHARS = 140
MAX_SUBS_PER_USER = 20
MAX_PRESENCE_CLIENTS = 64
PUSH_TTL_S = 6 * 3600  # push service may hold an undelivered message this long
# VAPID "sub" claim: a contact URL for the push service operator. Apple
# rejects tokens without a valid mailto:/https: subject.
VAPID_SUBJECT = _parts.address() or "https://console.jcronq.com"
TAG = "alice-chat"
PAGE_TAG = "alice-page:"  # + page and thread: a newer one of a thread replaces the older

# Push services a subscription may point at. The server POSTs to the
# endpoint, so an arbitrary URL would be an SSRF primitive for anyone with
# a session; real browsers only ever hand out these.
_PUSH_HOST_SUFFIXES = (
    ".push.apple.com",  # Safari / iOS home-screen apps
    "fcm.googleapis.com",  # Chrome, Edge (FCM)
    ".push.services.mozilla.com",  # Firefox
    ".notify.windows.com",  # legacy Edge / WNS
)


def endpoint_allowed(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password:
        return False
    return any(host == s.lstrip(".") or host.endswith(s if s.startswith(".") else "." + s)
               for s in _PUSH_HOST_SUFFIXES)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _write_private_json(path: Path, doc: dict[str, Any]) -> None:
    from .security import write_private_json  # noqa: PLC0415

    write_private_json(path, doc)


# ─── VAPID key ───────────────────────────────────────────────────────

_VAPID_LOCK = threading.Lock()


def load_or_create_vapid(path: Path) -> dict[str, str]:
    """``{"private_pem", "public_key"}`` — created once (mode 600).
    ``public_key`` is the uncompressed P-256 point, base64url: what the
    browser's ``applicationServerKey`` wants."""
    with _VAPID_LOCK:
        if path.exists():
            doc = json.loads(path.read_text())
            if doc.get("private_pem") and doc.get("public_key"):
                return doc
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        pub = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        doc = {"private_pem": pem, "public_key": _b64u(pub), "created": _now_iso()}
        _write_private_json(path, doc)
        log.info("push: generated VAPID key at %s", path)
        return doc


# ─── subscription store ──────────────────────────────────────────────

_KEY_RE = re.compile(r"^[A-Za-z0-9_\-=]{8,200}$")


class SubscriptionStore:
    """JSON file of push subscriptions, owner-scoped. ``path_fn`` is called
    on every access so tests (and a moved auth file) follow ``AUTH_FILE``."""

    def __init__(self, path_fn: Callable[[], Path]) -> None:
        self._path_fn = path_fn
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        p = self._path_fn()
        if not p.exists():
            return {"subscriptions": []}
        try:
            doc = json.loads(p.read_text())
        except ValueError:
            log.warning("push: unreadable %s, starting empty", p)
            return {"subscriptions": []}
        doc.setdefault("subscriptions", [])
        return doc

    def _save(self, doc: dict[str, Any]) -> None:
        _write_private_json(self._path_fn(), doc)

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._load()["subscriptions"])

    def any(self) -> bool:
        p = self._path_fn()
        return p.exists() and bool(self.all())

    def for_user(self, user: str) -> list[dict[str, Any]]:
        return [s for s in self.all() if s.get("user") == user]

    def upsert(self, user: str, sub: Any, label: str) -> dict[str, Any]:
        """Add or refresh this device's subscription. The endpoint is the
        device identity: re-subscribing (or another user on the same
        browser) replaces the old entry."""
        if not isinstance(sub, dict):
            raise ValueError("subscription required")
        endpoint = str(sub.get("endpoint") or "")
        keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
        p256dh, auth = str(keys.get("p256dh") or ""), str(keys.get("auth") or "")
        if len(endpoint) > 2048 or not endpoint_allowed(endpoint):
            raise ValueError("not a push service endpoint")
        if not (_KEY_RE.match(p256dh) and _KEY_RE.match(auth)):
            raise ValueError("subscription keys missing or malformed")
        label = re.sub(r"\s+", " ", str(label or "")).strip()[:60] or "This device"
        with self._lock:
            doc = self._load()
            subs = [s for s in doc["subscriptions"] if s.get("endpoint") != endpoint]
            old = next((s for s in doc["subscriptions"] if s.get("endpoint") == endpoint), None)
            if sum(1 for s in subs if s.get("user") == user) >= MAX_SUBS_PER_USER:
                raise ValueError(f"too many devices (max {MAX_SUBS_PER_USER}) — remove one first")
            rec = {
                "id": old["id"] if old and old.get("user") == user else secrets.token_urlsafe(9),
                "user": user,
                "endpoint": endpoint,
                "keys": {"p256dh": p256dh, "auth": auth},
                "label": label,
                "created": old["created"] if old and old.get("user") == user else _now_iso(),
                "last_ok": old.get("last_ok") if old and old.get("user") == user else None,
            }
            subs.append(rec)
            doc["subscriptions"] = subs
            self._save(doc)
            return rec

    def delete(self, user: str, sub_id: str) -> bool:
        """Owner-only. False if there's no such subscription *of this user*."""
        with self._lock:
            doc = self._load()
            keep = [s for s in doc["subscriptions"]
                    if not (s.get("id") == sub_id and s.get("user") == user)]
            if len(keep) == len(doc["subscriptions"]):
                return False
            doc["subscriptions"] = keep
            self._save(doc)
            return True

    def delete_endpoint(self, user: str, endpoint: str) -> bool:
        with self._lock:
            doc = self._load()
            keep = [s for s in doc["subscriptions"]
                    if not (s.get("endpoint") == endpoint and s.get("user") == user)]
            if len(keep) == len(doc["subscriptions"]):
                return False
            doc["subscriptions"] = keep
            self._save(doc)
            return True

    def keep_only(self, user: str, endpoint: str) -> None:
        """Every other device of this user is signed out."""
        with self._lock:
            doc = self._load()
            keep = [s for s in doc["subscriptions"] if s.get("user") != user or s.get("endpoint") == endpoint]
            if len(keep) != len(doc["subscriptions"]):
                doc["subscriptions"] = keep
                self._save(doc)

    def prune(self, endpoint: str) -> None:
        """Push service said the subscription is gone (404/410)."""
        with self._lock:
            doc = self._load()
            keep = [s for s in doc["subscriptions"] if s.get("endpoint") != endpoint]
            if len(keep) != len(doc["subscriptions"]):
                doc["subscriptions"] = keep
                self._save(doc)
                log.info("push: pruned dead subscription (%s)", urlsplit(endpoint).hostname)

    def mark_ok(self, endpoint: str) -> None:
        with self._lock:
            doc = self._load()
            for s in doc["subscriptions"]:
                if s.get("endpoint") == endpoint:
                    s["last_ok"] = _now_iso()
            self._save(doc)


def public_view(sub: dict[str, Any]) -> dict[str, Any]:
    """What the browser gets: no keys, endpoint only as a host + its own
    match key (the page compares it to its live subscription)."""
    return {
        "id": sub.get("id"),
        "label": sub.get("label"),
        "created": sub.get("created"),
        "last_ok": sub.get("last_ok"),
        "service": urlsplit(str(sub.get("endpoint") or "")).hostname,
        "endpoint": sub.get("endpoint"),
    }


# ─── presence (visibility gate) ──────────────────────────────────────


class Presence:
    """Per-user set of page clients and when each last said "visible"."""

    def __init__(self, ttl: float = PRESENCE_TTL_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._seen: dict[str, dict[str, tuple[float, str]]] = {}     # when, and which document is open there

    def report(self, user: str, client_id: str, visible: bool, page: str = "") -> None:
        clients = self._seen.setdefault(user, {})
        if visible:
            clients[client_id] = (self.clock(), page)
            if len(clients) > MAX_PRESENCE_CLIENTS:
                oldest = min(clients, key=clients.__getitem__)
                clients.pop(oldest, None)
        else:
            clients.pop(client_id, None)

    def watching(self, user: str, page: str = "") -> bool:
        """Any page of the console; with ``page``: this document of the two."""
        now = self.clock()
        clients = self._seen.get(user) or {}
        for cid, (at, _page) in list(clients.items()):
            if now - at > self.ttl:
                clients.pop(cid, None)
        return any(not page or page == there for _at, there in clients.values())


# ─── payload ─────────────────────────────────────────────────────────

_MD_SUBS = [
    (re.compile(r"```.*?```", re.S), " [code] "),
    (re.compile(r"`([^`]*)`"), r"\1"),
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"<[^>]+>"), ""),
    (re.compile(r"^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+", re.M), ""),
    (re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1"), r"\2"),
]


def preview(row: dict[str, Any], limit: int = PREVIEW_CHARS) -> str:
    """Plain-text, single-line, truncated reply preview."""
    text = str(row.get("text") or "")
    if text.strip() == SAID:                   # a lock screen needn't know that there was a private call
        return "New message"
    for rx, rep in _MD_SUBS:
        text = rx.sub(rep, text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        atts = row.get("attachments") or row.get("files") or []
        n = len(atts) if isinstance(atts, list) else 0
        return "Sent an attachment" if n == 1 else (f"Sent {n} attachments" if n else "New message")
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


# A review page, on the console or on the status site.
_REVIEW_LINK_RE = re.compile(r"https?://[^\s/]+/(?:review/|\?p=review-)([a-z0-9][a-z0-9-]*)", re.I)


def target_for(row: dict[str, Any], msg_id: str) -> str:
    """Where a tap goes: the review page the message is about, when it links to
    exactly one, else the message in the chat."""
    slugs = {s.lower() for s in _REVIEW_LINK_RE.findall(str(row.get("text") or ""))}
    if len(slugs) == 1:
        return f"/review/{slugs.pop()}"
    return f"/?m={msg_id}#chat" if msg_id else "/#chat"


def payload_for(row: dict[str, Any]) -> dict[str, Any]:
    msg_id = str(row.get("id") or "")
    return {
        "title": "Alice",
        "body": preview(row),
        "tag": TAG,
        "msg_id": msg_id,
        "url": target_for(row, msg_id),
    }


def payload_for_answer(a: dict[str, Any]) -> dict[str, Any]:
    """``a``: an answer to a comment (:meth:`core.pages.Pages.answers`). A suggestion stands beside the text, so its
    notification leads to the comment it is for."""
    said = preview({"text": a["text"]}) if a["text"].strip() else "a part could go"
    return {
        "title": a["title"],
        "body": f"Suggestion: {said}" if a["suggestion"] else said,
        "tag": f"{PAGE_TAG}{a['page']}/{a['thread']}",
        "msg_id": "",
        "url": f"/#page/{a['page']}/{a['thread'] if a['suggestion'] else a['id']}",
    }


def is_alice_reply(row: Any) -> bool:
    """A finished Alice message (reply or status post) — not a live trace
    card, draft or deleted row."""
    if not isinstance(row, dict) or row.get("from") != "alice":
        return False
    if row.get("variant") or row.get("draft") or row.get("partial") or row.get("deleted"):
        return False
    if "active" in row or "steps" in row:
        return False
    return bool(str(row.get("text") or "").strip() or row.get("attachments") or row.get("files"))


def row_key(row: dict[str, Any]) -> str:
    rid = row.get("id")
    if rid:
        return str(rid)
    return f"{row.get('at')}|{hash(str(row.get('text') or ''))}"


# ─── sender ──────────────────────────────────────────────────────────

# (subscription, payload json, vapid doc) -> HTTP status from the push service
Sender = Callable[[dict[str, Any], str, dict[str, str]], Awaitable[int]]


def topic(tag: str) -> str:
    """What the push service still holds is replaced by a newer message of the same topic: one for the chat, one for
    each thread of a page. At most 32 characters of the base64url alphabet (RFC 8030)."""
    return _b64u(hashlib.sha256(tag.encode()).digest())[:32] if tag.startswith(PAGE_TAG) else TAG


async def webpush_sender(sub: dict[str, Any], data: str, vapid: dict[str, str]) -> int:
    def _send() -> int:
        from py_vapid import Vapid  # noqa: PLC0415
        from pywebpush import WebPushException, webpush  # noqa: PLC0415

        v = Vapid.from_pem(vapid["private_pem"].encode())
        try:
            r = webpush(
                subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
                data=data,
                vapid_private_key=v,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=PUSH_TTL_S,
                headers={"Urgency": "high", "Topic": topic(str(json.loads(data).get("tag") or ""))},
                timeout=15,
            )
            return int(getattr(r, "status_code", 201) or 201)
        except WebPushException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status is None:
                raise
            return int(status)

    return await asyncio.to_thread(_send)


# ─── notifier (gate + coalescing) ────────────────────────────────────


@dataclass
class _Device:
    last_sent: float = float("-inf")
    pending: dict[str, Any] | None = None
    due: float = 0.0
    user: str = ""
    page: str = ""       # an answer on this page waits; "": the chat
    words: bool = False  # …and it is a reply, not only a suggestion


@dataclass
class Notifier:
    store: SubscriptionStore
    presence: Presence
    sender: Sender
    vapid: Callable[[], dict[str, str]]
    window: float = COALESCE_S
    clock: Callable[[], float] = time.monotonic
    #: Rows he has heard already, on the phone (backend/calls).
    heard: Callable[[dict[str, Any]], bool] = lambda _row: False
    #: Whose chat the rows are from. Asked each time: somebody who has been removed, or isn't the
    #: owner any more, still has a subscription in the file.
    theirs: Callable[[str], bool] = lambda _user: True
    #: By device, and for an answer on a page also by its thread.
    _dev: dict[tuple[str, str], _Device] = field(default_factory=dict)

    def _may(self, user: str, page: str = "") -> bool:
        return self.theirs(user) and not self.presence.watching(user, page)

    async def on_alice_row(self, row: dict[str, Any]) -> None:
        if self.heard(row):
            return
        payload = payload_for(row)
        now = self.clock()
        for sub in self.store.all():
            user = str(sub.get("user") or "")
            if not self._may(user):
                continue
            d = self._dev.setdefault((sub["endpoint"], TAG), _Device(user=user))
            if d.pending is None and now - d.last_sent >= self.window:
                await self._deliver(sub, payload)
                d.last_sent = now
            else:
                # Inside the window: newest wins, sent when it closes.
                d.pending = payload
                d.due = d.last_sent + self.window

    def on_answer(self, a: dict[str, Any]) -> None:
        """Nothing goes out at once: a suggestion and the words to it, or two replies, come one after the other."""
        payload, page = payload_for_answer(a), a["page"]
        for sub in self.store.all():
            user, key = str(sub.get("user") or ""), (sub["endpoint"], payload["tag"])
            if not self._may(user, page):
                self._dev.pop(key, None)       # with this one he has the earlier ones in front of him, too
                continue
            d = self._dev.setdefault(key, _Device(user=user, page=page, due=self.clock() + self.window))
            # Newest wins, but her words say more than that there is a suggestion.
            if not (a["suggestion"] and d.words):
                d.pending, d.words = payload, not a["suggestion"]

    async def tick(self) -> None:
        """Send pendings whose window closed — unless he's looking now."""
        now = self.clock()
        due = [(key, d) for key, d in self._dev.items() if d.pending is not None and d.due <= now]
        if not due:
            return
        subs = {s["endpoint"]: s for s in self.store.all()}
        for key, d in due:
            payload, d.pending = d.pending, None
            if d.page:
                self._dev.pop(key, None)
            sub = subs.get(key[0])
            user = str((sub or {}).get("user") or "")
            if sub is None or not self._may(user, d.page):
                continue
            await self._deliver(sub, payload)
            d.last_sent = now

    async def _deliver(self, sub: dict[str, Any], payload: dict[str, Any]) -> int | None:
        ep = sub["endpoint"]
        try:
            status = await self.sender(sub, json.dumps(payload, ensure_ascii=False), self.vapid())
        except Exception as e:  # noqa: BLE001 — network / crypto; keep the sub
            log.warning("push: send to %s failed: %s", urlsplit(ep).hostname, type(e).__name__)
            return None
        if status in (404, 410):
            self.store.prune(ep)
            for key in [k for k in self._dev if k[0] == ep]:
                del self._dev[key]
        elif 200 <= status < 300:
            self.store.mark_ok(ep)
        else:
            log.warning("push: %s answered %s", urlsplit(ep).hostname, status)
        return status

    async def send_test(self, sub: dict[str, Any]) -> int | None:
        """"Send test" — bypasses the gate and the window (he asked)."""
        return await self._deliver(sub, {
            "title": "Alice",
            "body": "Test notification — replies will show up like this.",
            "tag": TAG + "-test",
            "msg_id": "",
            "url": "/#chat",
        })


# ─── watcher ─────────────────────────────────────────────────────────


class Watcher:
    """Turns "newest chat rows" snapshots into new-Alice-row events. The
    first snapshot after (re)arming only seeds what's already there."""

    def __init__(self) -> None:
        self.seen: set[str] | None = None

    def reset(self) -> None:
        self.seen = None

    def feed(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        alice = [r for r in rows if is_alice_reply(r)]
        keys = [row_key(r) for r in alice]
        if self.seen is None:
            self.seen = set(keys)
            return []
        new = [r for r, k in zip(alice, keys) if k not in self.seen]
        # Bounded: remember what's in the current window (+ what just arrived).
        self.seen = set(keys) | {row_key(r) for r in new}
        return new


async def watch_loop(
    notifier: Notifier,
    store: SubscriptionStore,
    fetch_rows: Callable[[], Awaitable[list[dict[str, Any]]]],
    interval: float = POLL_S,
    *,
    answers: Any = None,  # backend.pages.Answers
) -> None:
    w = Watcher()
    while True:
        try:  # by itself: the chat comes from the status site, which may be down
            if answers is not None:
                if store.any():
                    for a in await asyncio.to_thread(answers.new):
                        notifier.on_answer(a)
                else:
                    answers.reset()
        except Exception as e:  # noqa: BLE001
            log.warning("push: answers on pages: %s", type(e).__name__, exc_info=True)
        try:
            await notifier.tick()
            if not store.any():
                w.reset()  # nobody subscribed: don't poll, re-seed later
            else:
                rows = await fetch_rows()
                for row in w.feed(rows):
                    await notifier.on_alice_row(row)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — status-site down etc.; try again
            log.debug("push watcher: %s", e, exc_info=True)
        await asyncio.sleep(interval)


# ─── wiring ──────────────────────────────────────────────────────────


async def endpoint_in(request: Request) -> str:
    """``endpoint`` of an optional JSON body; "" without one."""
    try:
        body = await request.json()
    except ValueError:
        return ""
    return str(body.get("endpoint") or "") if isinstance(body, dict) else ""


def device_label(ua: str) -> str:
    ua = ua or ""
    if "iPhone" in ua:
        dev = "iPhone"
    elif "iPad" in ua:
        dev = "iPad"
    elif "Android" in ua:
        dev = "Android"
    elif "Macintosh" in ua:
        dev = "Mac"
    elif "Windows" in ua:
        dev = "Windows"
    elif "Linux" in ua:
        dev = "Linux"
    else:
        dev = "Browser"
    if "Edg/" in ua:
        br = "Edge"
    elif "Firefox/" in ua:
        br = "Firefox"
    elif "Chrome/" in ua or "CriOS/" in ua:
        br = "Chrome"
    elif "Safari/" in ua or dev in ("iPhone", "iPad"):
        br = "Safari"
    else:
        br = ""
    return f"{dev} · {br}" if br else dev


def register(app: FastAPI, m: ModuleType, frontend_dir: Path, sender: Sender | None = None, answers: Any = None) -> Notifier:
    """Routes + startup watcher. ``m`` is ``backend.main``; ``answers``: what Alice answers on pages."""
    require_session = m.require_session

    def vapid() -> dict[str, str]:
        return load_or_create_vapid(m.AUTH_FILE.with_name("vapid.json"))

    store = SubscriptionStore(lambda: m.AUTH_FILE.with_name("push-subscriptions.json"))
    presence = Presence()

    def primary(user: str) -> bool:
        """``push_recent_rows`` reads the primary owner's chat, and the pages are the owner's: nobody else gets alerts from them."""
        p = m._principal_for_username(user)
        return p is not None and p.primary

    notifier = Notifier(store=store, presence=presence, sender=sender or webpush_sender, vapid=vapid, theirs=primary)
    app.state.push = notifier

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> Response:
        # Root scope (Service-Worker-Allowed) and always revalidated, so a
        # deploy's new worker is picked up on the next launch.
        return FileResponse(
            frontend_dir / "sw.js",
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache, max-age=0"},
        )

    @app.get("/push.js", include_in_schema=False)
    async def push_js() -> Response:
        return FileResponse(frontend_dir / "push.js", media_type="application/javascript")

    @app.get("/api/push/vapid-public-key")
    async def vapid_public_key() -> dict[str, Any]:
        # Public by nature (every push service gets it); see PUBLIC_PATHS.
        return {"public_key": vapid()["public_key"]}

    def _user(s: dict[str, Any]) -> str:
        return str(s.get("u") or "")

    @app.get("/api/push/subscriptions")
    async def subs_list(s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        return {"subscriptions": [public_view(x) for x in store.for_user(_user(s))]}

    @app.post("/api/push/subscribe")
    async def subscribe(request: Request, s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="bad request")
        label = str(body.get("label") or "") or device_label(request.headers.get("user-agent") or "")
        try:
            rec = store.upsert(_user(s), body.get("subscription"), label)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "subscription": public_view(rec)}

    @app.post("/api/push/unsubscribe")
    async def unsubscribe(request: Request, s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        body = await request.json()
        endpoint = str((body or {}).get("endpoint") or "")
        return {"ok": True, "removed": store.delete_endpoint(_user(s), endpoint)}

    @app.post("/api/push/subscriptions/{sub_id}/delete")
    async def sub_delete(sub_id: str, s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        if not store.delete(_user(s), sub_id):
            raise HTTPException(status_code=404, detail="no such device")
        return {"ok": True}

    @app.post("/api/push/test")
    async def push_test(request: Request, s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        body = await request.json()
        endpoint = str((body or {}).get("endpoint") or "")
        sub = next((x for x in store.for_user(_user(s)) if x["endpoint"] == endpoint), None)
        if sub is None:
            raise HTTPException(status_code=404, detail="this device isn't subscribed — turn notifications on first")
        status = await notifier.send_test(sub)
        if status in (404, 410):
            raise HTTPException(status_code=410, detail="the push service dropped this device — turn notifications on again")
        if status is None or not 200 <= status < 300:
            raise HTTPException(status_code=502, detail=f"push service answered {status or 'nothing'}")
        return {"ok": True}

    @app.post("/api/push/presence")
    async def push_presence(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        body = await request.json()
        cid = str((body or {}).get("client_id") or "")[:64]
        if not cid:
            raise HTTPException(status_code=400, detail="client_id required")
        presence.report(_user(s), cid, bool(body.get("visible")), str(body.get("page") or "")[:80])
        return Response(status_code=204)

    async def _start() -> None:
        if getattr(app.state, "push_task", None) is None or app.state.push_task.done():
            app.state.push_task = asyncio.create_task(watch_loop(notifier, store, m.push_recent_rows, answers=answers))

    async def _stop() -> None:
        t = getattr(app.state, "push_task", None)
        if t is not None:
            t.cancel()

    app.on_event("startup")(_start)
    app.on_event("shutdown")(_stop)
    return notifier
