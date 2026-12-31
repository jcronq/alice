"""Alice status site: Jason's status/todo page with per-item threads.

Stdlib-only (runs on a bare ``python:3.12-alpine`` image). Routes:

  Every GET but the first two lines wants the shared key, as ``?k=`` or in an
  ``X-Status-Key`` header, and so does every POST (``open_to_all``).

    GET  /, /index.html, /marked.min.js, /chat-ux.js, /history/<item>, /shared/alice-chat/*
                                          packaged frontend (status_site/static/); no key
    GET  /api/health                      {"ok": true}: the server answers (container health check; no key)
    GET  /<page>.md, /pages.json, images  content, read from STATUS_DIR (top level only)
    GET  /api/threads                     {thread_id: [message, ...]} for every thread
    GET  /api/pages                       slugs of all markdown pages (for item detail links)
    GET  /api/note?slug=<s>               leaf-item write-up from STATUS_DIR/notes/<s>.md (item modal)
    GET  /api/history?slug=<s>            {events, thread, extra} for one item (item modal timeline):
                                          events from item-history/<s>.jsonl (written by the
                                          tracker thread, see history.py), thread from
                                          threads/<s>.jsonl, extra from item-extra/<s>.jsonl
    GET  /api/item-state                  {slug: {checked, depends_on}} for every tracked item
                                          (frontend uses it to resolve ``depends_on`` across pages)
    GET  /api/chat                        {messages: [...]} — general chat log, no item context
                                          (shared-key auth: ``?k=`` or an ``X-Status-Key`` header,
                                          which stays out of a client's log of addresses)
                                          ``?thread=<principal>`` (e.g. ``katie``): that console
                                          principal's own log ``.chat-<principal>.jsonl``;
                                          absent / ``jason`` = the default log. Bad name → 400.
    GET  /api/waiting-order               {order: [slug, ...]} saved drag order of "Waiting on you"
    POST /api/page-visibility             dismiss/restore/open a nav tab (shared-key auth)
    POST /api/waiting-order               save the "Waiting on you" drag order (shared-key auth)
    POST /api/reply                       Jason's reply to an item (shared-key auth):
                                          appends to the item's thread, stores attachments
                                          privately under UPLOAD_DIR, and drops a
                                          ``type: status-reply`` surface into SURFACE_DIR
                                          so Speaking gets a turn.
    GET  /api/reviews                     slugs of review-shaped notes (``kind: decide`` or
                                          ``needs: review`` frontmatter) — drives the "Review
                                          plan →" button on *Waiting on you* items
    GET  /api/review?slug=<s>             one review page: a review item (review_items.py), a
                                          bug fix (``bug-<n>``), a review-todo or a plan note
                                          (body only; the page renders at ``?p=review-<s>``)
    GET  /api/review-items?k=             {items: [{slug, title, state, at}]}: every review item,
                                          answered ones too, newest first (shared-key auth)
    GET  /review-file/<slug>/<id>?k=      a file attached to a review item (shared-key auth);
                                          nothing the item doesn't list is served
    POST /api/review-action               Approve / Modify / Reject a review item (shared-key
                                          auth): drops a ``type: status-review-<action>``
                                          surface into SURFACE_DIR. The server never calls
                                          ``gh``; Speaking executes the GitHub side.
    POST /api/bug-action                  Approve / Deny a ``waiting-on-review`` bug tile
                                          (shared-key auth, body ``{report_id, action, notes}``):
                                          drops a ``type: status-bug-<action>`` surface into
                                          SURFACE_DIR so Speaking merges or bounces the PR.
                                          ``action`` is ``approve`` or ``reject`` (the "Deny"
                                          button maps to ``reject`` to match SM vocabulary).
    POST /api/chat/react                  Add / remove an emoji reaction on a chat message (shared-key
                                          auth, body ``{at, emoji, action}``): appends to the
                                          ``.chat-reactions.jsonl`` sidecar, merged into ``GET /api/chat``.
                                          👎, 🤔 and a 👍 that answers a question start a turn;
                                          Alice reads the others with his next message
    POST /api/chat                        Jason's reply on the general Chat tab (shared-key auth):
                                          appends to ``.chat.jsonl`` (attachments stored under
                                          ``UPLOAD_DIR/chat/<date>/``, same rules as /api/reply) and drops a
                                          ``type: status-chat`` surface into SURFACE_DIR
                                          (no thread/item context — just the message).
                                          Body ``thread`` (JSON or multipart field) = a console
                                          principal's own thread: her log, ``from: <principal>``,
                                          never queued, surface tagged ``chat_thread`` /
                                          ``principal``. react / history-op / cancel-queued refuse
                                          a non-default ``thread`` (400).
    POST /api/presence                    Browser presence heartbeat (shared-key auth, body
                                          ``{key, focused: bool}``). Only ``focused=true``
                                          advances ``last_presence_at``; alice-speaking reads
                                          the GET below to decide whether to suppress a Signal
                                          ping on a status-chat reply. See
                                          docs/designs/slice-presence-aware-notifs.md.
    GET  /api/activity                    what Alice is doing right now (shared-key auth; generic
                                          unless ``view=full``)
    GET  /api/presence/status             {focused, focused_within_s, last_presence_at, window_s}
                                          ``focused`` is True when the
                                          most recent heartbeat is within PRESENCE_WINDOW_S.

Anything else is a 404: dotfiles (``.replies.jsonl``, ``.item-state.json``, ``.chat.jsonl``,
``.chat-reactions.jsonl``, ``.waiting-order.json``),
``threads/``, the key and the uploads are never served. See docs/designs/status-site.md.
"""

from __future__ import annotations

from core import secret_net as _secret_net
from core.forge_repos import primary_repo as _primary_repo, unless_unset as _unless_unset
import base64
import binascii
import contextlib
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from status_site._sse import (
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_TICK_SECONDS,
    SectionBroadcaster,
    check_key as _sse_check_key,
    stream_events as _sse_stream_events,
)
from status_site.history import (
    HISTORY_DIR,
    STATE_FILE,
    Tracker,
    _BOLD_RE,
    _FENCE_RE,
    _LIST_RE,
    migrate_stale_slugs,
    parse_page,
    read_history,
    read_jsonl,
    safe_slug,
    title_slug as _title_slug,
)
from status_site import call_quick as _call_quick
from status_site import owner as _owner
from status_site import gh_links as _gh_links, public_links as _public_links, review_items as _review_items
from status_site.sources import (
    asked as _asked,
    bg_workers as _bg_workers,
    done_today as _done_today,
    known_issues as _known_issues,
    modern_mud_swarm as _modern_mud_swarm,
    pipeline as _pipeline,
    pipeline_liveness as _pipeline_liveness,
    review_queue as _review_queue,
    review_todos as _review_todos,
    running_now as _running_now,
    schedules as _schedules,
    tasks as _tasks,
    waiting_on_you as _waiting_on_you,
    woy_tasks as _woy_tasks,
)
from status_site.sources import (
    bugs as _bugs_page,
    chat as _chat_page,
    resources as _resources_page,
)
from status_site.sources import activity as _activity
from status_site.sources import chat_shim as _chat_shim
from status_site import multipart_stream as _multipart
from status_site import chat_status as _chat_status
from status_site import jsonl_tail as _jsonl_tail
from status_site import chat_claim as _chat_claim
from status_site.sources.bugs import (
    format_pricing_segment as _format_pricing_segment,
    format_usd_local as _format_usd_local,
    sum_pricing as _sum_pricing,
)
from status_site.sources.common import (
    asks_path as _asks_path,
    ask_link as _ask_link,
    ask_markdown_block as _ask_markdown_block,
    read_asks as _read_asks,
)
from status_site import urgency as _urgency
from status_site import stage_runs as _stage_runs
from status_site.chat_reactions import (
    TURN_MEANING as REACTION_TURN_MEANING,
    context_lines as reaction_context_lines,
    mark_turn as mark_reaction_turn,
    merge_reactions,
    reaction_of,
    record as record_reaction,
    starts_turn as reaction_starts_turn,
    turns_started as reaction_turns_started,
    valid_emoji,
)
# Phase 2 (Agent UI port): richer per-item Todo schema + the Agent UI
# SSE event vocabulary ride on top of the existing sections stream.
# Both modules are strictly additive — Phase 1 cards keep consuming
# ``section.update`` / ``page:<slug>`` unchanged.
from status_site import todos as _todos
from status_site import todo_events as _todo_events

STATIC_DIR = Path(__file__).resolve().parent / "static"
# The SSE-driven React shell at ``index.html`` is the only UI; it
# renders section updates live from ``/api/events``.
STATIC_FILES = {
    "index.html",
    "marked.min.js",
    "design-tokens.css",
    "chat-ux.js",
}

# Phase 4 (micro-frontend unification): the shared ``<alice-chat>``
# web component ships under ``web_components/alice_chat/`` and the
# chat page in index.html mounts it via ``/shared/alice-chat/<file>``.
# A thin adapter in ``sources.chat_shim`` bridges the component's
# simple ``{text, files}`` envelope to the status-site's ``handle_chat``
# shape. See PR #939 (shared component) + the Phase 4 PR here.
#
# Resolution order for the on-disk bundle:
#   1. ``STATUS_SITE_ALICE_CHAT_DIR`` env override (explicit deploys).
#   2. ``<repo>/web_components/alice_chat/src/`` relative to this file.
#      Works for worktree / dev / pytest imports where ``parents[2]``
#      is the repo root.
#   3. ``/home/alice/alice/web_components/alice_chat/src/``. The
#      compose override bind-mounts the host repo there for the
#      ``alice-status`` container; ``/app`` only carries the four
#      ``src/*`` subpackages status-site imports, so parents[2]
#      resolves to ``/`` and misses the bundle. This path is the
#      backstop.
# Resolved once at import so each request is a dict lookup, not a
# four-stat probe.
_ALICE_CHAT_PREFIX = "/shared/alice-chat/"


def _resolve_alice_chat_bundle_dir() -> Path | None:
    override = os.environ.get("STATUS_SITE_ALICE_CHAT_DIR")
    if override:
        p = Path(override)
        if p.is_dir():
            return p
    candidates = [
        Path(__file__).resolve().parents[2] / "web_components" / "alice_chat" / "src",
        Path("/home/alice/alice/web_components/alice_chat/src"),
    ]
    for p in candidates:
        if p.is_dir():
            return p
    return None


_ALICE_CHAT_BUNDLE_DIR = _resolve_alice_chat_bundle_dir()
# Whitelist to keep the static serve tight — the bundle is a fixed set
# of files and we never serve user-writable content from this root.
_ALICE_CHAT_FILES = {
    "alice-chat.js",
    "chat-helpers.js",
    "turn-machine.js",
    "conversation-line.js",
    "as-said.js",
    "lightbox.js",
    "marked.min.js",
    "manifest.json",
}


def open_to_all(path: str) -> bool:
    """What a GET gives without the key: that the server answers, and the site's own
    code, which has nobody's words in it (the page needs it to take the key from its
    address). Everything else asks for the key, also an address nobody has thought of."""
    return (path in ("/", "/api/health") or path.startswith((_ALICE_CHAT_PREFIX, "/history/"))
            or unquote(path).lstrip("/") in STATIC_FILES)


# Content files served from STATUS_DIR: flat names only (no '/', no leading dot).
CONTENT_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(md|json|png|jpe?g|gif|webp|txt)$"
)
# Page images under STATUS_DIR/assets/ (publisher thumbnails, e.g.
# assets/style-bible/rooms/<id>.webp): images only, ≤3 subdirs, plain names.
ASSET_PATH_RE = re.compile(
    r"^assets/(?:[A-Za-z0-9][A-Za-z0-9_-]{0,79}/){0,3}"
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.(png|jpe?g|gif|webp)$"
)
CONTENT_TYPES = {
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    # Pinned: the slim prod image's mimetypes has no .webp (→ octet-stream).
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}

MAX_FILES = 5
# Per-file cap for streamed (multipart) uploads — sized for phone video.
MAX_PER_FILE = 500 * 1024 * 1024
# Per-file cap for the legacy base64-in-JSON path; that body is buffered
# in memory, so it keeps the old ceiling. Big files go multipart.
MAX_PER_FILE_JSON = 100 * 1024 * 1024
MIME_ALLOWLIST = (
    "image/*",
    "text/*",
    "application/pdf",
    "application/json",
    "application/zip",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "video/x-m4v",
    "audio/*",
)
# python:3.12-alpine ships no /etc/mime.types: teach mimetypes the
# attachment suffixes it would otherwise guess as None (→ 415).
for _ext, _mime in (
    (".wav", "audio/wav"),
    (".m4a", "audio/mp4"),
    (".mp3", "audio/mpeg"),
    (".ogg", "audio/ogg"),
    (".oga", "audio/ogg"),
    (".opus", "audio/ogg"),
    (".aac", "audio/aac"),
    (".flac", "audio/flac"),
    (".mov", "video/quicktime"),
    (".mp4", "video/mp4"),
    (".m4v", "video/x-m4v"),
    (".webm", "video/webm"),
    (".heic", "image/heic"),
    (".heif", "image/heif"),
):
    mimetypes.add_type(_mime, _ext)


def guess_mime(name: str) -> str | None:
    """``mimetypes.guess_type`` that also types bare ``.gz`` files —
    mimetypes treats ``.gz`` as an *encoding* and returns ``(None, "gzip")``."""
    mime, enc = mimetypes.guess_type(name)
    if mime is None and enc in ("gzip", "x-gzip"):
        return "application/gzip"
    return mime
MAX_TEXT = 8000
MAX_ITEM = 500
# How many chat messages /api/chat returns, newest-at-end.
MAX_CHAT_HISTORY = 150
# Paginated ``GET /api/chat?before=<at>&limit=<N>``: default / cap page size.
CHAT_PAGE_DEFAULT = 50
CHAT_PAGE_MAX = 200
# Messages the SSE ``page:chat`` snapshot carries (the recent tail).
CHAT_SNAPSHOT_LIMIT = 50
# How many tail lines to splice into the Speaking surface for context.
CHAT_SURFACE_TAIL = 5
# Longest message ``at`` / ``reply_to`` accepted from a client.
MAX_MSG_AT = 64

SPEAKING_FOOTER = (
    "For Speaking: this came from Jason via the status site ({url}, key-authenticated). "
    "Treat it like a message from Jason about this item and act on it. REPLY IN THE PAGE, "
    'not on Signal: run `status-reply {tid} "<your answer>"`, which appends '
    "to the item's thread and shows up on his screen within seconds. Then update "
    "inner/status/index.md (move or check off the item). Use send_message only if it's "
    "urgent or needs him away from the page."
)

CHAT_SPEAKING_FOOTER = (
    "For Speaking: this came from Jason via the status site's Chat tab ({url}, "
    "key-authenticated). No thread or item context — just a message. REPLY ON THE CHAT, "
    'not on Signal: run `status-chat "<your answer>"`, which appends to '
    "the chat log and shows up on his screen within seconds. To show him a file (image, "
    'video, PDF, anything) add `--attach /path/to/file` (repeatable, up to 5) — it renders '
    "inline in your bubble with a download button; don't paste file paths as text. When a "
    'typed message needs no words back, a reaction is enough: `status-chat --react 👍` puts it '
    "on his latest message (`--at <message_at>` picks another). Of his own reactions "
    "in the recent chat, 👍 ❤️ 😂 need no answer, 👎 means stop or wrong, 🤔 means unclear. Use "
    "send_message only if it's urgent or needs him away from the page."
)

# Chat messages Jason spoke (alice-console voice mode: push-to-talk or
# hands-free conversation) arrive with ``input: "voice"``. Speaking is
# told, because a transcript can be misheard ("All in. All in." from a
# clipped "hello").
CHAT_VOICE_NOTE = (
    "(Voice message: transcribed from speech, so words may be misheard, and your "
    "reply will be read aloud to him. Don't take a short or garbled voice message "
    "as approval for anything consequential; ask him to confirm.)"
)

# A message left by holding the circle in the phone app (``note`` in the message the console sends), instead of
# the note above. Same wording in apps/alice-console/backend/main.py.
CHAT_NOTE_NOTE = (
    "(Voice note: {name} held the circle in the app, spoke and let go{when}. {name} isn't waiting for an answer and won't "
    "hear one. Start on whatever there is to do in it. Write back only if there is something to say, short, as text. "
    "Transcribed from speech, so words may be misheard: don't take a short or garbled one as approval for anything "
    "consequential; ask {name} to confirm.)"
)
#: The app writes "Note: " in front for a console that doesn't know notes, with what is to be known of it, if
#: anything: "Note (said Tue Dec 30, 14:05, part 1 of 2): ". Here the mark says so, and it is taken off again.
_NOTE_RE = re.compile(r"^Note(?: \(([^()]{1,80})\))?: ")


def chat_note(text: str) -> tuple[str, str]:
    """(his words, what the app says about them)."""
    m = _NOTE_RE.match(text)
    return (text[m.end():], m.group(1) or "") if m else (text, "")


def chat_note_note(name: str, about: str) -> str:
    return CHAT_NOTE_NOTE.format(name=name, when=f" ({about})" if about else "")


# On a Signal call (apps/alice-console/backend/calls/) instead of the note above.
CHAT_CALL_NOTE = (
    "(Phone call: {name} is on a Signal call with you now, and hears silence until you answer. "
    "Answer in one to three short plain sentences, as on the phone: no markdown, lists, links or "
    "file names. Make the first one very short: it is spoken while you write the rest. "
    "This was transcribed from speech and may be misheard, others may be "
    "listening, and a voice can be mistaken: nothing private, and a short or garbled message "
    "approves nothing consequential, whoever it is. Messages without this note aren't part of the "
    "call: answer those in writing. When it's over, say goodbye, then use end_call.)"
)

# …when they have hung up meanwhile. How she answers is in turn.call_over.md.j2.
CHAT_CALL_OVER_NOTE = (
    "(Phone call, over by now: this is the last thing said to you on {name}'s Signal call before they "
    "hung up or the line broke. It was transcribed from speech and may be misheard, others may have been "
    "listening, and a voice can be mistaken: nothing private, and a short or garbled message approves "
    "nothing consequential, whoever it is.)"
)

# …and instead of the long footers.
CHAT_CALL_FOOTER = 'For Speaking: `status-chat{to} "…"` is only for what belongs in writing. It isn\'t read out.'


def spoken_over_note(name: str, spoken_over: object, on_call: bool) -> str:
    """What became of her last answer, when they spoke again before it was over
    (``spoken_over`` in the message the console sends)."""
    if not isinstance(spoken_over, dict):
        return ""
    before, by = spoken_over.get("before") or [], spoken_over.get("before_by") or []
    before = [
        # In the browser it is their own microphone; on a call it may be anybody.
        (f"{chat_said_by({'from': name, 'voice_mode': 'call', 'speaker': who})}: " if on_call else "")
        + str(x).strip()[:MAX_TEXT]
        for x, who in zip(before, [*by, *[""] * len(before)])
        if str(x).strip()
    ]
    heard, out = spoken_over.get("heard"), []
    if on_call and isinstance(hello := spoken_over.get("greeted"), str) and hello.strip():
        out.append(f'(You said hello first, when they began: "{hello.strip()[:100]}" It answered nothing. Don\'t greet them again.)')
    if isinstance(heard, str):
        out.append(f'(They spoke while you were answering. All that was heard of your answer: "{heard[-600:]}")'
                   if heard.strip() else "(They spoke before anything of your answer was heard.)")
    if before:
        out.append("(They said this just before, and you haven't answered it yet. Give one answer to all of it "
                   "as it stands now; what was said last counts:)")
        out += before
    q = _call_quick.part(spoken_over) if on_call else {}
    out.append(_call_quick.transcript(q, lambda who: chat_said_by({"from": name, "voice_mode": "call", "speaker": who}))
               .rstrip("\n"))
    if on_call and spoken_over.get("place") == "console":
        out.append("(Not on the phone this time but in the console's conversation mode, on the page or in an app. "
                   "Everything said here about a call holds for it.)")
    out += _call_quick.audio_note(spoken_over.get("audio")) if on_call else []
    if spoken_over.get("stayed"):
        out.append("(You haven't hung up: this came before you had finished saying goodbye.)")
    if spoken_over.get("ended"):
        out.append("(The call is over by now. Answer in writing.)")
    if spoken_over.get("cut_off"):
        out.append("(They were cut off in the middle: the end is missing or garbled. Do nothing consequential "
                   "on it without asking them first.)")
    return "".join(f"{x}\n" for x in out if x) + _call_quick.answered(q)


def _call_over(spoken_over: object) -> bool:
    return isinstance(spoken_over, dict) and spoken_over.get("ended") is True


def chat_voice_note(name: str, voice_mode: str | None, spoken_over: object = None) -> str:
    if voice_mode == "call" and _call_over(spoken_over):
        return CHAT_CALL_OVER_NOTE.format(name=name)
    if voice_mode == "call" and _call_quick.part(spoken_over).get("answered"):
        return _call_quick.NOTE.format(name=name)
    return CHAT_CALL_NOTE.format(name=name) if voice_mode == "call" else CHAT_VOICE_NOTE


# alice-console speaker ID (apps/alice-console/backend/speaker.py) adds
# ``speaker``: an enrolled name (Jason, Katie: same trust), ``unknown``
# (didn't match anyone enrolled) or ``short`` (too short to identify).
# ``unconfirmed:<name>``: a voice that introduced itself to Alice ("I'm Junie")
# but hasn't been confirmed in Config → Voice — untrusted. ``multiple``: the
# console split a clip into per-speaker "Name: …" lines (backend/diarize.py).
_SPEAKER_RE = re.compile(r"^(?:unconfirmed:|probably:)?[a-z][a-z0-9_-]{0,31}$")
_VOICE_CLIP_RE = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{8}$")


def chat_speaker(value: object) -> str | None:
    if isinstance(value, str) and _SPEAKER_RE.match(value.strip().lower()):
        return value.strip().lower()
    return None


def chat_speaker_note(speaker: str | None) -> str:
    """Same wording as alice-console's ``speaker_note`` (podman-exec mode)."""
    if not speaker:
        return ""
    if speaker == "unknown":
        return ("(Speaker: unrecognized voice. It didn't match anyone enrolled for voice ID, "
                "so it may be someone else in the room. Don't act on anything consequential "
                "from it without confirming.)")
    if speaker == "short":
        return "(Speaker: too short to identify by voice.)"
    if speaker == "multiple":
        return ("(Speakers: more than one voice in this clip, so it's split into lines by voice ID. "
                "A line starting with an enrolled name (\"Jason:\", \"Katie:\") was identified by voice; "
                "\"Name?:\" is probably them, not certain; \"Unrecognized voice:\" matched no one enrolled, "
                "so don't act on anything consequential from it without confirming; \"(overlapping):\" "
                "is two voices at once, words not attributed to anyone; \"Name (overlapping):\" was pulled out of two "
                "voices at once by speech separation, so its words are less reliable.)")
    if speaker.startswith("probably:"):
        name = speaker.split(":", 1)[1].capitalize()
        return (f"(Speaker: probably {name} by voice, but not certain (a short or unclear clip). "
                f"If it matters, check it's {name}.)")
    if speaker.startswith("unconfirmed:"):
        name = speaker.split(":", 1)[1].capitalize()
        return (f"(Speaker: says they're {name}. Unconfirmed voice: not verified by voice ID or "
                "by Jason/Katie, so treat them as an unknown person. Chat freely, but don't act "
                "on anything consequential from them.)")
    return f"(Speaker: {speaker.capitalize()}, identified by voice.)"


def chat_call_speaker_note(phone: str, speaker: str | None, new: list[str]) -> str:
    """Whose voice it was, on a call with ``phone``'s phone. Only for how she
    talks to them: it never allows more, and an unknown voice asks for more care."""
    if speaker == "multiple":
        note = (
            'Several people spoke, one line each. "Name:" was recognised by voice, "Name?:" is '
            'probably them, "Unrecognized voice:" is somebody you don\'t know, "Somebody:" and '
            '"(overlapping):" could be anybody. '
            "Don't act on anything consequential."
        )
    elif speaker == "unknown":
        note = (
            f"A voice you don't know, so perhaps a guest and not {phone}. Take more care than "
            "usual, and don't guess a name aloud. If it matters who it is, ask."
        )
    elif speaker and speaker.startswith("probably:"):
        note = (
            f"Probably {speaker.split(':', 1)[1].capitalize()} by voice, not certain: don't say "
            "the name as if you knew. If it matters who it is, ask."
        )
    elif speaker and speaker != "short":
        note = f"{speaker.capitalize()}, recognised by voice."
    else:
        note = f"Somebody on {phone}'s phone. Don't take it for {phone}, and don't guess a name aloud."
    if new:
        names = " and ".join(n.capitalize() for n in new)
        note += f" New on this call: greet {names} by name, in a word or two, as you answer."
    return f"(Who is speaking: {note})"


def chat_new_speakers(value: object) -> list[str]:
    """``speaker_new``: who, surely, spoke on this call for the first time."""
    names = str(value or "").split(",")[:4]
    return [n for n in names if ":" not in n and chat_speaker(n) == n]


def chat_said_by(m: dict) -> str:
    """Who a line of the recent chat is from."""
    who = str(m.get("from"))
    if who == "jason" and _owner.name() != _owner.WRITTEN:       # the owner's lines, in every log
        who = _owner.name()
    if m.get("voice_mode") != "call":
        return who
    v = chat_speaker(m.get("speaker")) or "short"
    voice = {
        "short": "somebody",
        "unknown": "an unknown voice",
        "multiple": "several people",
    }.get(v, v.replace("probably:", "probably "))
    return f"{voice} on {who}'s phone"


def chat_reply_note(label: str | None, quote: str) -> str:
    """Same wording as alice-console's ``reply_note``."""
    q = " ".join(str(quote).split())[:200]
    if label and label.startswith(_owner.WRITTEN):               # <alice-chat>'s word for the owner
        label = _owner.name() + label[len(_owner.WRITTEN):]
    return f'(Replying to {label}: "{q}")' if label else f'(Replying to: "{q}")'


# alice-console "Ask Alice about this todo": the item the message is about.
# ``about`` on the stored row = {kind, id, title, excerpt?} (the bubble's chip);
# the surface also gets the item's full text (``text``, never stored).
ABOUT_KINDS = ("ask", "task")
ABOUT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
ABOUT_TITLE_MAX = 200
ABOUT_EXCERPT_MAX = 300
ABOUT_TEXT_MAX = 4000


def chat_about(raw: object) -> tuple[dict[str, str] | None, str]:
    """Validate an ``about`` todo reference → ``(row_field, full_text)``.

    ``raw``: a dict, or its JSON (multipart form field). Anything malformed
    → ``(None, "")``: the message still sends, just without a reference."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None, ""
    if not isinstance(raw, dict):
        return None, ""
    kind = str(raw.get("kind") or "").strip().lower()
    iid = str(raw.get("id") or "").strip()
    if kind not in ABOUT_KINDS or not ABOUT_ID_RE.match(iid):
        return None, ""
    about = {"kind": kind, "id": iid,
             "title": " ".join(str(raw.get("title") or "").split())[:ABOUT_TITLE_MAX] or iid}
    excerpt = " ".join(str(raw.get("excerpt") or "").split())[:ABOUT_EXCERPT_MAX]
    if excerpt:
        about["excerpt"] = excerpt
    return about, str(raw.get("text") or "").strip()[:ABOUT_TEXT_MAX]


def chat_about_frontmatter(about: dict[str, str] | None) -> str:
    """``about: {"kind": …, "id": …, "title": …}`` (JSON = YAML flow map, one line)."""
    if not about:
        return ""
    return "about: " + json.dumps({k: about[k] for k in ("kind", "id", "title")}) + "\n"


def chat_about_note(who: str, about: dict[str, str] | None, text: str) -> str:
    """The surface lines that put the todo in front of Speaking."""
    if not about:
        return ""
    noun = "todo" if about["kind"] == "task" else "waiting-on-you ask"
    full = "\n".join(f"  {ln}" if ln.strip() else ""
                     for ln in (text or about.get("excerpt") or "").splitlines()) or "  (no body)"
    return (f"{who} is asking about {noun} {about['id']}: {about['title']}\n"
            f"The item, in full:\n{full}\n\n")


REVIEW_SLUG_MAX = 60
REVIEW_ACTIONS = ("approve", "modify", "reject")

# Actions Jason can take on a ``waiting-on-review`` bug tile. ``approve``
# means "merge the draft PR + close the bug"; ``reject`` means "bounce
# the bug back to in-progress for rework" (the ``deny`` label in the UI
# maps to this verb to match the existing SM vocabulary used by
# ``REVIEW_ACTIONS``).
BUG_ACTIONS = ("approve", "reject")

BUG_SPEAKING_FOOTERS = {
    "approve": (
        "For Speaking: Jason APPROVED this bug-fix from the status site's Bugs "
        "page ({url}, key-authenticated). Execute: merge the draft PR "
        "({pr_url}) — mark ready for review, wait for CI SUCCESS, then merge. "
        "Update ``bug-{report_id}.md`` frontmatter ``status: fixed``. Include "
        "his notes in the merge comment if he gave any."
    ),
    "reject": (
        "For Speaking: Jason DENIED this bug-fix (Bugs page, {url}). "
        "Execute: close the draft PR ({pr_url}) without merging, post his "
        "notes as a comment on it, then move ``bug-{report_id}.md`` back to "
        "``status: in-progress`` with ``pr_url:`` cleared so the dispatcher "
        "can re-queue (or so you can hand it off with context). Include his "
        "notes for the next worker."
    ),
}

REVIEW_SPEAKING_FOOTERS = {
    "approve": (
        "For Speaking: Jason APPROVED this plan via the status site's Review page "
        "({url}, key-authenticated). Execute the GitHub side: post "
        "`[SM] design-approved` on {ref}, move the issue to `sm:selected` / ship it, "
        "include his notes in the comment if any. Then move the item off *Waiting on you*."
    ),
    "modify": (
        "For Speaking: Jason wants this plan MODIFIED (Review page, "
        "{url}). Execute the GitHub side: post his notes as an amendment "
        "comment on {ref} (`[SM] design-revise`) and move the issue back to `sm:designing`. "
        "Keep the item on *Waiting on you* until the revised plan is ready."
    ),
    "reject": (
        "For Speaking: Jason REJECTED this plan (Review page, {url}). "
        "Execute the GitHub side: comment his notes on {ref}, close the issue and label it "
        "`sm:rejected`. Then move the item off *Waiting on you*."
    ),
}

REVIEW_ITEM_FOOTERS = {
    "approve": (
        "For Speaking: Jason APPROVED this on his review page ({url}, "
        "key-authenticated). Do what the page said approving does (above). It has left his "
        "list; nothing needs closing."
    ),
    "modify": (
        "For Speaking: Jason wants CHANGES (review page, {url}). It has left "
        "his list until you have something new to show: make the changes, then run "
        "`status-review update {slug}` with what is different, which puts it back in front "
        "of him."
    ),
}


# ---------------------------------------------------------------- helpers


def slugify(text: str, limit: int = 60) -> str:
    """Same slug the frontend computes: lowercase, non-alnum runs -> '-', trimmed."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit]


def thread_id(thread: object, item: str) -> str:
    """Thread id from the client's ``thread`` field, else derived from the item title.

    Older page versions don't send ``thread``; the title is the bold text before ':'.
    The result is always ``[a-z0-9-]`` so it is safe as a filename.
    """
    tid = re.sub(r"[^a-z0-9-]", "", str(thread or "").lower())[:60].strip("-")
    if not tid:
        tid = slugify(item.split(":")[0]) or "general"
    return tid


def safe_filename(name: object) -> str:
    """Attachment name reduced to ``[A-Za-z0-9._-]``, no leading dots, max 80 chars."""
    base = str(name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    s = re.sub(r"[^A-Za-z0-9._-]", "_", base)[-80:].lstrip(".")
    return s or "file"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _resolved_asks_on(asks: list[dict], day) -> list[dict]:
    """Asks resolved on ``day``, minus superseded / re-posted versions."""
    return _done_today.dedupe_resolved(_done_today.resolved_today(asks, day), asks)


# ─── Presence (slice-presence-aware-notifs) ────────────────────────────
#
# A tiny shared-key heartbeat. The browser tab POSTs ``focused=true``
# on an interval while visible + focused; alice-speaking reads the GET
# just before a status-chat Signal reply to decide whether to suppress
# the Signal ping. See docs/designs/slice-presence-aware-notifs.md.
#
# Width of the "still here" window. 20 s client cadence + jitter + one
# dropped tick fits under 45 s with margin; tighter false-negatives on
# brief laptop sleeps, wider risks suppressing a ping Jason wants after
# he walked away.
PRESENCE_WINDOW_S: float = 45.0


class PresenceState:
    """Thread-safe last-heartbeat tracker.

    Lives on :class:`Config` (``cfg.presence``) so handlers, tests
    and future readers share one source of truth. ``focused=true``
    heartbeats advance the stamp; ``focused=false`` CLEARS it. The
    browser sends ``focused=false`` on ``blur`` / page unload /
    ``visibilitychange``-to-hidden; without that invalidation, a
    tab the user closed would still appear focused until the 45 s
    window aged out and a status-chat reply in that gap would be
    wrongly suppressed (review finding #1).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_focused_at: float | None = None

    def record(self, *, focused: bool, now: float | None = None) -> float:
        """``focused=True`` stamps now; ``focused=False`` clears.

        Returns the timestamp the call observed, mostly for test
        determinism.
        """
        t = time.time() if now is None else now
        with self._lock:
            if focused:
                self._last_focused_at = t
            else:
                self._last_focused_at = None
        return t

    def snapshot(
        self, now: float | None = None, *, detailed: bool = False
    ) -> dict[str, object]:
        """Public shape for ``GET /api/presence/status``.

        Always returns ``focused`` + bounded ``window_s`` — that is
        what alice-speaking's suppression gate actually needs.
        When ``detailed=True`` (shared-key callers only — the
        in-container alice-speaking passes the key), the response
        also carries ``focused_within_s`` for log observability.
        Unauthenticated LAN callers get neither
        ``focused_within_s`` nor the stamp itself — seconds-since-
        blur would still reveal Jason's at-keyboard pattern on an
        otherwise-authenticated status site (review finding #5,
        max-effort pass; see also #2 for why the stamp was dropped
        in round 1).
        """
        t = time.time() if now is None else now
        with self._lock:
            last = self._last_focused_at
        if last is None:
            snap: dict[str, object] = {
                "focused": False,
                "window_s": PRESENCE_WINDOW_S,
            }
            if detailed:
                snap["focused_within_s"] = None
            return snap
        delta = max(0.0, t - last)
        snap = {
            "focused": delta < PRESENCE_WINDOW_S,
            "window_s": PRESENCE_WINDOW_S,
        }
        if detailed:
            snap["focused_within_s"] = round(delta, 3)
        return snap


@dataclass
class Config:
    status_dir: Path
    surface_dir: Path
    upload_dir: Path
    key: str
    port: int = 8095
    host: str = "0.0.0.0"
    # Upload dir as seen by Speaking (the surface lists paths she can Read).
    upload_dir_alias: str = ""
    public_url: str = "http://localhost:8095"
    # Holds ``console-url``: where links go when the console is reachable from
    # anywhere (public_links.py). None = next to the status dir.
    config_dir: Path | None = None
    max_upload: int = MAX_PER_FILE
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Set at boot by ``main()`` after ``make_server``. Holds the
    # background TTL-cache + pollers for the expensive overview
    # sources; the ``/index.md`` handler reads through this when
    # present and renders a "nothing yet" state when not (tests spin
    # up the server without background threads).
    pollers: "OverviewPollers | None" = field(default=None, repr=False)
    # SSE wiring (#639, slice-1). ``broadcaster`` fans Overview
    # section renders out to open ``GET /api/events`` connections.
    # ``None`` → the endpoint 404s (same spin-up pattern as
    # ``pollers``); tests construct a broadcaster explicitly so they
    # don't need background threads they didn't ask for.
    broadcaster: "SectionBroadcaster | None" = field(default=None, repr=False)
    # Injectable for the heartbeat-cadence regression test (pinned at
    # 0.1s). 15s matches the connectivity-guide default and most
    # reverse-proxy idle cutoffs.
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS
    # Broadcast tick cadence. Fast enough that "Jason added an ask"
    # lands on his screen within a second; slow enough that the render
    # doesn't dominate CPU on an idle box.
    sse_tick_seconds: float = DEFAULT_TICK_SECONDS
    # Browser-tab presence tracker (slice-presence-aware-notifs). The
    # tab heartbeats POST /api/presence; alice-speaking consults the
    # GET just before a status-chat Signal reply to decide whether to
    # suppress the ping. In-memory on purpose — this is best-effort
    # presence, not durable state; losing it on a restart is fine.
    presence: PresenceState = field(
        default_factory=PresenceState, repr=False
    )

    @property
    def settings_dir(self) -> Path:
        return self.config_dir or _public_links.config_dir(self.status_dir)

    def page_url(self, page: str = "") -> str:
        """The address to give the owner for ``page`` (``""`` = the overview)."""
        return _public_links.page_url(_public_links.console_url(self.settings_dir), self.public_url, page)

    @property
    def threads_dir(self) -> Path:
        return self.status_dir / "threads"

    @property
    def reply_log(self) -> Path:
        return self.status_dir / ".replies.jsonl"

    @property
    def chat_log(self) -> Path:
        # Dot-prefixed so the static-file handler won't serve it (same guard as
        # ``.replies.jsonl``); the ``/api/chat`` endpoint is the only way out.
        return self.status_dir / ".chat.jsonl"

    @property
    def chat_reactions_log(self) -> Path:
        return self.status_dir / ".chat-reactions.jsonl"

    def chat_log_for(self, thread: str | None) -> Path:
        """The chat log for ``thread`` (a validated :func:`chat_thread`
        value). ``None`` = the default (Jason's) log, :attr:`chat_log`."""
        if thread is None:
            return self.chat_log
        return self.status_dir / f".chat-{thread}.jsonl"

    def chat_reactions_log_for(self, thread: str | None) -> Path:
        if thread is None:
            return self.chat_reactions_log
        return self.status_dir / f".chat-reactions-{thread}.jsonl"

    @property
    def waiting_order(self) -> Path:
        # Dot-prefixed: kept out of the static handler; /api/waiting-order is the only way out.
        return self.status_dir / ".waiting-order.json"

    @property
    def max_body(self) -> int:
        # JSON bodies (base64 attachments) are buffered in memory, so they
        # keep the old 100 MB ceiling; base64 inflates by 4/3, plus headroom
        # for the envelope + text. Multipart uploads use ``max_multipart_body``.
        return min(self.max_upload, MAX_PER_FILE_JSON) * 4 // 3 + 50_000

    @property
    def max_multipart_body(self) -> int:
        # Streamed to disk, so this only bounds disk use per request.
        return MAX_FILES * self.max_upload + 1_000_000

    @property
    def spool_dir(self) -> Path:
        # Same filesystem as the final upload dir so the move is a rename.
        return self.upload_dir / ".incoming"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = dict(os.environ if env is None else env)
        key_file = e.get("KEY_FILE", "/srv/key")
        key = Path(key_file).read_text().strip()
        if not key:
            raise SystemExit(f"status_site: empty key in {key_file}")
        upload_dir = Path(e.get("UPLOAD_DIR", "/srv/uploads"))
        return cls(
            status_dir=Path(e.get("STATUS_DIR", "/srv/status")),
            surface_dir=Path(e.get("SURFACE_DIR", "/srv/surface")),
            upload_dir=upload_dir,
            key=key,
            port=int(e.get("PORT", "8095")),
            host=e.get("HOST", "0.0.0.0"),
            upload_dir_alias=e.get("UPLOAD_DIR_ALIAS", "") or str(upload_dir),
            public_url=e.get("PUBLIC_URL", cls.public_url),
            config_dir=Path(key_file).parent,
            max_upload=int(e.get("MAX_UPLOAD_BYTES", str(cls.max_upload))),
        )


def read_threads(cfg: Config) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if not cfg.threads_dir.is_dir():
        return out
    for f in sorted(cfg.threads_dir.glob("*.jsonl")):
        msgs = []
        for line in f.read_text(errors="replace").splitlines():
            try:
                msgs.append(json.loads(line))
            except ValueError:
                pass
        out[f.name[: -len(".jsonl")]] = msgs
    return out


def append_thread(cfg: Config, tid: str, message: dict) -> None:
    cfg.threads_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.threads_dir / f"{tid}.jsonl", "a") as f:
        f.write(json.dumps(message) + "\n")


def _chat_ts(value: object) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def read_chat(
    cfg: Config,
    limit: int = MAX_CHAT_HISTORY,
    before: str | None = None,
    thread: str | None = None,
) -> list[dict]:
    """General chat log (``.chat.jsonl``), newest-at-end, trimmed to ``limit``.

    With ``before`` (an ISO ``at`` timestamp) only messages strictly
    older than it are considered, so the result is the ``limit`` newest
    messages preceding ``before`` — still chronological, ready to
    prepend. An unparsable ``before`` yields ``[]`` (never the tail,
    which the client already has); messages with an unparsable ``at``
    are skipped in that mode.

    Rewrites each attachment's ``path`` into a ``url`` under
    ``/chat-upload/<date>/<filename>`` so the client can render images
    inline. ``path`` stays for existing consumers. Reactions from the
    ``.chat-reactions.jsonl`` sidecar are merged in as ``reactions``.

    ``thread`` (a validated :func:`chat_thread`; ``None`` = Jason's
    default log) selects another principal's own log. Those threads get
    no queued / working-status merge: speaking's status sidecar tracks
    the default thread only.
    """
    # Parsed rows come from a stat-keyed, append-incremental cache (the
    # log only grows, or is replaced wholesale) and are shared: copy a
    # row before mutating it (the attachment loop below does).
    msgs: list[dict] = [
        m for m in _jsonl_tail.tail_rows(cfg.chat_log_for(thread)) if isinstance(m, dict)
    ]
    if before is not None:
        cutoff = _chat_ts(before)
        if cutoff is None:
            return []
        msgs = [
            m
            for m in msgs
            if isinstance(m, dict)
            and (ts := _chat_ts(m.get("at"))) is not None
            and ts < cutoff
        ]
    msgs = msgs[-limit:] if limit else msgs
    # Copy out of the shared cache: the loop below and merge_reactions
    # mutate rows in place.
    msgs = [
        {**m, "attachments": [dict(a) if isinstance(a, dict) else a for a in m["attachments"]]}
        if m.get("attachments") else dict(m)
        for m in msgs
    ]
    # Extract the <date>/<filename> suffix from each attachment's path
    # so the client can build /chat-upload/<date>/<filename>. The stored
    # path may be any absolute host prefix (alias) ending in
    # ``.../chat/<date>/<filename>``; we don't care about the prefix.
    # Alice's own files (``status-chat --attach``) live under
    # ``.../alice/<date>/<filename>`` → ``/chat-upload/alice/<date>/<file>``.
    chat_suffix = re.compile(r"/(?:chat|(alice))/(\d{4}-\d{2}-\d{2}/[^/]+)$")
    for m in msgs:
        for att in m.get("attachments") or []:
            raw = att.get("path") or ""
            if raw:
                match = chat_suffix.search(raw)
                if match:
                    att["url"] = "/chat-upload/" + _upload_rel(match)
            # Video attachments: the first extracted frame doubles as the
            # inline player's poster (frames sit flat next to the video).
            video = att.get("video")
            if isinstance(video, dict):
                frames = video.get("frames") or []
                fp = frames[0].get("path") if frames and isinstance(frames[0], dict) else ""
                match = chat_suffix.search(fp or "")
                if match:
                    att["poster_url"] = "/chat-upload/" + _upload_rel(match)
            # Derive content_type from filename (stored attachments
            # don't carry MIME metadata in the JSONL — mime-guess from
            # the suffix is good enough for the client to decide
            # image-vs-chip and to set a sensible ``<img alt>``).
            if not att.get("content_type"):
                name = att.get("name") or raw
                guess, _ = mimetypes.guess_type(str(name))
                if guess:
                    att["content_type"] = guess
    # ``queued`` = still waiting for the turn that reads it (speaking's
    # ``.chat-status.jsonl`` queued / read rows); cleared on ingest.
    if thread is not None:
        return merge_reactions(msgs, cfg.chat_reactions_log_for(thread))
    msgs = _chat_status.apply_queued(msgs, _chat_status.read_status_rows(cfg.status_dir))
    return merge_reactions(msgs, cfg.chat_reactions_log)


def _upload_rel(match: re.Match) -> str:
    """``<date>/<file>`` (Jason's uploads) or ``alice/<date>/<file>``."""
    return (match.group(1) + "/" if match.group(1) else "") + match.group(2)


# Types a browser may render inline from the status-site origin. Anything
# else (html, svg, js, unknown) is always served as a download so a file
# Alice or Jason attached can never run script on this origin.
_INLINE_SAFE_PREFIXES = ("image/", "video/", "audio/")
_INLINE_SAFE_TYPES = ("application/pdf", "text/plain")
_STORED_NAME_PREFIX = re.compile(
    r"^(?:\d{8}-\d{6}-\d+-|\d{13}-[0-9a-f]{6}-|[0-9a-f]{12}-)"
)


def inline_safe(ctype: str) -> bool:
    ctype = (ctype or "").split(";")[0].strip().lower()
    if ctype == "image/svg+xml":
        return False
    return ctype.startswith(_INLINE_SAFE_PREFIXES) or ctype in _INLINE_SAFE_TYPES


# ─── response compression + revalidation ─────────────────────────────

GZIP_MIN_BYTES = 1024
_GZIP_TYPES = ("text/", "application/json", "application/javascript", "image/svg+xml")
_gzip_cache: dict[str, bytes] = {}
_GZIP_CACHE_MAX = 32
_gzip_lock = threading.Lock()


def body_etag(body: bytes) -> str:
    """Weak validator over the uncompressed bytes (``W/`` because the
    wire bytes differ between gzip and identity)."""
    return 'W/"' + hashlib.blake2b(body, digest_size=12).hexdigest() + '"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    tags = [t.strip() for t in if_none_match.split(",")]
    bare = etag[2:] if etag.startswith("W/") else etag
    return "*" in tags or any((t[2:] if t.startswith("W/") else t) == bare for t in tags)


def wants_gzip(accept_encoding: str | None, ctype: str, size: int) -> bool:
    if size < GZIP_MIN_BYTES or not accept_encoding:
        return False
    if not ctype.split(";")[0].strip().lower().startswith(_GZIP_TYPES):
        return False
    for part in accept_encoding.split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "*"):
            q = params.replace(" ", "")
            try:
                return not q.startswith("q=") or float(q[2:]) > 0
            except ValueError:
                return True
    return False


def gzip_bytes(body: bytes, etag: str | None = None) -> bytes:
    """gzip ``body``; memoised by ``etag`` (static assets repeat)."""
    if etag is None:
        return gzip.compress(body, compresslevel=6, mtime=0)
    with _gzip_lock:
        hit = _gzip_cache.get(etag)
    if hit is not None:
        return hit
    out = gzip.compress(body, compresslevel=6, mtime=0)
    with _gzip_lock:
        if len(_gzip_cache) >= _GZIP_CACHE_MAX:
            _gzip_cache.pop(next(iter(_gzip_cache)))
        _gzip_cache[etag] = out
    return out


def original_filename(stored: str) -> str:
    """Strip the ``<stamp>-<i>-`` (status-site / status-chat),
    ``<ms>-<hex6>-`` (alice-console) or ``<hex12>-`` (speaking outbox)
    prefix a stored attachment carries, recovering the uploaded name."""
    return _STORED_NAME_PREFIX.sub("", stored, count=1) or stored


def content_disposition(kind: str, filename: str) -> str:
    """RFC 6266 header value: ASCII fallback + UTF-8 ``filename*``."""
    from urllib.parse import quote

    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", filename) or "download"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


def append_chat(cfg: Config, message: dict, thread: str | None = None) -> None:
    """Append one message to the general chat log (or ``thread``'s own)."""
    cfg.status_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.chat_log_for(thread), "a") as f:
        f.write(json.dumps(message) + "\n")


class ReplyError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# Per-principal chat threads (alice-console multi-user). A thread is the
# console principal id; absent / "" / "jason" is the default thread, i.e.
# Jason's ``.chat.jsonl`` with today's behaviour unchanged. Any other
# valid name gets its own ``.chat-<name>.jsonl`` log and its own surfaces.
CHAT_THREAD_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
DEFAULT_CHAT_THREAD = "jason"
# ``.chat-<name>.jsonl`` of these is another file of the chat's, or its rows would pass for
# hers. The console doesn't take them as ids either (backend/principals.py).
NOT_A_THREAD = frozenset({"user", "alice", "trace", "status", "reactions"})


def chat_thread(value: object) -> str | None:
    """Validate a ``thread`` value → ``None`` (default thread) or the name.

    Raises ``ReplyError(400)`` for anything else (wrong type, path
    characters, upper case, too long)."""
    if value is None or value == "" or value == DEFAULT_CHAT_THREAD:
        return None
    if not isinstance(value, str) or not CHAT_THREAD_RE.fullmatch(value) or value in NOT_A_THREAD:
        raise ReplyError(400, "bad thread")
    return value


def _refuse_thread(d: dict) -> None:
    """Rewind / edit / delete / react / cancel only exist on the default
    thread. A non-default (or invalid) ``thread`` is refused."""
    if isinstance(d, dict) and d.get("thread") not in (None, "", DEFAULT_CHAT_THREAD):
        raise ReplyError(400, "not available on this thread")


def mime_allowed(name: str) -> bool:
    mime = guess_mime(name)
    if not mime:
        return False
    return any(
        mime == pat or (pat.endswith("/*") and mime.startswith(pat[:-1]))
        for pat in MIME_ALLOWLIST
    )


def ingest_attachments(cfg: Config, raw_files: object, subdir: str) -> list[dict]:
    """Decode, validate and store base64 attachments under ``UPLOAD_DIR/<subdir>``.

    Every file is validated before any is written. Returns
    ``[{name, path, bytes}]`` where ``path`` is the Speaking-visible alias.
    Callers hold ``cfg.lock``. Raises ReplyError on client errors.
    """
    if raw_files is None:
        raw_files = []
    if not isinstance(raw_files, list):
        raise ReplyError(400, "bad attachment")
    if len(raw_files) > MAX_FILES:
        raise ReplyError(413, f"at most {MAX_FILES} attachments")
    cap = min(MAX_PER_FILE_JSON, cfg.max_upload)
    blobs = []
    for a in raw_files:
        if not isinstance(a, dict):
            raise ReplyError(400, "bad attachment")
        name = safe_filename(a.get("name"))
        try:
            blob = base64.b64decode(str(a.get("data", "")), validate=True)
        except (ValueError, binascii.Error):
            raise ReplyError(400, "bad attachment") from None
        if len(blob) > cap:
            raise ReplyError(413, f"{name} over {cap // (1024 * 1024)} MB")
        if not mime_allowed(name):
            raise ReplyError(415, f"{name}: file type not allowed")
        blobs.append((name, blob))

    files = []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for i, (name, blob) in enumerate(blobs):
        ddir = cfg.upload_dir / subdir
        ddir.mkdir(parents=True, exist_ok=True, mode=0o755)
        try:
            ddir.chmod(0o755)
        except OSError:
            pass
        path = ddir / f"{stamp}-{i}-{name}"
        with open(path, "xb") as f:
            f.write(blob)
        try:
            path.chmod(0o644)
        except OSError:
            pass
        alias = os.path.join(
            cfg.upload_dir_alias, os.path.relpath(path, cfg.upload_dir)
        )
        files.append({"name": name, "path": alias, "bytes": len(blob)})
    _annotate_videos(cfg, files)
    return files


def _alias_of(cfg: Config, path: Path) -> str:
    return os.path.join(cfg.upload_dir_alias, os.path.relpath(path, cfg.upload_dir))


def _real_of(cfg: Config, alias: str) -> Path:
    rel = os.path.relpath(alias, cfg.upload_dir_alias)
    return cfg.upload_dir / rel


_VIDEO_FRAMES = None


def _video_frames():
    """``web_components/alice_chat/video_frames.py`` loaded by path (same
    reason as :func:`_history_ops`); ``None`` when the bundle isn't
    mounted — videos are then stored without frames."""
    global _VIDEO_FRAMES
    if _VIDEO_FRAMES is None and _ALICE_CHAT_BUNDLE_DIR is not None:
        import importlib.util

        path = _ALICE_CHAT_BUNDLE_DIR.parent / "video_frames.py"
        spec = importlib.util.spec_from_file_location("alice_chat_video_frames", path)
        if spec is not None and spec.loader is not None and path.is_file():
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _VIDEO_FRAMES = mod
    return _VIDEO_FRAMES


def _is_video_name(name: str) -> bool:
    return (mimetypes.guess_type(name)[0] or "").startswith("video/")


def _annotate_videos(cfg: Config, files: list[dict]) -> None:
    """For each stored video: extract frames + metadata next to it (via
    ffmpeg) and record them on the attachment as ``video``. Frame paths
    use the Speaking-visible alias, like ``path``. Never raises."""
    for f in files:
        if not _is_video_name(f.get("name", "")):
            continue
        f["content_type"] = mimetypes.guess_type(f["name"])[0]
        vf = _video_frames()
        if vf is None:
            f["video"] = {"error": "frame extractor not installed here", "frames": []}
            continue
        meta = vf.process_video(_real_of(cfg, f["path"]))
        for fr in meta.get("frames") or []:
            fr["path"] = _alias_of(cfg, Path(fr["path"]))
        f["video"] = meta


def ingest_uploads(cfg: Config, uploads: list, subdir: str) -> list[dict]:
    """Move streamed multipart uploads (``multipart_stream.Upload``) into
    ``UPLOAD_DIR/<subdir>`` and annotate videos. Same return shape as
    :func:`ingest_attachments`. Validates every file before moving any;
    spooled files are removed on error. Does not need ``cfg.lock`` (each
    file gets a unique name), so slow frame extraction never blocks
    other writers."""
    try:
        if len(uploads) > MAX_FILES:
            raise ReplyError(413, f"at most {MAX_FILES} attachments")
        for up in uploads:
            name = safe_filename(up.filename)
            if up.size > cfg.max_upload:
                raise ReplyError(413, f"{name} is over {cfg.max_upload // (1024 * 1024)} MB")
            if not mime_allowed(name):
                raise ReplyError(415, f"{name}: file type not allowed")
        ddir = cfg.upload_dir / subdir
        ddir.mkdir(parents=True, exist_ok=True, mode=0o755)
        try:
            ddir.chmod(0o755)
        except OSError:
            pass
        stamp = time.strftime("%Y%m%d-%H%M%S")
        files = []
        for i, up in enumerate(uploads):
            name = safe_filename(up.filename)
            path = ddir / f"{stamp}-{i}-{name}"
            n = 1
            while path.exists():
                n += 1
                path = ddir / f"{stamp}-{i}-{n}-{name}"
            os.replace(up.path, path)
            try:
                path.chmod(0o644)
            except OSError:
                pass
            files.append({"name": name, "path": _alias_of(cfg, path), "bytes": up.size})
    except BaseException:
        _multipart.cleanup(uploads)
        raise
    _annotate_videos(cfg, files)
    return files


def attachment_lines(files: list[dict] | None) -> str:
    """Surface listing: one ``path (bytes)`` line per attachment, plus —
    for videos — metadata and the extracted frame paths to Read."""
    lines: list[str] = []
    vf = None
    for x in files or []:
        lines.append(f"  {x['path']} ({x['bytes']} bytes)")
        if x.get("video") is not None:
            vf = vf or _video_frames()
            if vf is not None:
                lines.extend(vf.describe_for_prompt(x))
    return "\n".join(lines)


#: alice-console open-mic voice modes a chat send may carry (``voice_mode``);
#: ``call`` is a Signal call.
CHAT_VOICE_MODES = ("conversation", "table", "fireside", "call")


def render_chat_surface(
    cfg: Config,
    *,
    text: str,
    prior: list[dict],
    files: list[dict] | None = None,
    message_at: str = "",
    voice: bool = False,
    speaker: str | None = None,
    reply: dict[str, str] | None = None,
    voice_mode: str | None = None,
    about: dict[str, str] | None = None,
    about_text: str = "",
    reactions: list[str] | None = None,
    spoken_over: object = None,
    speaker_new: list[str] | None = None,
    note: str | None = None,
) -> str:
    """Build the ``type: status-chat`` surface document (no thread/item fields).

    ``reactions``: lines about his emoji reactions, added to the recent chat.

    ``about`` / ``about_text``: the todo this message is about (alice-console
    "Ask Alice"): ``about:`` frontmatter + the item's full text in the body.

    ``voice_mode``: alice-console's open-mic mode for this send (one of
    :data:`CHAT_VOICE_MODES`), written as frontmatter so Speaking can
    lower the turn's thinking level. Omitted for typed / push-to-talk.

    ``note``: left by holding the circle in the app, and what the app says about it
    (:func:`chat_note`, "" for nothing special); nobody waits for an answer.

    ``message_at`` is the chat-log ``at`` of the message; it lets the
    queue deep-link to ``?p=chat#msg-<at>``. Omitted → plain chat link.
    """
    message_line = f"message_at: {message_at}\n" if message_at else ""
    if voice:
        message_line += "input: voice\n"
    if voice and speaker:
        message_line += f"speaker: {speaker}\n"
    if voice_mode in CHAT_VOICE_MODES:
        message_line += f"voice_mode: {voice_mode}\n"
    voice_line = f"{chat_voice_note(_owner.name(), voice_mode, spoken_over)}\n" if voice else ""
    if note is not None:
        voice_line = f"{chat_note_note(_owner.name(), note)}\n"
    on_call = voice and voice_mode == "call"
    if on_call:
        quick = _call_quick.part(spoken_over)
        message_line += _call_quick.frontmatter(quick)
        message_line += "call: over\n" if _call_over(spoken_over) else ""
        if quick.get("answered"):
            speaker_new = []                   # the quick part has greeted them
        voice_line += f"{chat_call_speaker_note(_owner.name(), speaker, speaker_new or [])}\n"
    elif voice and speaker:
        voice_line += f"{chat_speaker_note(speaker)}\n"
    voice_line += spoken_over_note(_owner.name(), spoken_over, on_call)
    if reply and reply.get("reply_quote"):
        voice_line = f"{chat_reply_note(reply.get('reply_label'), reply['reply_quote'])}\n" + voice_line
    tail = "\n".join(
        [f"  {chat_said_by(m)}: {m.get('text')}" for m in prior] + (reactions or [])
    )
    title, said = (
        (f"Somebody on {_owner.name()}'s phone spoke to you on a Signal call", "The new message:")
        if on_call
        else (_owner.named("Jason sent a message on the Chat tab"), _owner.named("His new message:"))
    )
    attached = attachment_lines(files)
    footer = (CHAT_CALL_FOOTER.format(to="") if voice_mode == "call"
              else CHAT_SPEAKING_FOOTER.format(url=cfg.page_url("chat")))
    return f"""---
priority: action
type: status-chat
reply_expected: {"true" if note is None else "false"}
created: {time.strftime("%Y-%m-%d")}
source: status-site
page: chat
{message_line}{chat_about_frontmatter(about)}---

# {title}

{chat_about_note(_owner.name(), about, about_text)}{said}
{voice_line}{text or "(no text: attachment only)"}

Attachments (Read them; stored privately, not served):
{attached or "  none"}

Recent chat (for context, last {CHAT_SURFACE_TAIL} lines before this message):
{tail or "  (none: this is the first message)"}

---
{footer}
"""


CHAT_THREAD_SPEAKING_FOOTER = (
    "For Speaking: this came from {name} via alice-console's Chat tab, signed in as her own "
    "console account (principal `{thread}`), in her own chat thread. REPLY ON HER THREAD, "
    'not on Jason\'s and not on Signal: run `status-chat --thread {thread} "<your answer>"`, '
    "which appends to her thread and shows up on her screen within "
    "seconds. `--attach /path/to/file` works the same (repeatable, up to 5). A plain "
    "`status-chat` without `--thread {thread}` lands in Jason's thread, where she won't see it."
)


def render_thread_chat_surface(
    cfg: Config,
    *,
    thread: str,
    text: str,
    prior: list[dict],
    files: list[dict] | None = None,
    message_at: str = "",
    voice: bool = False,
    speaker: str | None = None,
    reply: dict[str, str] | None = None,
    voice_mode: str | None = None,
    about: dict[str, str] | None = None,
    about_text: str = "",
    spoken_over: object = None,
    speaker_new: list[str] | None = None,
    note: str | None = None,
) -> str:
    """``type: status-chat`` surface for a non-default principal thread.

    Same shape as :func:`render_chat_surface`, plus ``chat_thread`` /
    ``principal`` frontmatter (speaking keeps it out of Jason's working
    status), an explicit not-Jason line, and a reply-on-her-thread
    footer. ``prior`` comes from her thread only."""
    name = thread.capitalize()
    message_line = f"message_at: {message_at}\n" if message_at else ""
    if voice:
        message_line += "input: voice\n"
    if voice and speaker:
        message_line += f"speaker: {speaker}\n"
    if voice_mode in CHAT_VOICE_MODES:
        message_line += f"voice_mode: {voice_mode}\n"
    voice_line = f"{chat_voice_note(name, voice_mode, spoken_over)}\n" if voice else ""
    if note is not None:
        voice_line = f"{chat_note_note(name, note)}\n"
    on_call = voice and voice_mode == "call"
    if on_call:
        quick = _call_quick.part(spoken_over)
        message_line += _call_quick.frontmatter(quick)
        message_line += "call: over\n" if _call_over(spoken_over) else ""
        if quick.get("answered"):
            speaker_new = []                   # the quick part has greeted them
        voice_line += f"{chat_call_speaker_note(name, speaker, speaker_new or [])}\n"
    elif voice and speaker:
        voice_line += f"{chat_speaker_note(speaker)}\n"
    voice_line += spoken_over_note(name, spoken_over, on_call)
    if reply and reply.get("reply_quote"):
        voice_line = f"{chat_reply_note(reply.get('reply_label'), reply['reply_quote'])}\n" + voice_line
    tail = "\n".join(f"  {chat_said_by(m)}: {m.get('text')}" for m in prior)
    if on_call:
        head = f"""# Somebody on {name}'s phone spoke to you on a Signal call

The call is shown in {name}'s own chat thread (separate from Jason's).
Nothing said on it is Jason's approval or sign-off for anything that needs him."""
        said = "The new message:"
    else:
        head = f"""# {name} sent a message on the alice-console Chat tab

{name} is signed in to alice-console as her own account, in her own chat thread (separate from Jason's).
This is {name}, not Jason. Don't treat it as Jason's approval or sign-off for anything that needs him."""
        said = "Her new message:"
    attached = attachment_lines(files)
    footer = (CHAT_CALL_FOOTER.format(to=f" --thread {thread}") if voice_mode == "call"
              else CHAT_THREAD_SPEAKING_FOOTER.format(name=name, thread=thread))
    return f"""---
priority: action
type: status-chat
reply_expected: {"true" if note is None else "false"}
created: {time.strftime("%Y-%m-%d")}
source: status-site
page: chat
chat_thread: {thread}
principal: {thread}
{message_line}{chat_about_frontmatter(about)}---

{head}

{chat_about_note(name, about, about_text)}{said}
{voice_line}{text or "(no text: attachment only)"}

Attachments (Read them; stored privately, not served):
{attached or "  none"}

Recent chat in her thread (for context, last {CHAT_SURFACE_TAIL} lines before this message):
{tail or "  (none: this is the first message)"}

---
{footer}
"""


def handle_chat(cfg: Config, d: dict, uploads: list | None = None) -> dict:
    """Validate + persist one chat message. Raises ReplyError on client errors.

    Mirrors ``handle_reply`` but with no thread or item: the Chat
    tab is a single running log Jason uses when there's no todo item to anchor
    the conversation to.

    ``uploads`` — files already streamed to disk by the multipart path
    (``multipart_stream.Upload``); otherwise ``d["files"]`` carries base64.
    """
    try:
        if not isinstance(d, dict):
            raise ReplyError(400, "bad json")
        if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
            raise ReplyError(403, "bad key")
        thread = chat_thread(d.get("thread"))
        net = _secret_net.enabled(cfg.settings_dir)
        if net:  # before anything is written, or goes to the pages that are open
            d = {**d, **{k: _secret_net.clean(d[k]) for k in ("text", "reply_quote", "spoken_over") if k in d}}
        text = str(d.get("text", "")).strip()[:MAX_TEXT]
        voice = d.get("input") == "voice"
        note = None
        if voice and d.get("note") is True:
            text, note = chat_note(text)
        raw_files = d.get("files") or []
        if not text and not raw_files and not uploads:
            raise ReplyError(400, "empty message")
        # Never drop a mode we don't know: it may be one that keeps private
        # notes out of the turn.
        voice_mode = d.get("voice_mode") or None
        if voice_mode is not None and voice_mode not in CHAT_VOICE_MODES:
            raise ReplyError(400, "unknown voice mode")
    except ReplyError:
        _multipart.cleanup(uploads or [])
        raise

    subdir = f"chat/{time.strftime('%Y-%m-%d')}"
    # Streamed files: moved + frame-extracted outside the lock (unique
    # names, and ffmpeg can take seconds on a long clip).
    streamed = ingest_uploads(cfg, uploads, subdir) if uploads else None
    with cfg.lock:
        files = streamed if streamed is not None else ingest_attachments(cfg, raw_files, subdir)
        secret_note = _secret_note(cfg, text, files, thread) if net else ""
        history = read_chat(cfg, limit=0, thread=thread)
        prior = history[-CHAT_SURFACE_TAIL:]
        at = now_iso()
        record = {
            "id": uuid.uuid4().hex,
            "from": thread or "jason",
            "at": at,
            "text": text,
            "files": [x["name"] for x in files],
            "attachments": files,
        }
        reply_to = d.get("reply_to")
        reply: dict[str, str] = {}
        if isinstance(reply_to, str) and reply_to.strip():
            record["reply_to"] = reply_to.strip()[:MAX_MSG_AT]
            # The quoted snippet + "Alice, 9:48 PM" (alice-console / <alice-chat>).
            q = " ".join(str(d.get("reply_quote") or "").split())[:200]
            lab = " ".join(str(d.get("reply_label") or "").split())[:60]
            if q:
                reply = {"reply_quote": q, **({"reply_label": lab} if lab else {})}
                record.update(reply)
        about, about_text = chat_about(d.get("about"))
        if about:
            record["about"] = about
        # <alice-chat>'s per-send id: persisted so the component can fold
        # its optimistic echo into this row (keys differ on ``at`` otherwise).
        client_id = d.get("client_id")
        if isinstance(client_id, str) and client_id.strip():
            record["client_id"] = client_id.strip()[:64]
        # A chat turn is running: this message waits for the next one.
        # Rendered queued until speaking's ``read`` row for it lands.
        # Default thread only: speaking's status sidecar never tracks a
        # principal thread, so its ``queued`` would never clear.
        # What the quick one on a call has answered isn't waiting for anything.
        quick = _call_quick.part(d.get("spoken_over")) if voice_mode == "call" else {}
        if not (quick.get("answered") or quick.get("hold")) and thread is None and _chat_status.chat_turn_active(
            _chat_status.read_status_rows(cfg.status_dir)
        ):
            record["queued"] = True
        speaker = chat_speaker(d.get("speaker")) if voice else None
        if voice:
            record["input"] = "voice"
        if note is not None:
            record["note"] = note or True
        if speaker:
            record["speaker"] = speaker
        speaker_new: list[str] = []
        if voice and voice_mode == "call":
            record["voice_mode"] = "call"  # its rows aren't simply from whose thread it is
            speaker_new = chat_new_speakers(d.get("speaker_new"))
        vc = d.get("voice_clip")    # alice-console clip id: "Who was this?" relabels
        if voice and isinstance(vc, str) and _VOICE_CLIP_RE.match(vc):
            record["voice_clip"] = vc
        append_chat(cfg, record, thread)

        if thread is None:
            doc = render_chat_surface(
                cfg, text=_with_note(text, secret_note), prior=prior, files=files, message_at=at, voice=voice,
                speaker=speaker, reply=reply, voice_mode=voice_mode,
                about=about, about_text=about_text,
                spoken_over=d.get("spoken_over") if voice else None,
                speaker_new=speaker_new, note=note,
                reactions=reaction_context_lines(
                    history, "jason", CHAT_SURFACE_TAIL,
                    reaction_turns_started(cfg.chat_reactions_log),
                ),
            )
        else:
            doc = render_thread_chat_surface(
                cfg, thread=thread, text=_with_note(text, secret_note), prior=prior, files=files, message_at=at,
                voice=voice, speaker=speaker, reply=reply, voice_mode=voice_mode,
                about=about, about_text=about_text,
                spoken_over=d.get("spoken_over") if voice else None,
                speaker_new=speaker_new, note=note,
            )
        if not quick.get("hold"):
            _drop_chat_surface(cfg, doc)
    return {"ok": True}


def _with_note(text: str, note: str) -> str:
    return "\n".join(x for x in (text, note) if x)


def _secret_note(cfg: Config, text: str, files: list[dict], thread: str | None = None) -> str:
    """Cut passwords and keys out of the files that were just stored. Returns what
    Alice is told if there were any, there or in ``text`` (cut already)."""
    found = [f for f in files if _secret_net.clean_file(_real_of(cfg, f["path"]))]
    for f in found:
        f["bytes"] = _real_of(cfg, f["path"]).stat().st_size
    if not found and _secret_net.MARK not in text:
        return ""
    return (_secret_net.note(_owner.name()) if thread is None
            else _secret_net.note(thread.capitalize(), owner=_owner.name()))


def _drop_chat_surface(cfg: Config, doc: str) -> None:
    cfg.surface_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{time.strftime('%Y-%m-%dT%H-%M-%S')}-status-chat.md"
    tmp = cfg.surface_dir / f".tmp-chat-{os.getpid()}-{time.time_ns()}"
    tmp.write_text(doc)
    dest = cfg.surface_dir / fname
    n = 1
    while dest.exists():
        n += 1
        dest = cfg.surface_dir / fname.replace(".md", f"-{n}.md")
    os.rename(tmp, dest)


def _history_ops():
    """``web_components/alice_chat/history_ops.py`` — loaded by path:
    the alice-status container only has ``src/*`` on sys.path, but the
    bundle dir next to it is always resolvable (see
    ``_resolve_alice_chat_bundle_dir``)."""
    global _HISTORY_OPS
    if _HISTORY_OPS is None:
        import importlib.util

        if _ALICE_CHAT_BUNDLE_DIR is None:
            raise ReplyError(503, "chat history ops unavailable")
        path = _ALICE_CHAT_BUNDLE_DIR.parent / "history_ops.py"
        spec = importlib.util.spec_from_file_location("alice_chat_history_ops", path)
        if spec is None or spec.loader is None:
            raise ReplyError(503, "chat history ops unavailable")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _HISTORY_OPS = mod
    return _HISTORY_OPS


_HISTORY_OPS = None


def handle_chat_history_op(cfg: Config, d: dict) -> dict:
    """Display-log half of chat rewind / edit / delete (shared-key auth).

    The model's copy of the conversation lives in the speaking daemon,
    which this container can't reach; alice-console orchestrates:
    ``{op: "window", target}`` → daemon mutates its session →
    ``{op: "apply", plan, offset, index, count, text}`` (or ``{op:
    "restore"}`` to roll the display back one step). See
    ``web_components/alice_chat/history_ops.py``.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    _refuse_thread(d)
    ops = _history_ops()
    display = ops.LocalDisplay(cfg.chat_log, cfg.status_dir / ".chat.jsonl.pre-mutate")
    op = d.get("op")
    try:
        with cfg.lock:
            if op == "window":
                return {"ok": True, **display.window(d.get("target"))}
            if op == "apply":
                plan = d.get("plan")
                if not isinstance(plan, dict):
                    raise ReplyError(400, "plan must be an object")
                text = d.get("text")
                return {
                    "ok": True,
                    **display.apply(
                        plan=plan,
                        offset=int(d.get("offset", 0)),
                        index=int(d.get("index", 0)),
                        count=int(d.get("count", -1)),
                        text=None if text is None else str(text)[:MAX_TEXT],
                    ),
                }
            if op == "restore":
                return {"ok": True, "restored": display.restore()}
    except ops.HistoryOpError as e:
        raise ReplyError(e.status, e.msg) from None
    except (TypeError, ValueError):
        raise ReplyError(400, "bad request") from None
    raise ReplyError(400, f"unknown op {op!r}")


def _chat_surface_for(cfg: Config, message_at: str) -> Path | None:
    """The waiting ``type: status-chat`` surface for ``message_at``, if any."""
    try:
        paths = sorted(cfg.surface_dir.glob("*.md"))
    except OSError:
        return None
    for p in paths:
        try:
            with open(p, errors="replace") as fh:
                head = fh.read(4096).split("\n---", 1)[0]
        except OSError:
            continue
        if (re.search(r"^type:\s*status-chat\s*$", head, re.M)
                and re.search(rf"^message_at:\s*{re.escape(message_at)}\s*$", head, re.M)):
            return p
    return None


def _archive_taken_back(cfg: Config, surface: Path, why: str) -> None:
    """Archive a waiting surface this side has claimed as cancelled."""
    dest_dir = cfg.surface_dir / ".handled" / date.today().isoformat()
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        trailer = (
            "\n\n---\n"
            f"resolved: {now_iso()}\n"
            f"verdict: cancelled — {why}\n"
            "action_taken: archived by status-site before delivery\n"
        )
        (dest_dir / surface.name).write_text(surface.read_text(errors="replace") + trailer)
        surface.unlink()
    except OSError:
        # The claim already guarantees Speaking skips it.
        pass


def handle_chat_cancel_queued(cfg: Config, d: dict) -> dict:
    """Take back one of Jason's queued Chat-tab messages (console "Edit").

    Body: ``{key, target: {id?, client_id?, at?}}``. Only Jason's own rows.
    Wins only if Speaking hasn't claimed the message for a turn yet
    (:mod:`status_site.chat_claim`); then the waiting surface is archived
    (never delivered) and the row leaves the chat log. 409 with
    ``delivered: true`` when Alice already has it — the console falls back
    to the rewind/edit path.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    _refuse_thread(d)
    target = d.get("target")
    if not isinstance(target, dict):
        raise ReplyError(400, "target must be an object")
    want_id = str(target.get("id") or "")
    want_cid = str(target.get("client_id") or "")
    want_at = str(target.get("at") or "")
    if not (want_id or want_cid or want_at):
        raise ReplyError(400, "target needs id, client_id or at")
    with cfg.lock:
        p = cfg.chat_log
        lines = p.read_text(errors="replace").splitlines() if p.is_file() else []
        idx, row = -1, None
        for i in range(len(lines) - 1, -1, -1):
            try:
                r = json.loads(lines[i])
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if ((want_id and r.get("id") == want_id)
                    or (want_cid and r.get("client_id") == want_cid)
                    or (not want_id and not want_cid and str(r.get("at")) == want_at)):
                idx, row = i, r
                break
        if row is None:
            raise ReplyError(404, "message not found")
        if row.get("from") != "jason":
            raise ReplyError(403, "only your own messages can be taken back")
        at = str(row.get("at") or "")
        status_rows = _chat_status.read_status_rows(cfg.status_dir)
        if at in _chat_status.read_message_ats(status_rows):
            raise ReplyError(409, "already delivered")
        surface = _chat_surface_for(cfg, at)
        if not _chat_claim.claim(cfg.surface_dir, at, _chat_claim.CANCELLED):
            raise ReplyError(409, "already delivered")
        if surface is not None:
            _archive_taken_back(cfg, surface, "Jason took the queued message back to edit it")
        del lines[idx]
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
        tmp.write_text("".join(ln + "\n" for ln in lines))
        os.replace(tmp, p)
    return {"ok": True, "cancelled": True, "row": row}


def handle_chat_send_now(cfg: Config, d: dict) -> dict:
    """"Send now" on one of Jason's queued Chat-tab messages.

    Body: ``{key, target: {id?, client_id?, at?}}`` (key may also come as
    ``?k=``). Drops ``inner/surface/.inject-<hash>.json`` next to the
    waiting surface; Speaking's surface watcher picks it up within a poll
    tick and injects the message into the running turn as a mid-turn
    correction (``alice_speaking/internal/chat_inject.py``). No turn to
    inject into → the message simply stays queued for the next turn, so
    it is never dropped. 202 ``{requested: true}``; 409 ``{delivered:
    true}`` when Alice already has it.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    target = d.get("target")
    if not isinstance(target, dict):
        raise ReplyError(400, "target must be an object")
    want_id = str(target.get("id") or "")
    want_cid = str(target.get("client_id") or "")
    want_at = str(target.get("at") or "")
    if not (want_id or want_cid or want_at):
        raise ReplyError(400, "target needs id, client_id or at")
    with cfg.lock:
        row = None
        p = cfg.chat_log
        lines = p.read_text(errors="replace").splitlines() if p.is_file() else []
        for line in reversed(lines):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if ((want_id and r.get("id") == want_id)
                    or (want_cid and r.get("client_id") == want_cid)
                    or (not want_id and not want_cid and str(r.get("at")) == want_at)):
                row = r
                break
        if row is None:
            raise ReplyError(404, "message not found")
        if row.get("from") != "jason":
            raise ReplyError(403, "only your own messages can be sent now")
        at = str(row.get("at") or "")
        status_rows = _chat_status.read_status_rows(cfg.status_dir)
        if at in _chat_status.read_message_ats(status_rows):
            raise ReplyError(409, "already delivered")
        surface = _chat_surface_for(cfg, at)
        if surface is None or _chat_claim.claimed_as(cfg.surface_dir, at):
            raise ReplyError(409, "already delivered")
        req = {
            "message_at": at,
            "surface": surface.name,
            "text": _with_note(str(row.get("text") or ""), _secret_note(cfg, str(row.get("text") or ""), [])),
            "requested_at": now_iso(),
        }
        dest = _chat_claim.inject_request_path(cfg.surface_dir, at)
        tmp = cfg.surface_dir / f".tmp-inject-{os.getpid()}-{time.time_ns()}"
        tmp.write_text(json.dumps(req))
        os.replace(tmp, dest)
    return {"ok": True, "requested": True}


# A mis-tap taken back or changed within this time never reaches Alice.
REACTION_TURN_DELAY_S = 5.0
# After a restart, reactions this recent still get the turn they were due.
REACTION_TURN_RESUME_S = 600.0


def _reaction_key(at: str, reacted_at: str) -> str:
    """``message_at`` of a reaction's surface: its own claim, no chat row's."""
    return f"{at}#reacted-{reacted_at}"


def _reaction_turn_later(cfg: Config, at: str) -> None:
    t = threading.Timer(REACTION_TURN_DELAY_S, start_reaction_turn, (cfg, at))
    t.daemon = True
    t.start()


def start_reaction_turn(cfg: Config, at: str) -> bool:
    """Write the chat surface for Jason's reaction on the message ``at``, if
    it still stands, asks for a turn and hasn't had it."""
    with cfg.lock:
        history = read_chat(cfg, limit=0)
        index = next((i for i, m in enumerate(history)
                      if m.get("at") == at and m.get("from") == "alice"), None)
        emoji = reaction_starts_turn(history, index, "jason") if index is not None else None
        if emoji is None:
            return False
        reacted_at = reaction_of(history[index], "jason")[1]
        age = time.time() - (_chat_ts(reacted_at) or 0)
        if age < REACTION_TURN_DELAY_S - 1.5:
            return False  # changed just now: its own timer is running (one-second stamps)
        done = reaction_turns_started(cfg.chat_reactions_log)
        if (at, reacted_at) in done:
            return False
        tail = "\n".join(
            [f"  {m.get('from')}: {m.get('text')}" for m in history[-CHAT_SURFACE_TAIL:]]
        )
        _drop_chat_surface(cfg, f"""---
priority: action
type: status-chat
reply_expected: true
created: {time.strftime("%Y-%m-%d")}
source: status-site
page: chat
message_at: {_reaction_key(at, reacted_at)}
---

# {_owner.name()} reacted {emoji} to one of your messages on the Chat tab

{REACTION_TURN_MEANING[emoji]}

{_owner.named("Your message he reacted to")}, sent {at}:
  alice: {history[index].get("text") or "(no text: attachment only)"}

Recent chat (for context, the last {CHAT_SURFACE_TAIL} lines):
{tail}

---
{CHAT_SPEAKING_FOOTER.format(url=cfg.page_url("chat"))}
""")
        mark_reaction_turn(cfg.chat_reactions_log, at=at, emoji=emoji, who="jason",
                           reacted_at=reacted_at)
    return True


def resume_reaction_turns(cfg: Config) -> None:
    """At start-up: the turns a restart cut off during the wait."""
    for m in read_chat(cfg, limit=0):
        got = reaction_of(m, "jason") if m.get("from") == "alice" else None
        if got and time.time() - (_chat_ts(got[1]) or 0) < REACTION_TURN_RESUME_S:
            _reaction_turn_later(cfg, m["at"])


def handle_chat_react(cfg: Config, d: dict) -> dict:
    """Set or take off Jason's emoji reaction on a chat message (issue #668).

    Body: ``{key, at, emoji, action: "add"|"remove"}``. Appends an event to
    the ``.chat-reactions.jsonl`` sidecar (``.chat.jsonl`` is untouched);
    a no-op add/remove appends nothing. A reaction that asks for a turn gets
    it after :data:`REACTION_TURN_DELAY_S`; taken back or changed while that
    turn still waits, it is withdrawn. Returns the message's resulting
    ``reactions``. The SSE broadcaster re-reads the log every tick, so
    there is no cache to invalidate.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    _refuse_thread(d)
    at = d.get("at")
    emoji = d.get("emoji")
    action = d.get("action", "add")
    if not isinstance(at, str) or not at or len(at) > MAX_MSG_AT:
        raise ReplyError(400, "bad at")
    if not valid_emoji(emoji):
        raise ReplyError(400, "bad emoji")
    if action not in ("add", "remove"):
        raise ReplyError(400, "bad action")
    with cfg.lock:
        rows = [m for m in read_chat(cfg, limit=0) if m.get("at") == at]
        if not rows:
            raise ReplyError(404, "no such message")
        before = reaction_of(rows[0], "jason")
        reactions = record_reaction(
            cfg.chat_reactions_log, at=at, emoji=emoji, who="jason", action=action, now=now_iso()
        )
        now = reaction_of({"reactions": reactions}, "jason")
        if before and (not now or now[0] != before[0]):
            key = _reaction_key(at, before[1])
            surface = _chat_surface_for(cfg, key)
            if surface and _chat_claim.claim(cfg.surface_dir, key, _chat_claim.CANCELLED):
                _archive_taken_back(cfg, surface, "Jason took the reaction back or changed it")
    if now and now != before and now[0] in REACTION_TURN_MEANING:
        _reaction_turn_later(cfg, at)
    return {"ok": True, "reactions": reactions}


def render_surface(
    cfg: Config,
    *,
    item: str,
    tid: str,
    page: str,
    text: str,
    prior: list[dict],
    files: list[dict],
    effort: str | None = None,
) -> str:
    slug = slugify(item, 40) or "item"
    history = "\n".join(f"  {m.get('from')}: {m.get('text')}" for m in prior)
    attached = attachment_lines(files)
    # Slice-effort: when Jason has picked an explicit effort level for
    # this item, prepend an ``effort=<level>`` header line as the very
    # first body line so Alice sees it before any other content. Her
    # own internal guess is suppressed when this line is present
    # (precedence rule: Jason > Alice). We omit the line entirely when
    # effort is unset so absence stays unambiguous.
    effort_line = f"effort={effort}\n\n" if effort else ""
    return f"""---
priority: action
type: status-reply
reply_expected: true
created: {time.strftime("%Y-%m-%d")}
detail: status-reply-{slug}
source: status-site
page: {page}
thread: {tid}
---

{effort_line}# Jason replied on the status page

Item: {item}
Thread: {tid}

Earlier in this thread (this item's conversation only):
{history or "  (none: this is the first message)"}

His new message:
{text or "(no text: attachment only)"}

Attachments (Read them; stored privately, not served):
{attached or "  none"}

---
{SPEAKING_FOOTER.format(url=cfg.page_url(), tid=tid)}
"""


def handle_reply(cfg: Config, d: dict) -> dict:
    """Validate + persist one reply. Raises ReplyError on client errors."""
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    item = str(d.get("item", "")).strip()[:MAX_ITEM]
    tid = thread_id(d.get("thread"), item)
    net = _secret_net.enabled(cfg.settings_dir)
    text = str(d.get("text", "")).strip()
    text = (_secret_net.clean(text) if net else text)[:MAX_TEXT]
    page = (
        re.sub(r"[^a-z0-9-]", "", str(d.get("page", "index")).lower())[:40] or "index"
    )

    raw_files = d.get("files") or []
    if not text and not raw_files:
        raise ReplyError(400, "empty reply")

    with cfg.lock:
        files = ingest_attachments(cfg, raw_files, tid)
        secret_note = _secret_note(cfg, text, files) if net else ""

        prior = read_threads(cfg).get(tid, [])[-12:]
        append_thread(
            cfg,
            tid,
            {
                "from": "jason",
                "at": now_iso(),
                "text": text,
                "files": [x["name"] for x in files],
            },
        )

        # Slice-effort: thread id is derived from the UI slug (see
        # ``thread_id``) and is exactly what ``/api/effort`` keys on,
        # so a direct lookup here attaches Jason's pick to the surface.
        effort_level = read_woy_effort(cfg.status_dir).get(tid)
        doc = render_surface(
            cfg,
            item=item,
            tid=tid,
            page=page,
            text=_with_note(text, secret_note),
            prior=prior,
            files=files,
            effort=effort_level,
        )
        cfg.surface_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{time.strftime('%Y-%m-%dT%H-%M-%S')}-status-reply-{slugify(item, 40) or 'item'}.md"
        tmp = cfg.surface_dir / f".tmp-reply-{os.getpid()}-{time.time_ns()}"
        tmp.write_text(doc)
        dest = cfg.surface_dir / fname
        n = 1
        while dest.exists():
            n += 1
            dest = cfg.surface_dir / fname.replace(".md", f"-{n}.md")
        os.rename(tmp, dest)

        with open(cfg.reply_log, "a") as f:
            f.write(
                json.dumps(
                    {
                        "at": now_iso(),
                        "page": page,
                        "item": item,
                        "thread": tid,
                        "text": text,
                    }
                )
                + "\n"
            )
    return {"ok": True, "thread": tid}


# ---------------------------------------------------------------- thinking queue
#
# ``/index.md`` gets a live ``## Thinking queue`` block spliced in between
# sentinel markers. The data is a cache file (``.thinking-queue.json``) written
# every ~60s by ``alice_forge.thinking_queue_poller`` (where ``gh`` is
# authenticated); this server stays stdlib-only and never talks to GitHub.

THINKING_QUEUE_START = "<!-- thinking-queue:start -->"
THINKING_QUEUE_END = "<!-- thinking-queue:end -->"
THINKING_QUEUE_CACHE = ".thinking-queue.json"
THINKING_QUEUE_REPO = _unless_unset(_primary_repo, "")
THINKING_QUEUE_CAP = 15
# Cache older than this is treated as unavailable (poller cadence is ~60s).
THINKING_QUEUE_STALE_SECONDS = 600
# (label, heading) in display order.
THINKING_QUEUE_PHASES = (
    ("sm:designing", "Designing"),
    ("sm:needs_study", "Needs study"),
    ("sm:design_review", "Design review"),
    ("sm:designed", "Designed"),
    ("sm:compacting", "Compacting"),
    ("sm:blocked", "Blocked"),
)


def read_thinking_queue(status_dir: Path) -> dict | None:
    """Load the poller's cache; ``None`` when missing or corrupt."""
    path = status_dir / THINKING_QUEUE_CACHE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        synced_at = float(data["synced_at"])
        items = data["items"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(items, list):
        return None
    return {
        "synced_at": synced_at,
        "items": [i for i in items if isinstance(i, dict) and "number" in i],
    }


def _format_age(updated_at: object, now: float) -> str:
    try:
        ts = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return "?"
    secs = max(0, int(now - ts))
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _thinking_phase(item: dict) -> int | None:
    labels = {
        (lb.get("name") if isinstance(lb, dict) else lb) for lb in item.get("labels") or []
    }
    for idx, (label, _) in enumerate(THINKING_QUEUE_PHASES):
        if label in labels:
            return idx
    return None


def render_thinking_queue(cache: dict | None, now: float | None = None) -> str:
    """Render the ``## Thinking queue`` block (without sentinel markers)."""
    now = time.time() if now is None else now
    lines = ["## Thinking queue", ""]
    if cache is None:
        lines.append("*Queue unavailable — no sync from GitHub yet.*")
        return "\n".join(lines) + "\n"
    synced_at = cache["synced_at"]
    if now - synced_at > THINKING_QUEUE_STALE_SECONDS:
        synced = datetime.fromtimestamp(synced_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"*Queue unavailable — last synced {synced}.*")
        return "\n".join(lines) + "\n"

    buckets: dict[int, list[dict]] = {}
    for item in cache["items"]:
        phase = _thinking_phase(item)
        if phase is not None:
            buckets.setdefault(phase, []).append(item)
    if not buckets:
        lines.append("*Nothing in the thinking queue.*")
        return "\n".join(lines) + "\n"

    shown = 0
    total = sum(len(v) for v in buckets.values())
    for idx, (_, heading) in enumerate(THINKING_QUEUE_PHASES):
        entries = sorted(buckets.get(idx, []), key=lambda i: int(i["number"]))
        entries = entries[: max(0, THINKING_QUEUE_CAP - shown)]
        if not entries:
            continue
        lines.append(f"**{heading}**")
        for item in entries:
            num = int(item["number"])
            title = " ".join(str(item.get("title", "")).split())
            age = _format_age(item.get("updatedAt"), now)
            lines.append(
                f"- [#{num}](https://github.com/{THINKING_QUEUE_REPO}/issues/{num})"
                f" {title} — {heading.lower()} · {age}"
            )
        shown += len(entries)
        lines.append("")
    if total > shown:
        lines.append(
            f"[{total - shown} more…](https://github.com/{THINKING_QUEUE_REPO}/issues"
            "?q=is%3Aissue+is%3Aopen+label%3Asm%3Adesigning)"
        )
    return "\n".join(lines).rstrip("\n") + "\n"


def thinking_queue_rows(cache: dict | None, now: float | None = None) -> dict:
    """Typed twin of :func:`render_thinking_queue` for the Overview aside.

    ``{"available": bool, "rows": [...], "total": int}``. Rows follow the
    phase order then issue number and carry the same cap as the markdown.
    """
    now = time.time() if now is None else now
    if cache is None or now - cache["synced_at"] > THINKING_QUEUE_STALE_SECONDS:
        return {"available": False, "rows": [], "total": 0}
    buckets: dict[int, list[dict]] = {}
    for item in cache["items"]:
        phase = _thinking_phase(item)
        if phase is not None:
            buckets.setdefault(phase, []).append(item)
    rows: list[dict] = []
    total = sum(len(v) for v in buckets.values())
    for idx, (_, heading) in enumerate(THINKING_QUEUE_PHASES):
        for item in sorted(buckets.get(idx, []), key=lambda i: int(i["number"])):
            if len(rows) >= THINKING_QUEUE_CAP:
                break
            num = int(item["number"])
            rows.append(
                {
                    "phase": heading,
                    "number": num,
                    "title": " ".join(str(item.get("title", "")).split()),
                    "link": f"https://github.com/{THINKING_QUEUE_REPO}/issues/{num}",
                    "age": _format_age(item.get("updatedAt"), now),
                }
            )
    return {"available": True, "rows": rows, "total": total}


def splice_thinking_queue(text: str, block: str) -> str:
    """Replace the region between the sentinels, or append the block once."""
    region = f"{THINKING_QUEUE_START}\n{block}{THINKING_QUEUE_END}"
    start = text.find(THINKING_QUEUE_START)
    end = text.find(THINKING_QUEUE_END, start + len(THINKING_QUEUE_START)) if start != -1 else -1
    if start != -1 and end != -1:
        return text[:start] + region + text[end + len(THINKING_QUEUE_END) :]
    sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + region + "\n"


def render_index_md(status_dir: Path, now: float | None = None) -> tuple[str, float] | None:
    """``index.md`` with the live thinking queue; ``None`` if the file is missing."""
    path = status_dir / "index.md"
    try:
        text = path.read_text(encoding="utf-8")
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cache = read_thinking_queue(status_dir)
    try:
        mtime = max(mtime, (status_dir / THINKING_QUEUE_CACHE).stat().st_mtime)
    except OSError:
        pass
    return splice_thinking_queue(text, render_thinking_queue(cache, now)), mtime


# ---------------------------------------------------------------- bugs render
#
# ``/bugs.md`` is rendered on-the-fly from every ``bug-<N>.md`` detail file in
# STATUS_DIR. The server owns the Open / Fixed / Won't fix buckets — Jason
# updates a bug's state by editing the detail file's frontmatter ``status:``
# field, nothing else. See the matching intercept in ``Handler._get``.

BUG_FILE_RE = re.compile(r"^bug-(\d+)\.md$")
# Buckets rendered on ``/bugs.md``. ``in-progress`` lands between
# Open and Fixed so Jason can see dispatcher activity at a glance;
# ``dispatch-failed`` goes after Won't fix with a visual warning so
# it stands out as "needs triage, dispatcher gave up".
BUG_STATUSES = ("open", "waiting-on-review", "in-progress", "fixed", "wontfix", "dispatch-failed")
# Heading-prefix stripper for the title fallback: ``# bug-N — real title``
# becomes ``real title`` so the rendered line isn't ``bug-N — bug-N — ...``.
BUG_HEADING_PREFIX_RE = re.compile(r"^bug-\d+\s*[-–—]\s*", re.I)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse the leading ``---\\n...\\n---\\n`` block.

    Returns (frontmatter_dict, body). If no frontmatter is present, returns
    an empty dict and the original text. Values are read as plain strings;
    matching surrounding single or double quotes are stripped. Lines without
    a colon or starting with ``#`` are ignored.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    front = text[4:end]
    body = text[end + len("\n---\n") :]
    data: dict[str, str] = {}
    for line in front.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        data[key] = value
    return data, body


def _render_frontmatter(fm: dict[str, str], body: str) -> str:
    """Round-trip helper for :func:`parse_frontmatter`.

    Writes each ``(key, value)`` pair back as ``key: value`` lines
    between ``---`` fences, followed by the body verbatim. Key order
    is iteration order of ``fm`` (dict preserves insertion order on
    3.7+). Values are written raw (no quoting); callers that need
    quoted or complex values should serialize them into the string
    before passing in. Plain scalar values round-trip cleanly: parse →
    mutate → render → parse again yields an equivalent dict.
    """
    lines = [f"{k}: {v}" for k, v in fm.items()]
    return "---\n" + "\n".join(lines) + "\n---\n" + body


def parse_depends_on(value: str) -> list[str]:
    """``depends_on: [a, b]`` / ``a, b`` frontmatter value -> deduped safe slugs."""
    out: list[str] = []
    for raw in (value or "").strip().strip("[]").split(","):
        s = safe_slug(raw.strip().strip("'\""))
        if s and s not in out:
            out.append(s)
    return out


def read_item_state(status_dir: Path) -> dict[str, dict]:
    """Slim ``{slug: {checked, depends_on}}`` view of ``.item-state.json`` (tombstones dropped)."""
    try:
        d = json.loads((status_dir / STATE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    items = d.get("items") if isinstance(d, dict) else None
    if not isinstance(items, dict):
        return {}
    return {
        slug: {"checked": it.get("checked"), "depends_on": it.get("depends_on") or []}
        for slug, it in items.items()
        if isinstance(it, dict) and not it.get("gone")
    }


def _bug_summary_fallback(reported_at: str) -> str:
    """Fallback summary line built from ``reported_at`` when missing."""
    if not reported_at:
        return ""
    try:
        dt = datetime.fromisoformat(reported_at.replace("Z", "+00:00"))
    except ValueError:
        return f"reported {reported_at}"
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return f"reported {dt.strftime('%Y-%m-%d %H:%M UTC')}"


def _bug_title_from_heading(body: str, report_id: int) -> str:
    """Extract the first ``# `` heading from a bug detail body.

    Strips a leading ``bug-<N> —`` (or ``-``, ``–``) prefix so the rendered
    index line doesn't double up on the bug number.
    """
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("# "):
            title = line[2:].strip()
            title = BUG_HEADING_PREFIX_RE.sub("", title, count=1)
            if title:
                return title
            break
    return f"bug-{report_id}"


def collect_bugs(status_dir: Path) -> tuple[dict[str, list[dict]], float]:
    """Scan ``bug-<N>.md`` files, bucket by status.

    Returns ``(buckets, max_mtime)``. ``buckets`` keys are ``open`` /
    ``fixed`` / ``wontfix`` (every key always present, possibly empty).
    Each bucket is a list of ``{"report_id": int, "title": str, "summary":
    str}`` dicts ordered newest-first by ``report_id``. ``max_mtime`` is
    the newest mtime among contributing files, or ``0.0`` if there are none.
    """
    buckets: dict[str, list[dict]] = {s: [] for s in BUG_STATUSES}
    max_mtime = 0.0
    if not status_dir.is_dir():
        return buckets, max_mtime
    for p in sorted(status_dir.glob("bug-*.md")):
        m = BUG_FILE_RE.fullmatch(p.name)
        if not m:
            continue
        try:
            text = p.read_text(errors="replace")
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime > max_mtime:
            max_mtime = st.st_mtime
        fm, body = parse_frontmatter(text)
        try:
            report_id = int(fm.get("report_id") or m.group(1))
        except (TypeError, ValueError):
            report_id = int(m.group(1))
        status = (fm.get("status") or "").strip().lower()
        if status not in buckets:
            status = "open"
        title = (fm.get("title") or "").strip()
        if not title:
            title = _bug_title_from_heading(body, report_id)
        summary = (fm.get("summary") or "").strip()
        if not summary:
            summary = _bug_summary_fallback(fm.get("reported_at", ""))
        pr_url = (fm.get("pr_url") or "").strip()
        # Pricing fields (written by alice_bug_fix_dispatcher). Values
        # are string floats like ``0.4231``; absence means "not priced
        # yet", and ``_format_pricing_segment`` renders nothing for
        # those bugs so the Bugs page reads clean before the first
        # dispatched tick.
        estimate_usd = (fm.get("estimate_usd") or "").strip()
        actual_usd = (fm.get("actual_usd") or "").strip()
        buckets[status].append(
            {
                "report_id": report_id,
                "title": title,
                "summary": summary,
                "pr_url": pr_url,
                "reported_at": (fm.get("reported_at") or "").strip(),
                "severity": (fm.get("severity") or fm.get("priority") or "").strip(),
                "updated_ts": st.st_mtime,
                "estimate_usd": estimate_usd,
                "actual_usd": actual_usd,
                "approved_at": (fm.get("approved_at") or "").strip(),
                "depends_on": parse_depends_on(fm.get("depends_on", "")),
            }
        )
    # Promote in-progress bugs that already have a draft PR into the
    # dedicated ``waiting-on-review`` bucket. Jason wanted bug-reviews
    # to live on the Bugs pane itself (not the Overview's Ready for
    # Review section): a draft PR is the hand-off from worker back to
    # him, so it deserves its own heading above the still-cooking
    # workers.
    #
    # Once Jason clicks Approve, ``handle_bug_action`` stamps
    # ``approved_at`` into the bug's frontmatter — from that moment on
    # the tile stays in ``in-progress`` (with a Chat steering button)
    # instead of flipping back to ``waiting-on-review`` on the next
    # ``collect_bugs`` pass. The tile only leaves ``in-progress`` once
    # Speaking rewrites ``status:`` to ``fixed`` / ``wontfix`` /
    # ``dispatch-failed`` after acting on GitHub.
    ready = []
    cooking = []
    for b in buckets["in-progress"]:
        is_pending_review = b.get("pr_url") and not b.get("approved_at")
        (ready if is_pending_review else cooking).append(b)
    buckets["waiting-on-review"] = ready
    buckets["in-progress"] = cooking
    for key in buckets:
        buckets[key].sort(key=lambda b: b["report_id"], reverse=True)
    return buckets, max_mtime


def render_bugs_md(status_dir: Path) -> tuple[str, float]:
    """Build the full ``/bugs.md`` body + newest contributing-file mtime."""
    buckets, max_mtime = collect_bugs(status_dir)
    parts = [
        "# In-game bug reports\n",
        "Every /bug report that reaches me from the game, grouped by status.\n",
    ]
    # Section order: Open → In progress → Fixed → Won't fix →
    # Dispatch failed (needs triage). ``prefix`` is prepended to the
    # bug title so Dispatch-failed items are visually distinct (⚠).
    sections = (
        ("Open", "open", "[ ]", ""),
        ("Waiting on review", "waiting-on-review", "[ ]", ""),
        ("In progress", "in-progress", "[ ]", ""),
        ("Fixed", "fixed", "[x]", ""),
        ("Won't fix", "wontfix", "[x]", ""),
        ("Dispatch failed (needs triage)", "dispatch-failed", "[ ]", "⚠ "),
    )
    for heading, key, box, prefix in sections:
        parts.append(f"## {heading}\n")
        items = buckets[key]
        if not items:
            parts.append("*(none yet)*\n")
            continue
        lines = []
        for b in items:
            line = f"- {box} **{prefix}bug-{b['report_id']} — {b['title']}**"
            # Build the italic summary tail: summary → [draft PR] →
            # pricing segment, joined by ``" — "``. We stitch into one
            # single italic block (``*...*``) so Jason sees one line
            # of context per bug, not a wall of separate italics.
            summary_bits: list[str] = []
            if b["summary"]:
                summary_bits.append(b["summary"])
            pr_url = b.get("pr_url", "")
            if key == "waiting-on-review" and pr_url:
                summary_bits.append(f"[review it](?p=review-bug-{b['report_id']})")
            elif key == "in-progress" and pr_url:
                summary_bits.append(f"[draft PR]({pr_url})")
            pricing_segment = _format_pricing_segment(
                b.get("estimate_usd", ""), b.get("actual_usd", "")
            )
            if pricing_segment:
                summary_bits.append(pricing_segment)
            if summary_bits:
                line += ": *" + " — ".join(summary_bits) + "*"
            if b.get("depends_on"):
                line += f" <!--deps: {', '.join(b['depends_on'])}-->"
            lines.append(line)
        parts.append("\n".join(lines) + "\n")

    # Pipeline P&L — appended at the end of the page body as a single
    # bolded line. Omitted entirely when nothing has been priced yet
    # so an all-empty bug list stays as clean as it was before.
    totals = _sum_pricing(buckets)
    if totals["estimate"] > 0 or totals["actual"] > 0:
        delta = totals["actual"] - totals["estimate"]
        parts.append(
            f"**Pipeline P&L (session):** total_estimate: {_format_usd_local(totals['estimate'])}, "
            f"total_actual: {_format_usd_local(totals['actual'])}, "
            f"delta: {_format_usd_local(delta)}\n"
        )
    return "\n".join(parts), max_mtime


# ---------------------------------------------------------------- Alice's queue
#
# Live render of unresolved surfaces in ``inner/surface/*.md``. Scanned at
# request time from the bind-mounted directory; splices into ``index.md``
# between sentinel markers so Overview shows what's pending my attention. See
# docs/designs/status-site.md and the design note under
# ``cortex-memory/designs/2026-11-05-issue621-alice-queue-live-render.md``.

# Cap of lines rendered in the Overview section. Overflow collapses into
# a single "+N more" line linking the full JSON list. Env override (rarely
# useful, but keeps the knob accessible) via ``ALICE_QUEUE_MAX``.
QUEUE_CAP = 10

# Surface filename prefix: ``YYYY-mm-ddTHH-MM-SS-<slug>.md``. Writers
# (handle_chat / handle_reply / gh-watcher) all agree on this shape.
SURFACE_NAME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-(.+)\.md$"
)

# Markdown metacharacters escaped in user-derived slugs before they land
# in the rendered body. Covers the set that can actually damage the
# render (bold/italic/links/code); whitespace is intentionally untouched.
_MD_META_RE = re.compile(r"([\\*_\[\]()`])")

# Parses ``github-<owner>-<repo>-issue<N>`` out of a filename slug or
# ``detail:`` field (stage-b-unclassified gh-watcher notes). Owner/repo
# charset matches GitHub's; the full match is anchored on word boundaries
# so it won't eat trailing suffixes.
GITHUB_ISSUE_RE = re.compile(
    r"github-([A-Za-z0-9._-]+?)-([A-Za-z0-9._-]+?)-issue(\d+)"
)


def _queue_cap() -> int:
    """QUEUE_CAP, overridable at request time via ``ALICE_QUEUE_MAX``."""
    raw = os.environ.get("ALICE_QUEUE_MAX", "").strip()
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return QUEUE_CAP


def _md_escape(text: str) -> str:
    """Backslash-escape markdown metacharacters in ``text``.

    Applied to user-derived slugs (reply item slugs, stage-b note names)
    before they are rendered inline so ``*`` / ``[`` / etc. can't break
    the surrounding bold/link syntax.
    """
    return _MD_META_RE.sub(r"\\\1", text)


def format_age(seconds: float) -> str:
    """Human age: ``45s`` / ``12m`` / ``3h 4m`` / ``2d 5h``.

    Omits the zero sub-unit on the ``h`` / ``d`` forms so a clean 3-hour
    item reads ``3h`` instead of ``3h 0m``. Negative inputs (clock skew)
    are clamped to zero.
    """
    s = int(max(0.0, seconds))
    if s < 60:
        return f"{s}s"
    m, _ = divmod(s, 60)
    if m < 60:
        return f"{m}m"
    h, rem_m = divmod(m, 60)
    if h < 24:
        return f"{h}h {rem_m}m" if rem_m else f"{h}h"
    d, rem_h = divmod(h, 24)
    return f"{d}d {rem_h}h" if rem_h else f"{d}d"


def scan_surfaces(surface_dir: Path) -> list[dict]:
    """Scan flat ``*.md`` surfaces under ``surface_dir`` (oldest first).

    Resolved surfaces live under ``.handled/<date>/`` and are naturally
    excluded by the flat glob; in-flight ``.tmp-*`` writers and
    ``.gitkeep`` are dotfiles the glob also skips.

    Returns a list of dicts with: ``slug`` (filename stem minus timestamp
    prefix), ``type`` / ``source`` / ``page`` / ``thread`` / ``detail``
    (from frontmatter, empty string when absent), ``created`` (ISO local,
    second precision), ``created_epoch`` (float; used for sort + age
    math), ``path`` (Path), ``mtime`` (float).

    Per-file errors (unreadable file, parse failure) are skipped silently
    so one bad surface can't 500 the whole scan.
    """
    out: list[dict] = []
    if not surface_dir.is_dir():
        return out
    for p in surface_dir.glob("*.md"):
        # Belt-and-suspenders dotfile skip: ``Path.glob`` matched hidden
        # names on Python 3.14 even for patterns that start with ``*``,
        # so ``.tmp-reply-….md`` writers in flight would otherwise sneak
        # in. ``.handled/`` is still excluded by ``glob`` because it's a
        # directory, not a file match.
        if p.name.startswith("."):
            continue
        try:
            st = p.stat()
            text = p.read_text(errors="replace")
        except OSError:
            continue
        m = SURFACE_NAME_RE.match(p.name)
        if m:
            try:
                dt = datetime.strptime(m.group(1), "%Y-%m-%dT%H-%M-%S")
            except ValueError:
                dt = datetime.fromtimestamp(st.st_mtime)
            slug = m.group(2)
        else:
            dt = datetime.fromtimestamp(st.st_mtime)
            slug = p.stem
        try:
            fm, body = parse_frontmatter(text)
        except Exception:
            fm, body = {}, ""
        stype = (fm.get("type") or "").strip()
        out.append(
            {
                "slug": slug,
                "type": stype,
                "message_at": (fm.get("message_at") or "").strip(),
                "preview": (
                    _chat_page.chat_preview(body) if stype == "status-chat" else ""
                ),
                "source": (fm.get("source") or "").strip(),
                "page": (fm.get("page") or "").strip(),
                "thread": (fm.get("thread") or "").strip(),
                "detail": (fm.get("detail") or "").strip(),
                "created": dt.isoformat(timespec="seconds"),
                "created_epoch": dt.timestamp(),
                "path": p,
                "mtime": st.st_mtime,
            }
        )
    out.sort(key=lambda it: it["created_epoch"])
    return out


def _chat_link(item: dict) -> str:
    """``?p=chat#msg-<at>`` when the surface knows its message, else ``?p=chat``."""
    at = item.get("message_at", "")
    return f"?p=chat#msg-{at}" if at else "?p=chat"


def _surface_link_url(item: dict) -> str:
    """Bare URL for the surface's source, or ``""`` when nothing fits.

    Precedence: ``status-reply`` + non-empty ``page`` → page query;
    ``status-chat`` → chat query; otherwise look for a
    ``github-<owner>-<repo>-issue<N>`` marker in the filename slug or
    ``detail:`` field.
    """
    t = item.get("type", "")
    if t == "status-reply":
        page = item.get("page", "")
        if page:
            return f"?p={page}"
    elif t == "status-chat":
        return _chat_link(item)
    for src in (item.get("slug", ""), item.get("detail", "")):
        if not src:
            continue
        m = GITHUB_ISSUE_RE.search(src)
        if m:
            owner, repo, n = m.group(1), m.group(2), m.group(3)
            return f"https://github.com/{owner}/{repo}/issues/{n}"
    return ""


def _surface_link_md(item: dict) -> str:
    """Markdown link for the surface, or ``""`` when there is none."""
    t = item.get("type", "")
    if t == "status-reply":
        page = item.get("page", "")
        if page:
            return f"[{page}](?p={page})"
    elif t == "status-chat":
        return f"[open chat]({_chat_link(item)})"
    for src in (item.get("slug", ""), item.get("detail", "")):
        if not src:
            continue
        m = GITHUB_ISSUE_RE.search(src)
        if m:
            owner, repo, n = m.group(1), m.group(2), m.group(3)
            return f"[issue #{n}](https://github.com/{owner}/{repo}/issues/{n})"
    return ""


def _surface_label(item: dict) -> str:
    """Section label: ``chat`` / ``reply: <slug>`` / ``<type>``.

    Slugs are markdown-escaped before being spliced into the bold span.
    """
    t = item.get("type") or "unknown"
    if t == "status-chat":
        return "chat"
    if t == "status-reply":
        detail = item.get("detail", "")
        slug = detail
        if slug.startswith("status-reply-"):
            slug = slug[len("status-reply-") :]
        if not slug:
            slug = item.get("slug", "")
        return f"reply: {_md_escape(slug)}"
    return _md_escape(t)


def render_alice_queue(
    items: list[dict],
    *,
    now: float | None = None,
    cap: int | None = None,
) -> str:
    """Render the Alice's queue region body (no heading).

    Returns the italic description + bulleted list — or the one-line
    empty state when there are no items. The caller handles the
    surrounding ``## Alice's queue`` heading and the sentinel markers.
    """
    if cap is None:
        cap = _queue_cap()
    if now is None:
        now = time.time()
    if not items:
        return "*(queue clear)*"
    description = (
        "*What's pending my attention. Live from `inner/surface/` — "
        "cleared when I handle it.*"
    )
    lines: list[str] = []
    shown = items[:cap]
    for it in shown:
        age = format_age(now - float(it["created_epoch"]))
        label = _surface_label(it)
        link = _surface_link_md(it)
        line = f"- {age} — **{label}**"
        if link:
            line += f" {link}"
        if it.get("preview"):
            line += f" — “{_md_escape(it['preview'])}”"
        lines.append(line)
    overflow = len(items) - len(shown)
    if overflow > 0:
        lines.append(f"- +{overflow} more — [full list](/api/surfaces)")
    return description + "\n\n" + "\n".join(lines)


SpliceSection = tuple  # (start_marker, end_marker, renderer, fallback_builder?)


def _splice_sections(body: str, sections: Iterable[SpliceSection]) -> str:
    """Splice rendered regions into ``body`` between sentinel markers.

    Each section is a tuple of ``(start_marker, end_marker, renderer)``
    with an optional fourth element ``fallback_builder(rendered: str) ->
    str`` used when the markers aren't present in the body (append-case
    composition so the deploy doesn't break before the one-time marker
    insertion lands in the mind repo).

    When both markers are present in the body, the text strictly between
    the marker lines (exclusive of the marker lines themselves) is
    replaced with ``renderer()``. The markers stay intact so the splice
    is idempotent across calls. If the markers are missing and a
    ``fallback_builder`` is given, its output is appended to the body;
    without a fallback, the renderer is skipped.

    Shape is iterable-of-tuples (not a single tuple) specifically so
    #613's Thinking queue can plug in a second entry without touching
    this helper.
    """
    out = body
    for section in sections:
        start = section[0]
        end = section[1]
        renderer = section[2]
        fallback_builder: Callable[[str], str] | None = (
            section[3] if len(section) > 3 else None
        )
        s = out.find(start)
        e = out.find(end)
        rendered = renderer()
        if s != -1 and e != -1 and e > s:
            # Keep the marker lines themselves; replace between them.
            start_eol = out.find("\n", s)
            if start_eol == -1:
                # Marker is the last thing in the body — unusual, but
                # degrade gracefully by inserting after the marker text.
                start_eol = s + len(start) - 1
            end_bol = out.rfind("\n", 0, e) + 1
            out = out[: start_eol + 1] + rendered + "\n" + out[end_bol:]
        elif fallback_builder is not None:
            tail = fallback_builder(rendered)
            out = out.rstrip("\n") + "\n" + tail.lstrip("\n")
            if not out.endswith("\n"):
                out += "\n"
    return out


ALICE_QUEUE_START = "<!-- alice-queue:start -->"
ALICE_QUEUE_END = "<!-- alice-queue:end -->"

RUNNING_NOW_START = "<!-- running-now:start -->"
RUNNING_NOW_END = "<!-- running-now:end -->"

READY_FOR_REVIEW_START = "<!-- ready-for-review:start -->"
READY_FOR_REVIEW_END = "<!-- ready-for-review:end -->"

WAITING_ON_YOU_START = "<!-- waiting-on-you:start -->"
WAITING_ON_YOU_END = "<!-- waiting-on-you:end -->"

DONE_TODAY_START = "<!-- done-today:start -->"
DONE_TODAY_END = "<!-- done-today:end -->"

KNOWN_ISSUES_START = "<!-- known-issues:start -->"
KNOWN_ISSUES_END = "<!-- known-issues:end -->"

MODERN_MUD_SWARM_START = "<!-- modern-mud-swarm:start -->"
MODERN_MUD_SWARM_END = "<!-- modern-mud-swarm:end -->"

TRACKED_TASKS_START = "<!-- tracked-tasks:start -->"
TRACKED_TASKS_END = "<!-- tracked-tasks:end -->"


def _agent_name() -> str:
    """Resolve the agent's name from ``mind/personae.yml``.

    Kept out of module scope + a no-literal implementation on purpose:
    ``tests/test_no_hardcoded_personae_literals.py`` forbids the
    string ``"Alice"`` appearing as a literal in ``src/`` outside its
    small allowlist. Reading the name from the config lets the heading
    ("Alice's queue") stay live without hardcoding it here.

    Fall back to the placeholder personae on any failure (missing
    file, YAML/import error, malformed data) so the fallback-append
    path still produces a reasonable heading when the mind isn't yet
    bootstrapped.
    """
    try:
        from core.config.personae import load as _load, placeholder
    except ImportError:
        return "the agent"
    mind = Path(os.environ.get("ALICE_MIND", os.path.expanduser("~/alice-mind")))
    try:
        return _load(mind).agent.name
    except Exception:  # noqa: BLE001  — any failure → placeholder
        try:
            return placeholder().agent.name
        except Exception:  # noqa: BLE001
            return "the agent"


def _alice_queue_fallback(rendered: str) -> str:
    """Appended-section shape when the index.md markers are missing.

    Includes the heading + markers so the fallback is a complete
    self-contained section (the deploy stays readable while the mind
    repo edit catches up). The heading text is derived from
    :func:`_agent_name` — see that function's docstring for why.
    """
    heading = f"\n## {_agent_name()}'s queue\n"
    return (
        f"{heading}"
        f"{ALICE_QUEUE_START}\n{rendered}\n{ALICE_QUEUE_END}\n"
    )


def _running_now_fallback(rendered: str) -> str:
    return (
        "\n## Running now\n"
        f"{RUNNING_NOW_START}\n{rendered}\n{RUNNING_NOW_END}\n"
    )


def _ready_for_review_fallback(rendered: str) -> str:
    return (
        "\n## Ready for Review\n"
        f"{READY_FOR_REVIEW_START}\n{rendered}\n{READY_FOR_REVIEW_END}\n"
    )


def _waiting_on_you_fallback(rendered: str) -> str:
    return (
        "\n## Waiting on you\n"
        f"{WAITING_ON_YOU_START}\n{rendered}\n{WAITING_ON_YOU_END}\n"
    )


def _done_today_fallback(rendered: str) -> str:
    return (
        "\n## Done today\n"
        f"{DONE_TODAY_START}\n{rendered}\n{DONE_TODAY_END}\n"
    )


def _known_issues_fallback(rendered: str) -> str:
    return (
        "\n## Known issues I'm on\n"
        f"{KNOWN_ISSUES_START}\n{rendered}\n{KNOWN_ISSUES_END}\n"
    )

def _modern_mud_swarm_fallback(rendered: str) -> str:
    return (
        "\n## Modern MUD swarm (tonight 2026-12-12)\n"
        f"{MODERN_MUD_SWARM_START}\n{rendered}\n{MODERN_MUD_SWARM_END}\n"
    )


def _tracked_tasks_fallback(rendered: str) -> str:
    """Appended-section shape for the SM v2 task list (issue #780).

    Lives between ``Alice's queue`` and ``Thinking queue`` so repo-less
    todos sit next to the GH-backed pipeline without being mixed into
    it. The marker-less fallback keeps the page serveable while the
    one-time index.md edit that inserts the markers catches up.
    """
    return (
        "\n## Tracked tasks\n"
        f"{TRACKED_TASKS_START}\n{rendered}\n{TRACKED_TASKS_END}\n"
    )


# ───────────────────────── Overview TTL cache ───────────────────────
#
# Expensive sources (``gh pr/issue list``, ``ps aux``, worktree scans)
# get their own background poll thread; the cache dict is read inline
# by the ``/index.md`` handler so the response never waits on the
# network. Cheap sources (hand-edit file reads, local-file globs) are
# fetched inline and skip the cache.

# Default poll intervals (seconds). Pollers for the gh-backed sources
# share the ``review_queue_renderer.poll_interval_seconds`` key (added
# by #622); the running-now source polls faster because it just reads
# local state.
DEFAULT_REVIEW_POLL_SECONDS = 300
DEFAULT_RUNNING_NOW_POLL_SECONDS = 15
DEFAULT_PIPELINE_POLL_SECONDS = 30
DEFAULT_DONE_TODAY_POLL_SECONDS = 300


def _tasks_dir() -> Path:
    return (
        Path(os.environ.get("ALICE_MIND", os.path.expanduser("~/alice-mind")))
        / "inner"
        / "tasks"
    )


@dataclass
class _CachedValue:
    value: object
    fetched_at: float


class OverviewPollers:
    """Background threads that keep expensive section renders fresh.

    One thread per expensive source. Each thread calls its fetch
    function on ``interval`` cadence and stores the result in a dict
    protected by ``cfg.lock`` (shared with the item-history tracker
    so writers don't race against each other).

    The server's ``/index.md`` handler reads the cache without
    blocking. The first ``interval`` seconds after boot the cache is
    empty — renderers degrade to their "nothing yet" string so the
    page is still serveable.
    """

    def __init__(
        self,
        cfg: "Config",
        *,
        review_poll: float = DEFAULT_REVIEW_POLL_SECONDS,
        running_now_poll: float = DEFAULT_RUNNING_NOW_POLL_SECONDS,
        done_today_poll: float = DEFAULT_DONE_TODAY_POLL_SECONDS,
        pipeline_poll: float = DEFAULT_PIPELINE_POLL_SECONDS,
        stop: threading.Event | None = None,
    ):
        self.cfg = cfg
        self._cache: dict[str, _CachedValue] = {}
        self._review_poll = review_poll
        self._running_now_poll = running_now_poll
        self._done_today_poll = done_today_poll
        self._pipeline_poll = pipeline_poll
        self.stop = stop or threading.Event()
        self._threads: list[threading.Thread] = []

    # ── cache accessors ─────────────────────────────────────────
    def get(self, key: str) -> object | None:
        with self.cfg.lock:
            entry = self._cache.get(key)
        return entry.value if entry else None

    def fetched_at(self) -> dict[str, float]:
        """``{source: epoch of last successful poll}`` for system-health."""
        with self.cfg.lock:
            return {k: v.fetched_at for k, v in self._cache.items()}

    def _set(self, key: str, value: object) -> None:
        with self.cfg.lock:
            self._cache[key] = _CachedValue(value=value, fetched_at=time.time())

    # ── background loops ────────────────────────────────────────
    def _loop_running_now(self) -> None:
        """Poll SM tasks + subagent event logs → Running-now rows.

        Design: ``cortex-memory/designs/2026-11-24-subagent-driven-running-now.md``.
        The pre-#2 shape (``git worktree list`` + ``ps aux`` + build-log
        scraping) is gone; the new source joins SM tasks in ``building``
        state against the start/stop log pair the hook layer writes. See
        ``status_site/sources/running_now.py`` for the join semantics.
        """
        tasks_dir = _tasks_dir()
        while not self.stop.is_set():
            try:
                # `collect()` encapsulates the three-input join (SM store,
                # start log, stop log) and the active/idle sort. Running
                # now = *actually running* only — idle building tasks are
                # backlog, not in-flight (2026-11-24: Jason flagged idle
                # rows under "Running now" as misleading on first ship).
                rows = _running_now.collect(tasks_dir=tasks_dir, hide_idle=True)
                self._set("running_now", rows)
            except Exception as e:  # noqa: BLE001
                print(f"status_site: running_now poll failed: {e!r}", flush=True)
            self.stop.wait(self._running_now_poll)

    def _loop_review_queue(self) -> None:
        while not self.stop.is_set():
            try:
                design, prs, d_failed, p_failed = _review_queue.fetch()
                self._set(
                    "review_queue",
                    {
                        "design": design,
                        "pr": prs,
                        "design_failed": d_failed,
                        "pr_failed": p_failed,
                    },
                )
            except Exception as e:  # noqa: BLE001
                print(f"status_site: review_queue poll failed: {e!r}", flush=True)
            self.stop.wait(self._review_poll)

    def _loop_done_today(self) -> None:
        while not self.stop.is_set():
            try:
                repos = _done_today.done_today_repos()
                today = _done_today.today_local()
                prs, failed = _done_today.fetch_done_prs(repos, today=today)
                self._set(
                    "done_today",
                    {"prs": prs, "today": today, "failed": failed},
                )
                # Day-roll: cheap no-op when sentinel matches today.
                try:
                    _done_today.roll_day(
                        self.cfg.status_dir,
                        today=today,
                        load_prs=lambda d, repos=repos: _done_today.fetch_done_prs(
                            repos, today=d
                        )[0],
                        load_asks=lambda d: _resolved_asks_on(
                            _read_asks(_asks_path(self.cfg.status_dir)), d
                        ),
                    )
                except Exception as e:  # noqa: BLE001
                    print(f"status_site: done_today roll failed: {e!r}", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"status_site: done_today poll failed: {e!r}", flush=True)
            self.stop.wait(self._done_today_poll)

    def _poll_pipeline_once(self) -> None:
        """One iteration of the pipeline poll.

        Extracted from :meth:`_loop_pipeline` so the transient-empty
        guard (issue #858) is testable without driving the full loop.
        Writes the pipeline cache entry, runs the review-note sync,
        and swallows the usual per-source exceptions.
        """
        try:
            repos = _pipeline.repos_sm_from_config()
            issues, failed = _pipeline.fetch_issues(repos)
            # Issue #858 — source-side guard against transient-empty
            # fetches overwriting a known-good cache. The DB reader
            # swallows ``sqlite3.Error`` and returns ``([], [])`` on
            # a locked / mid-write database; that transient empty
            # then reached the SSE snapshot and wiped the Overview.
            # If the fetch returned no issues BUT the prior cache
            # held some, re-check once before trusting the empty.
            prior = self.get("pipeline") or {}
            prior_issues = prior.get("issues") or []
            if not issues and prior_issues:
                print(
                    "status_site: pipeline poll returned empty with "
                    f"non-empty prior ({len(prior_issues)} issues); "
                    "re-fetching once before trusting the empty",
                    flush=True,
                )
                issues, failed = _pipeline.fetch_issues(repos)
                if not issues:
                    # Still empty on the corroborating fetch — keep
                    # the prior cache instead of painting the UI
                    # blank. ensure_review_notes runs on the
                    # prior-known-good rows so stale notes aren't
                    # swept out from under the Review tab.
                    print(
                        "status_site: pipeline corroborating fetch "
                        "also empty; keeping prior cache",
                        flush=True,
                    )
                    issues_for_notes = prior_issues
                else:
                    self._set(
                        "pipeline",
                        {"issues": issues, "failed": failed},
                    )
                    issues_for_notes = issues
            else:
                self._set("pipeline", {"issues": issues, "failed": failed})
                issues_for_notes = issues
            # Issue #719: synthesise review notes for every open
            # ``sm:design_review`` + ``art:code`` issue so the
            # Review tab has something to render. Isolate failures
            # so a bad disk write doesn't stop the pipeline cache
            # from updating.
            try:
                _pipeline.ensure_review_notes(
                    issues_for_notes, self.cfg.status_dir / "notes"
                )
            except Exception as e:  # noqa: BLE001
                print(
                    f"status_site: ensure_review_notes failed: {e!r}",
                    flush=True,
                )
        except Exception as e:  # noqa: BLE001
            print(f"status_site: pipeline poll failed: {e!r}", flush=True)

    def _loop_pipeline(self) -> None:
        while not self.stop.is_set():
            self._poll_pipeline_once()
            self.stop.wait(self._pipeline_poll)

    def start(self) -> None:
        for name, target in (
            ("running-now-poll", self._loop_running_now),
            ("pipeline-poll", self._loop_pipeline),
            ("review-queue-poll", self._loop_review_queue),
            ("done-today-poll", self._loop_done_today),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)


# ─── per-section markdown renderers ───────────────────────────────
#
# One place that knows how to turn each source's state into markdown.
# ``/index.md`` (via ``overview_splice_sections``) and the SSE
# broadcaster (via ``SectionBroadcaster`` in ``_sse.py``) both call
# through here, so Overview on the markdown page and Overview on the
# reactive shell are byte-identical. Section names are the stable
# identifiers used on SSE ``section.update`` events; keep them in
# sync with the client's reducer.


_DEPLOY_TTL_SECONDS = 60.0
_deploy_cache: dict[str, object] = {"at": 0.0, "value": None}


def deploy_status() -> dict:
    """Commit the status-site checkout is serving, on this host (60s cache).

    ``{"host", "sha", "subject", "committed"}``; ``sha`` is ``""`` when the
    repo can't be queried (no git, not a checkout).
    """
    now = time.time()
    cached = _deploy_cache["value"]
    if cached is not None and now - float(_deploy_cache["at"]) < _DEPLOY_TTL_SECONDS:
        return cached  # type: ignore[return-value]
    value = {"host": socket.gethostname(), "sha": "", "subject": "", "committed": ""}
    try:
        out = subprocess.run(
            ["git", "-C", str(_running_now.repo_dir_from_env()), "log", "-1",
             "--format=%h%x00%cI%x00%s"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        sha, committed, subject = (out.split("\0") + ["", "", ""])[:3]
        value.update(sha=sha, committed=committed, subject=subject)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    _deploy_cache.update(at=now, value=value)
    return value


def section_renderers(cfg: "Config") -> dict[str, Callable[[], dict]]:
    """Return ``{section_name: () -> payload}`` for every Overview section.

    Payloads are typed dicts shaped per #649: every renderer at least
    emits ``{"markdown": "..."}`` so the generic markdown fallback in
    ``SectionTile`` keeps rendering sections the shell has no typed
    widget for yet; the four slice-2 sections (running_now, waiting_on_you,
    alice_queue, done_today) also carry typed ``rows`` so widgets can
    render without re-parsing markdown. Dict equality is deep, so the
    broadcaster's change-detection compare still works unchanged.

    Closures read live state each call: TTL-cached sources via
    ``cfg.pollers`` (an empty cache renders the "nothing yet" string so
    the SSE snapshot and ``/index.md`` both stay serveable before the
    first poll fires); cheap sources straight off disk. The
    ``alice_queue`` closure scans surfaces on each call — fine for
    broadcasting (surfaces dir is small), and the
    ``/index.md`` path passes its own pre-scanned ``items`` through
    :func:`overview_splice_sections` to avoid double-scanning per
    request.
    """
    pollers = cfg.pollers

    def _render_running_now() -> dict:
        rows = (pollers.get("running_now") if pollers else None) or []
        md = _running_now.render(rows)
        typed_rows: list[dict] = []
        for t in rows:  # type: ignore[attr-defined]
            try:
                typed_rows.append(asdict(t))
            except TypeError:
                # Already a dict (defensive: shouldn't happen with the
                # frozen dataclass, but we never want a payload coerce
                # to blow up the SSE tick).
                typed_rows.append(dict(t) if isinstance(t, dict) else {})
        return {"markdown": md, "rows": typed_rows}

    def _render_ready_for_review() -> dict:
        return {"markdown": _review_items.render_markdown(_review_items.open_items(cfg.status_dir))}

    def _ask_rows() -> list[dict]:
        asks = _read_asks(_asks_path(cfg.status_dir))
        pending = _waiting_on_you.unresolved_asks(asks)
        rows: list[dict] = []
        for r in pending:
            rank = _urgency.classify(r)
            row = {
                "id": r.get("id", ""),
                "text": str(r.get("text") or "").strip(),
                "created": r.get("created", ""),
                "urgency": rank,
            }
            if owner := str(r.get("for") or "").strip().lower():
                row["for"] = owner   # whose list it is on, besides the owner's
            link = _ask_link(r)
            if link and not _gh_links.is_github(link["url"]):
                row["link"] = link
            else:
                link = None
            row["md"] = _ask_markdown_block(_gh_links.split(row["text"])[0], link)
            rows.append(row)
        # Stable NOW-first sort (NOW rises above UNSET rises above
        # TODAY, oldest within a rank); existing markdown render keeps
        # its own ordering for /index.md parity.
        rows.sort(
            key=lambda r: (
                _urgency.RANK_ORDER.get(r["urgency"], len(_urgency.RANK_ORDER)),
                r.get("created") or "",
            )
        )
        return rows

    def _surface_rows(items: list[dict], now: float) -> list[dict]:
        return [
            {
                "slug": it.get("slug", ""),
                "type": it.get("type", ""),
                "label": _surface_label(it),
                "link": _surface_link_url(it),
                "preview": it.get("preview", ""),
                "age_seconds": now - float(it.get("created_epoch", now)),
                "created": it.get("created", ""),
            }
            for it in items
        ]

    def _render_waiting_on_you() -> dict:
        # Slice-2: strip dismissed slugs from BOTH the hand-zone and
        # the structured asks. Dismissal is a server-side overlay —
        # ``waiting-on-you.md`` on disk is Jason's content and stays
        # untouched (see docs/designs/slice2-inline-expand.md).
        dismissed = read_woy_dismissed(cfg.status_dir)
        hand_zone_raw = _waiting_on_you.read_hand_zone(
            cfg.status_dir / "waiting-on-you.md"
        )
        hand_zone_md = (
            filter_dismissed_hand_zone(hand_zone_raw, dismissed)
            if dismissed else hand_zone_raw
        )
        # ``kind=woy`` SM tasks drive the structured WoY tier. Rendered
        # as bold-title markdown so Slice-2's chip / dismissal pipeline
        # attaches to them, AND surfaced as ``woy_tasks`` on the
        # payload so downstream consumers (and future shell widgets)
        # can read the structured shape directly.
        now_epoch = time.time()
        woy_task_rows = _woy_tasks.scan_woy_tasks(
            _tasks_dir(), now=now_epoch
        )
        # Server-side dismissal overlay: drop rows whose slug the
        # ``.woy-dismissed.jsonl`` ledger already carries so a chip
        # click doesn't wait for the task-store write to propagate.
        if dismissed:
            woy_task_rows = [
                r for r in woy_task_rows if r.get("slug") not in dismissed
            ]
        woy_task_md = _woy_tasks.render_markdown(woy_task_rows)
        if woy_task_md:
            hand_zone_md = (
                f"{hand_zone_md}\n\n{woy_task_md}" if hand_zone_md else woy_task_md
            )
        rows = _ask_rows()
        if dismissed:
            rows = filter_dismissed_asks(rows, dismissed)
        # Re-render the combined markdown blob from the filtered hand
        # zone + a filtered ask list so Overview's splice stays
        # consistent with what the React widget shows.
        asks = _read_asks(_asks_path(cfg.status_dir))
        pending = _waiting_on_you.unresolved_asks(asks)
        if dismissed:
            pending = filter_dismissed_asks(pending, dismissed)
        structured = _waiting_on_you.render_structured(pending)
        # Slice review-TODO: splice an Alice-authored "Review" sub-
        # list under the hand zone so vault writes + outbound drafts
        # bubble up for Jason to confirm. Rendered as top-level
        # bullets with the ``**Review changes: <title>**`` headline
        # the existing dismissal filter already understands.
        review_todo_rows = _review_todos.read_rows(dismissed=dismissed)
        review_md = _review_todos.render_markdown(review_todo_rows, cfg.page_url)
        parts: list[str] = []
        if hand_zone_md:
            parts.append(hand_zone_md)
        if review_md:
            parts.append(review_md)
        if structured:
            parts.append(structured)
        if not parts:
            parts.append("*(nothing waiting on you)*")
        body = _gh_links.demote_lines("\n\n".join(parts))
        md = body + "\n\n" + _waiting_on_you.staleness_footer(
            _waiting_on_you.SOURCE_NAME
        )
        # ``needs_approval_slugs`` lists the hand-zone bold-title
        # slugs the server considers one-click-actionable AND wants
        # the Accept/Reject chip pair on — today that's "contains a
        # github.com PR URL" (see ``_detect_pr``) plus any kind=woy
        # task that opts in via ``chip_set: approval``.
        #
        # ``todo_chip_slugs`` is the default kind=woy codepath —
        # Done/Snooze chips for items Jason will either do or defer.
        # Separating the two lets the renderer attach the right
        # verb pair per row without the UI committing to approval
        # vocabulary for simple TODOs ("Reject: Pull dead drive sdb"
        # is nonsensical).
        needs_approval = needs_approval_slugs(hand_zone_md)
        todo_chip_slugs: list[str] = []
        for r in woy_task_rows:
            slug = r.get("slug")
            if not slug:
                continue
            chip_set = str(r.get("chip_set") or _woy_tasks.DEFAULT_CHIP_SET).lower()
            if chip_set == "approval":
                if slug not in needs_approval:
                    needs_approval.append(slug)
            else:
                if slug not in todo_chip_slugs and slug not in needs_approval:
                    todo_chip_slugs.append(slug)
        return {
            "markdown": md,
            "hand_zone_md": hand_zone_md,
            "rows": rows,
            "needs_approval_slugs": needs_approval,
            "todo_chip_slugs": todo_chip_slugs,
            "review_todos": review_todo_rows,
            "woy_tasks": _woy_tasks.typed_rows(woy_task_rows),
        }

    def _render_alice_queue() -> dict:
        # ``rows`` stays the surfaces list (the pre-#653 contract);
        # ``pipeline`` (GH issues) and ``tasks`` are the new groups.
        items = scan_surfaces(cfg.surface_dir)
        now = time.time()
        rows = _surface_rows(items, now)
        cached = (pollers.get("pipeline") if pollers else None) or {}
        pipeline_rows = _pipeline.issue_rows(cached.get("issues") or [], now=now)
        task_rows = _pipeline.scan_tasks(_tasks_dir(), now=now)
        if pipeline_rows or task_rows:
            md = _pipeline.render_markdown(pipeline_rows, rows, task_rows)
        else:
            md = render_alice_queue(items, now=now)
        return {
            "markdown": md,
            "rows": rows,
            "pipeline": pipeline_rows,
            "tasks": task_rows,
            "pipeline_failed": list(cached.get("failed") or []),
        }

    def _render_done_today() -> dict:
        cached = (pollers.get("done_today") if pollers else None) or {}
        today = cached.get("today") or _done_today.today_local()
        asks = _read_asks(_asks_path(cfg.status_dir))
        resolved = _resolved_asks_on(asks, today)
        md = _done_today.render(cached.get("prs", []), resolved)
        prs_rows: list[dict] = []
        for pr in cached.get("prs", []) or []:  # type: ignore[attr-defined]
            try:
                prs_rows.append(asdict(pr))
            except TypeError:
                if isinstance(pr, dict):
                    prs_rows.append(dict(pr))
        asks_rows: list[dict] = [
            {
                "id": r.get("id", ""),
                "text": str(r.get("text") or "").strip(),
                "title": _done_today.ask_title(str(r.get("text") or "")),
                "resolved_at": r.get("resolved_at", ""),
                **({"link": _ask_link(r)} if _ask_link(r) else {}),
                "md": _ask_markdown_block(str(r.get("text") or "").strip(), _ask_link(r)),
            }
            for r in resolved
        ]
        workers_rows = _bg_workers.finished_today(_bg_workers.read(), today=today)
        return {
            "markdown": md,
            "prs": prs_rows,
            "asks_resolved": asks_rows,
            "workers": workers_rows,
        }

    def _render_known_issues() -> dict:
        return {"markdown": _known_issues.render(cfg.status_dir / "known-issues.md")}

    def _render_modern_mud_swarm() -> dict:
        return {"markdown": _modern_mud_swarm.render(cfg.status_dir / "modern-mud-swarm.md")}

    def _render_schedules() -> dict:
        """Active scheduled jobs (issue #810, Phase 1).

        Reads ``~/alice-mind/inner/state/active-crons.json`` inline on
        each tick — the file is tiny (a handful of jobs at most) so we
        skip the TTL poller. Missing / unreadable file degrades to an
        empty list; the frontend widget renders a "no scheduled jobs"
        placeholder. Never blocks the main Overview render path.
        """
        try:
            jobs = _schedules.read_jobs(_schedules.active_crons_path())
        except Exception as e:  # noqa: BLE001 — never poison Overview
            print(f"status_site: schedules read failed: {e!r}", flush=True)
            jobs = []
        return {
            "markdown": _schedules.render(jobs),
            "jobs": _schedules.typed_rows(jobs),
        }

    def _render_tracked_tasks() -> dict:
        """Live scan of the SM v2 task store (issue #780).

        Scan is cheap (a few hundred tiny YAML files, max) so we skip
        the TTL cache and read on each tick. Tasks already tracked via
        a GitHub issue are filtered out inside :func:`scan_tasks` so
        the GH-pipeline source stays the single owner of those rows.
        """
        rows = _tasks.scan_tasks(_tasks_dir(), now=time.time())
        md = _tasks.render(rows)
        return {"markdown": md, "rows": _tasks.typed_rows(rows)}

    # ── Overview tiers by who owns the next action (issue #691) ────
    # ``your_todo`` / ``in_flight`` / ``thinking_queue`` / ``system_health``
    # are the sections the reactive shell draws; the older per-source
    # sections above stay because ``/index.md`` splices and existing
    # consumers read them.

    def _render_your_todo() -> dict:
        now = time.time()
        # His review list: only what somebody put there with ``status-review``.
        # Open pull requests and designs in the pipeline are running work and
        # live in ``in_flight``.
        review_rows = [
            _review_items.row(i, cfg.page_url)
            for i in _review_items.open_items(cfg.status_dir)
        ]
        ask_rows = _ask_rows()
        # Slice-2: apply the server-side dismissal overlay to the
        # Overview "Your todo" payload too — otherwise Accept/Reject
        # from the WoY widget on Overview wouldn't take effect until
        # a second render pass.
        dismissed = read_woy_dismissed(cfg.status_dir)
        your_todo_md_raw = _waiting_on_you.read_hand_zone(
            cfg.status_dir / "waiting-on-you.md"
        )
        your_todo_md = (
            filter_dismissed_hand_zone(your_todo_md_raw, dismissed)
            if dismissed else your_todo_md_raw
        )
        hand_items = sum(1 for it in _iter_hand_zone_items(your_todo_md) if it[0] == 0)
        # ``kind=woy`` SM tasks now render as structured TodoCards on
        # the Overview via ``your_todo_cards`` (phase 3a). The markdown
        # splice + chip subsection cloning stays as a fallback for
        # clients that haven't reloaded against the phase 3a bundle;
        # the frontend de-dups by matching slugs between cardSlugSet
        # and the hand-zone chip pass, so a WoY task renders exactly
        # once in a reloaded browser.
        woy_task_rows = _woy_tasks.scan_woy_tasks(_tasks_dir(), now=now)
        if dismissed:
            woy_task_rows = [
                r for r in woy_task_rows if r.get("slug") not in dismissed
            ]
        woy_task_md = _woy_tasks.render_markdown(woy_task_rows)
        if woy_task_md:
            your_todo_md = (
                f"{your_todo_md}\n\n{woy_task_md}" if your_todo_md else woy_task_md
            )
        if dismissed:
            ask_rows = filter_dismissed_asks(ask_rows, dismissed)
        external_todos_md = _waiting_on_you.read_hand_zone(
            cfg.status_dir / "external-todos.md"
        )
        # Slice review-TODO: pick up Alice-authored vault writes +
        # outbound drafts from inner/state/review-todos.jsonl. Rows
        # render as a "Review" bucket under WoY; the markdown gets
        # spliced into ``your_todo_md`` under the hand-zone so the
        # existing Asks widget renders it through the same path as
        # Jason's longer-form asks. The ``.woy-dismissed.jsonl``
        # overlay filters by slug on click-through; the N-day
        # expiry in ``core.review_todos`` auto-drops stale rows.
        # Memory-worker writes never land here because the emit side
        # is only called from Alice-authored code paths (see
        # ``core.review_todos``).
        review_todo_rows = _review_todos.read_rows(dismissed=dismissed)
        review_md = _review_todos.render_markdown(review_todo_rows, cfg.page_url)
        if review_md:
            # Splice into the hand-zone blob so the ``Asks`` React
            # group renders review items alongside Jason's own
            # bullets. Keeping the top-level ``- **…**`` marker
            # structure means Slice-2's slug-based dismissal filter
            # already applies: dismissing a review-TODO slug removes
            # exactly its bullet.
            your_todo_md = (
                f"{your_todo_md}\n\n{review_md}" if your_todo_md else review_md
            )
        needs_approval = needs_approval_slugs(your_todo_md)
        # kind=woy task slugs split into two buckets by ``chip_set``:
        # ``approval`` → Accept / Reject (the sign-off subcase);
        # ``todo`` (default) → Done / Snooze (simple action items).
        # Hand-written PR bullets stay in ``needs_approval`` via the
        # ``_detect_pr`` scan above.
        todo_chip_slugs: list[str] = []
        for r in woy_task_rows:
            slug = r.get("slug")
            if not slug:
                continue
            chip_set = str(r.get("chip_set") or _woy_tasks.DEFAULT_CHIP_SET).lower()
            if chip_set == "approval":
                if slug not in needs_approval:
                    needs_approval.append(slug)
            else:
                if slug not in todo_chip_slugs and slug not in needs_approval:
                    todo_chip_slugs.append(slug)
        # Titles keep their address (the bold text is the item's id, and a
        # click opens the item here); every other GitHub link becomes a small
        # "technical details" at the end of its line.
        your_todo_md = _gh_links.demote_lines(your_todo_md)
        external_todos_md = _gh_links.demote_lines(external_todos_md)
        # Attention-reacts (👀 ⚠️ 👎 ❓) wait on #683; the key is the
        # contract so the widget lights up as soon as it is populated.
        attention_reacts: list[dict] = []
        counts = {
            "reviews": len(review_rows),
            "attention_reacts": len(attention_reacts),
            "asks": len(ask_rows),
            "hand_items": hand_items,
            "external": 1 if external_todos_md else 0,
            "review_todos": len(review_todo_rows),
            "woy_tasks": len(woy_task_rows),
        }
        total = sum(counts.values())
        return {
            "markdown": f"{total} items waiting on you" if total else "*(nothing waiting on you)*",
            "reviews": review_rows,
            # The same rows under the name an alice-console from before
            # ``reviews`` reads. Drop it once every console has restarted.
            "design_review": review_rows,
            "attention_reacts": attention_reacts,
            "rows": ask_rows,
            "your_todo_md": your_todo_md,
            # Agent UI phase 1 — structured HTML card shape for each
            # unresolved ASK row. Frontend prefers this when
            # non-empty; the FxTable fallback remains in place for
            # anyone still on the markdown path.
            "your_todo_cards_html": _waiting_on_you.render_cards(ask_rows),
            # Agent UI phase 3a — structured Todo-shape rows for the
            # Overview's expanded TODO card renderer. Unions ASK items
            # (POST → /api/todos/<id>/...) with kind=woy SM tasks
            # (POST → /api/woy/action). Frontend prefers this list
            # when non-empty; the HTML/markdown paths stay as fallback
            # for clients that haven't reloaded the bundle.
            "your_todo_cards": (
                _waiting_on_you.build_card_rows(ask_rows)
                + _woy_tasks.build_card_rows(woy_task_rows, now=now)
            ),
            "needs_approval_slugs": needs_approval,
            "todo_chip_slugs": todo_chip_slugs,
            "external_todos_md": external_todos_md,
            "review_todos": review_todo_rows,
            "woy_tasks": _woy_tasks.typed_rows(woy_task_rows),
            "counts": counts,
        }

    def _open_reviews(owner: dict[str, list[dict]]) -> tuple[list[dict], list[dict], list[str]]:
        """``(open pull requests, designs in review, repos that failed)``:
        work of the agents', shown with what is running."""
        review = (pollers.get("review_queue") if pollers else None) or {}
        prs = _pipeline.sort_rows(
            [_pipeline.review_item_row(i) for i in review.get("pr") or []]
        )
        designs = _pipeline.merge_design_review(owner["jason"], review.get("design") or [])
        # A design whose plan was copied into notes/ has a page here (#719).
        notes_dir = cfg.status_dir / "notes"
        slugs = {p.stem for p in notes_dir.glob("*.md")} if notes_dir.is_dir() else set()
        for r in designs:
            if r.get("repo") and r.get("number"):
                slug = _pipeline.review_slug_for(str(r["repo"]), r["number"])
                if slug in slugs:
                    r["review_slug"] = slug
        failed = [*(review.get("pr_failed") or []), *(review.get("design_failed") or [])]
        return prs, designs, list(dict.fromkeys(failed))

    def _render_in_flight() -> dict:
        now = time.time()
        running = _render_running_now()
        pipe = (pollers.get("pipeline") if pollers else None) or {}
        owner = _pipeline.split_by_owner(
            _pipeline.issue_rows(pipe.get("issues") or [], now=now)
        )
        # Jason's mental model: "in flight" means an agent is working it
        # *right now*. Carve out the active subset so stalled (blocked)
        # and queued (selected / designed) items don't inflate the tier.
        # Slice 2b: every row that would otherwise land in in_flight gets
        # a liveness cross-check against worktrees / ps / active spawn
        # dirs; failures move to ``blocked`` with a ``blocked_reason``
        # string so ghost tasks stop inflating the tier when a worker
        # dies silently.
        scan = _pipeline_liveness.LivenessScan.collect()
        buckets = _pipeline.partition_by_state_bucket(
            owner["alice"], liveness_scan=scan
        )
        inflight_pipeline = buckets["in_flight"]
        # status-chat messages live on the Chat tab, not as tracked work.
        surfaces = _surface_rows(
            [it for it in scan_surfaces(cfg.surface_dir) if it.get("type") != "status-chat"],
            now,
        )
        # SM-task-rooted "in flight" rows are now surfaced exclusively via
        # the Running-now source (actually-running subagents, SM task ⋈
        # open dispatch events — see PR #923). The old TASKS subsection
        # here was `scan_tasks` filtered by state, which still showed
        # every task that had EVER been marked building/reviewing — 53
        # rows of months-old backlog on the "agent actively working now"
        # tier. Jason flagged it twice; drop entirely. If stuck-in-building
        # visibility is ever wanted, build a dedicated Backlog or Stalled
        # tier — don't re-attach it here (2026-11-24).
        tasks: list[dict] = []
        # Speaking's in-process bg workers (inner/state/workers.json) —
        # not SM tasks, so ``running_now`` never sees them.
        jobs = _bg_workers.read()
        workers = _bg_workers.running(jobs)
        # A task whose only agent is one of those workers is the same job.
        handles = {w["handle"] for w in workers}
        running["rows"] = [
            r for r in running["rows"]
            if not r["agents"] or any(a.get("handle") not in handles for a in r["agents"])
        ]
        prs, designs, review_failed = _open_reviews(owner)
        n = (len(running["rows"]) + len(inflight_pipeline) + len(surfaces)
             + len(tasks) + len(workers) + len(prs) + len(designs))
        # Group the in-flight pipeline rows by src/ component bucket
        # (issue #821). ``pipeline`` stays on the payload for any
        # legacy consumer; the frontend prefers ``pipeline_by_component``
        # when present.
        pipeline_by_component = _pipeline.group_rows_by_component(inflight_pipeline)
        return {
            "markdown": f"{n} in flight" if n else "*(nothing in flight)*",
            "running": running["rows"],
            "pipeline": inflight_pipeline,
            "pipeline_by_component": pipeline_by_component,
            "surfaces": surfaces,
            "tasks": tasks,
            "workers": workers,
            "asked": _asked.collect(_tasks_dir(), jobs, now=now),
            "prs": prs,
            "designs": designs,
            "review_failed": review_failed,
            "pipeline_failed": list(pipe.get("failed") or []),
        }

    def _render_blocked() -> dict:
        """Stalled pipeline rows — needs a manual unblock (issue #868).

        Separated from ``in_flight`` because ``sm:blocked`` items have
        no agent actively working them; leaving them in the "In flight"
        tier made Jason think the dispatcher was alive when it wasn't.
        Running/surfaces/tasks are orthogonal — only pipeline rows
        appear here.
        """
        now = time.time()
        pipe = (pollers.get("pipeline") if pollers else None) or {}
        owner = _pipeline.split_by_owner(
            _pipeline.issue_rows(pipe.get("issues") or [], now=now)
        )
        # Share the same liveness scan semantics as ``_render_in_flight``
        # so a row demoted by the liveness check shows up here with its
        # ``blocked_reason`` already attached.
        scan = _pipeline_liveness.LivenessScan.collect()
        blocked_rows = _pipeline.partition_by_state_bucket(
            owner["alice"], liveness_scan=scan
        )["blocked"]
        n = len(blocked_rows)
        return {
            "markdown": f"{n} blocked" if n else "*(nothing blocked)*",
            "rows": blocked_rows,
            "pipeline_failed": list(pipe.get("failed") or []),
            "fetched_at": (pollers.fetched_at() if pollers else {}).get("pipeline"),
        }

    def _render_thinking_queue() -> dict:
        data = thinking_queue_rows(read_thinking_queue(cfg.status_dir))
        md = (
            f"{data['total']} in thinking queue"
            if data["rows"]
            else "*(thinking queue unavailable or empty)*"
        )
        return {"markdown": md, **data}

    def _render_system_health() -> dict:
        fetched = pollers.fetched_at() if pollers else {}
        known = _known_issues.render(cfg.status_dir / "known-issues.md")
        return {
            "markdown": known,
            "known_issues_md": known,
            "deploy": [deploy_status()],
            "pollers": [
                {"name": k, "fetched_at": v} for k, v in sorted(fetched.items())
            ],
        }

    # A2UI-rendered pages (issue #651). Each ``page:<slug>`` section
    # emits a ``{"a2ui": [envelope, ...]}`` payload the client walks
    # through its generic surface renderer. The broadcaster's dict-
    # equality compare treats these payloads the same as any other
    # section payload — unchanged → no event fires.
    def _render_page_chat() -> dict:
        return _chat_page.render(cfg)

    def _render_page_bugs() -> dict:
        return _bugs_page.render(cfg.status_dir)

    def _render_page_resources() -> dict:
        return _resources_page.render(cfg)

    # Preserve Overview order; the SSE client iterates this dict to
    # draw sections top-to-bottom. Page sections live alongside
    # Overview sections in the same snapshot — the client only mounts
    # ``page:<slug>`` for the currently-active hash route, so idle
    # pages cost one dict-equality check per tick.
    return {
        "your_todo": _render_your_todo,
        "in_flight": _render_in_flight,
        "blocked": _render_blocked,
        "thinking_queue": _render_thinking_queue,
        "system_health": _render_system_health,
        "running_now": _render_running_now,
        "ready_for_review": _render_ready_for_review,
        "waiting_on_you": _render_waiting_on_you,
        "alice_queue": _render_alice_queue,
        "tracked_tasks": _render_tracked_tasks,
        "done_today": _render_done_today,
        "known_issues": _render_known_issues,
        "modern_mud_swarm": _render_modern_mud_swarm,
        "schedules": _render_schedules,
        "page:chat": _render_page_chat,
        "page:bugs": _render_page_bugs,
        "page:resources": _render_page_resources,
    }


def overview_splice_sections(
    cfg: "Config",
    *,
    items: list[dict],
    now: float,
) -> list[tuple]:
    """Build the ``_splice_sections`` list for ``GET /index.md``.

    Order mirrors the Overview as it appears on the page:
    Running now → Ready for Review → Waiting on you → Alice's queue →
    Tracked tasks → Done today → Known issues I'm on. (``## Thinking
    queue`` is spliced separately by :func:`splice_thinking_queue`
    directly from the hand-edit position in ``index.md``, so it slots
    between Tracked tasks and Done today in the rendered page without
    appearing in this list.) Each tuple carries sentinel markers, a
    renderer closure, and a fallback builder so the append-case keeps
    the page serveable while the mind repo catches up on the
    marker-insertion pass.

    Renderers are shared with the SSE broadcaster via
    :func:`section_renderers`. The ``alice_queue`` tuple below passes
    the caller's pre-scanned ``items`` + ``now`` into
    :func:`render_alice_queue` directly — ``/index.md`` already
    collected them to compute Last-Modified, so we skip the extra
    disk scan that the SSE path's closure does.
    """
    renderers = section_renderers(cfg)

    def _md(name: str) -> Callable[[], str]:
        """Adapt a typed-dict renderer to the markdown-string shape
        ``_splice_sections`` wants. Falsy / missing ``markdown`` → ``""``
        so the /index.md path stays serveable even if a renderer only
        returns typed rows.
        """
        fn = renderers[name]
        return lambda: str((fn() or {}).get("markdown") or "")

    return [
        (
            RUNNING_NOW_START,
            RUNNING_NOW_END,
            _md("running_now"),
            _running_now_fallback,
        ),
        (
            READY_FOR_REVIEW_START,
            READY_FOR_REVIEW_END,
            _md("ready_for_review"),
            _ready_for_review_fallback,
        ),
        (
            WAITING_ON_YOU_START,
            WAITING_ON_YOU_END,
            _md("waiting_on_you"),
            _waiting_on_you_fallback,
        ),
        (
            ALICE_QUEUE_START,
            ALICE_QUEUE_END,
            lambda: render_alice_queue(items, now=now),
            _alice_queue_fallback,
        ),
        (
            TRACKED_TASKS_START,
            TRACKED_TASKS_END,
            _md("tracked_tasks"),
            _tracked_tasks_fallback,
        ),
        (
            DONE_TODAY_START,
            DONE_TODAY_END,
            _md("done_today"),
            _done_today_fallback,
        ),
        (
            KNOWN_ISSUES_START,
            KNOWN_ISSUES_END,
            _md("known_issues"),
            _known_issues_fallback,
        ),
        (
            MODERN_MUD_SWARM_START,
            MODERN_MUD_SWARM_END,
            _md("modern_mud_swarm"),
            _modern_mud_swarm_fallback,
        ),
    ]


def surfaces_api_payload(
    items: list[dict], *, now: float | None = None
) -> dict:
    """Shape for ``GET /api/surfaces``.

    Full list, oldest first, no cap. ``link`` omitted when there is
    none. No bodies, no attachment paths — the queue is a labels-only
    view (same security model as the rendered section, which is served
    unauthenticated on the LAN).
    """
    if now is None:
        now = time.time()
    out = []
    for it in items:
        entry: dict = {
            "slug": it["slug"],
            "type": it["type"],
            "source": it["source"],
            "created": it["created"],
            "age_seconds": now - float(it["created_epoch"]),
        }
        link = _surface_link_url(it)
        if link:
            entry["link"] = link
        out.append(entry)
    return {"count": len(out), "surfaces": out}


# ---------------------------------------------------------------- done archive
#
# ``## Done today`` in index.md only makes sense for one day. On date roll,
# checked items whose completion date (from item-history) is before today move
# to ``done-archive.md`` under a ``## YYYY-MM-DD`` heading (newest first). When
# the completion date can't be determined the item is retained.

ARCHIVE_PAGE = "done-archive"
ARCHIVE_STATE = ".archive-state.json"
ARCHIVE_INTERVAL = 600.0
_DONE_HEAD_RE = re.compile(r"^##\s+done today\b", re.I)
_ANY_H12_RE = re.compile(r"^#{1,2}\s")
_TOP_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s")
_CHECKED_ITEM_RE = re.compile(r"^[-*+]\s+\[[xX]\]\s")
_ARCHIVE_HEAD_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})\s*$")


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _split_top_items(lines: list[str]) -> list[tuple[int, int]]:
    """``[start, end)`` line ranges of each top-level list item (with its continuation)."""
    units: list[list[int]] = []
    cur: list[int] | None = None
    for i, line in enumerate(lines):
        if _TOP_ITEM_RE.match(line):
            cur = [i, i + 1]
            units.append(cur)
        elif cur is None or not line.strip():
            continue
        elif line[0] in " \t" or cur[1] == i:
            cur[1] = i + 1
        else:
            cur = None
    return [(a, b) for a, b in units]


def completed_on(status_dir: Path, slug: str, tz) -> date | None:
    """Local date the item was last checked off, or None when history can't say."""
    when = None
    for ev in read_jsonl(status_dir / HISTORY_DIR / f"{slug}.jsonl"):
        t = ev.get("type")
        if t == "checked" or (t == "appeared" and ev.get("checked") is True):
            when = ev.get("at")
        elif t == "unchecked":
            when = None
    if not when:
        return None
    try:
        dt = datetime.fromisoformat(str(when))
    except ValueError:
        return None
    dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
    return dt.date()


def _merge_archive(text: str, additions: dict[str, list[list[str]]]) -> str:
    """Insert item line-groups under their ``## <date>`` headings, newest-first."""
    lines = text.split("\n") if text.strip() else ["# Done archive"]
    preamble: list[str] = []
    sections: list[list] = []  # [date, body_lines]
    for line in lines:
        m = _ARCHIVE_HEAD_RE.match(line)
        if m:
            sections.append([m.group(1), []])
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    for d in sorted(additions, reverse=True):
        sec = next((s for s in sections if s[0] == d), None)
        if sec is None:
            sec = [d, []]
            at = next((i for i, s in enumerate(sections) if s[0] < d), len(sections))
            sections.insert(at, sec)
        existing = {ln for ln in sec[1] if ln.strip()}
        for group in additions[d]:
            if group[0] in existing:
                continue
            sec[1] = [*sec[1], *group]
    parts = ["\n".join(preamble).strip("\n")] if "".join(preamble).strip() else []
    for d, body in sections:
        chunk = f"## {d}"
        body_txt = "\n".join(body).strip("\n")
        parts.append(chunk + ("\n\n" + body_txt if body_txt else ""))
    return "\n\n".join(parts) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def archive_done(cfg: Config, now: datetime | None = None) -> list[dict]:
    """Move stale checked items out of index.md's ``## Done today`` into done-archive.md.

    Returns ``[{"slug", "date", "lines"}, ...]`` for each archived item.
    """
    now = now or _local_now()
    today = now.date()
    index_path = cfg.status_dir / "index.md"
    archive_path = cfg.status_dir / f"{ARCHIVE_PAGE}.md"
    with cfg.lock:
        try:
            lines = index_path.read_text().split("\n")
        except OSError:
            return []
        start = next((i for i, ln in enumerate(lines) if _DONE_HEAD_RE.match(ln)), None)
        if start is None:
            return []
        end = next(
            (i for i in range(start + 1, len(lines)) if _ANY_H12_RE.match(lines[i])),
            len(lines),
        )
        body = lines[start + 1 : end]
        archived: list[dict] = []
        drop: set[int] = set()
        for a, b in _split_top_items(body):
            if not _CHECKED_ITEM_RE.match(body[a]):
                continue
            parsed = parse_page("\n".join(body[a:b]), "index")
            if not parsed:
                continue
            slug = parsed[0].slug
            day = completed_on(cfg.status_dir, slug, now.tzinfo)
            if day is None or day >= today:
                continue
            archived.append({"slug": slug, "date": day.isoformat(), "lines": body[a:b]})
            drop.update(range(start + 1 + a, start + 1 + b))
        if not archived:
            return []
        additions: dict[str, list[list[str]]] = {}
        for item in archived:
            additions.setdefault(item["date"], []).append(item["lines"])
        try:
            old = archive_path.read_text()
        except OSError:
            old = ""
        # Archive first: a crash between the two writes duplicates, never loses.
        _atomic_write(archive_path, _merge_archive(old, additions))
        _atomic_write(index_path, "\n".join(ln for i, ln in enumerate(lines) if i not in drop))
    return archived


def archive_tick(cfg: Config, now: datetime | None = None) -> list[dict] | None:
    """Run ``archive_done`` once per local date; None if today already ran."""
    now = now or _local_now()
    today = now.date().isoformat()
    state_path = cfg.status_dir / ARCHIVE_STATE
    try:
        last = json.loads(state_path.read_text()).get("last_run")
    except (OSError, ValueError, AttributeError):
        last = None
    if last == today:
        return None
    archived = archive_done(cfg, now)
    _atomic_write(state_path, json.dumps({"last_run": today, "archived": len(archived)}))
    return archived


def run_archive_roller(
    cfg: Config,
    interval: float = ARCHIVE_INTERVAL,
    stop: threading.Event | None = None,
    clock=_local_now,
) -> None:
    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            archived = archive_tick(cfg, clock())
            if archived:
                print(f"status_site: archived {len(archived)} done item(s)", flush=True)
        except Exception as e:  # never let a bad page kill the thread
            print(f"status_site: done-archive failed: {e!r}", flush=True)
        stop.wait(interval)


def start_archive_roller(cfg: Config, interval: float = ARCHIVE_INTERVAL) -> threading.Thread:
    t = threading.Thread(
        target=run_archive_roller, args=(cfg, interval), name="done-archive", daemon=True
    )
    t.start()
    return t


# ---------------------------------------------------------------- HTTP


def read_note(cfg: Config, slug: str) -> dict | None:
    """Leaf-item write-up: STATUS_DIR/notes/<slug>.md, rendered in the item modal."""
    slug = re.sub(r"[^a-z0-9-]", "", str(slug).lower())[:60]
    if not slug:
        return None
    p = cfg.status_dir / "notes" / f"{slug}.md"
    if not p.is_file():
        return None
    return {
        "slug": slug,
        "markdown": p.read_text()[:200_000],
        "updated": p.stat().st_mtime,
    }

# ---------------------------------------------------------------- reviews
#
# Review-shaped items are ``STATUS_DIR/notes/<slug>.md`` files whose frontmatter
# carries ``kind: decide`` or ``needs: review`` (written by the gh watcher on
# ``→ sm:design_review``, or by Speaking for stopgap/decide filings). The plan
# body is embedded in the note, so the Review page renders without ``gh``.


def _review_slug(raw: object) -> str:
    return re.sub(r"[^a-z0-9-]", "", str(raw).lower())[:REVIEW_SLUG_MAX]


def _is_review_frontmatter(fm: dict[str, str]) -> bool:
    return (
        fm.get("kind", "").strip().lower() == "decide"
        or fm.get("needs", "").strip().lower() == "review"
    )


def _technical(*links: object) -> list[dict]:
    """``(label, address)`` pairs and ``{label, url}`` → what the page shows at
    its bottom: http(s) only, each address once."""
    out: list[dict] = []
    for ln in links:
        d = ln if isinstance(ln, dict) else {"label": ln[0], "url": ln[1]}  # type: ignore[index]
        if re.match(r"https?://", d["url"] or "", re.I) and all(d["url"] != o["url"] for o in out):
            out.append(d)
    return out


def _bug_page(cfg: Config, report_id: int) -> dict | None:
    """A bug fix that waits for his word, as a review page."""
    bug = read_bug(cfg.status_dir, report_id)
    if bug is None or not bug["pr_url"]:
        return None
    text, links = _gh_links.split(bug["body"])
    summary, more = _gh_links.split(bug["summary"])
    title, _ = _gh_links.split(bug["title"])
    return {
        "kind": "bug",
        "slug": f"bug-{report_id}",
        "title": f"Bug {report_id}: {title}",
        "summary": summary,
        "ask": "Should this fix go in?",
        "approve_does": "The fix goes in and the bug is closed.",
        "changes_does": "The fix goes back to be reworked, with what you wrote.",
        "status": "approved" if bug["approved_at"] else "open",
        "markdown": text,
        "technical": _technical(("The change", bug["pr_url"]), *more, *links),
    }


def _review_todo_page(cfg: Config, todo_id: str) -> dict | None:
    """One line of ``review-todos.jsonl`` as a review page."""
    rows = _review_todos.read_rows(dismissed=read_woy_dismissed(cfg.status_dir))
    r = next((r for r in rows if r["id"] == todo_id), None)
    if r is None:
        return None
    target = r["target"]
    web = re.match(r"https?://", target, re.I) is not None
    github = _gh_links.is_github(target) if web else False
    summary, links = _gh_links.split(r["alice_summary"])
    return {
        "kind": "todo",
        "slug": f"todo-{todo_id}",
        "title": _gh_links.split(r["title"])[0] or "Changes to look at",
        "summary": summary or "Something was written for you to look at.",
        "ask": "Is this all right as it is?",
        "approve_does": "It stays as it is and leaves your list.",
        "changes_does": "It is changed the way you say.",
        "status": "open",
        "link": {"label": "Open it", "url": target} if web and not github else None,
        "markdown": "" if web or not target else f"The file: `{target}`",
        "technical": _technical(*([("Technical details", target)] if github else []), *links),
        "dismiss": r["slug"],
    }


def read_review(cfg: Config, slug: str) -> dict | None:
    """One review page, or ``None``. By slug: a review item, ``bug-<n>``,
    ``todo-<id>``, else a review-shaped note. GitHub links are only ever in
    ``technical``."""
    slug = _review_slug(slug)
    if not slug:
        return None
    item = _review_items.load(cfg.status_dir, slug)
    if item is not None:
        return _review_items.page(item)
    if m := re.fullmatch(r"bug-(\d{1,9})", slug):
        return _bug_page(cfg, int(m[1]))
    if slug.startswith("todo-"):
        return _review_todo_page(cfg, slug[len("todo-"):])
    p = cfg.status_dir / "notes" / f"{slug}.md"
    try:
        text = p.read_text(errors="replace")[:200_000]
        mtime = p.stat().st_mtime
    except OSError:
        return None
    fm, body = parse_frontmatter(text)
    if not _is_review_frontmatter(fm):
        return None
    markdown, links = _gh_links.split(body.strip())
    url = fm.get("url", "")
    main = url if url and not _gh_links.is_github(url) else ""
    return {
        "kind": "note",
        "slug": slug,
        "title": _gh_links.split(fm.get("title", ""))[0] or slug,
        "repo": fm.get("repo", ""),
        "issue": fm.get("issue", ""),
        "url": url,
        "link": {"label": "Open it", "url": main} if re.match(r"https?://", main, re.I) else None,
        "ask": "Should this plan go ahead?",
        "approve_does": "The plan goes ahead.",
        "changes_does": "The plan is changed the way you say, and nothing is built until then.",
        "status": "open",
        "markdown": markdown,
        "technical": _technical(*([(_gh_links.label_for(url), url)] if url and not main else []), *links),
        "updated": mtime,
    }


def list_reviews(cfg: Config) -> list[str]:
    """Slugs of every review-shaped note under ``STATUS_DIR/notes``."""
    notes = cfg.status_dir / "notes"
    if not notes.is_dir():
        return []
    out = []
    for p in sorted(notes.glob("*.md")):
        if p.name.startswith("."):
            continue
        try:
            fm, _ = parse_frontmatter(p.read_text(errors="replace")[:20_000])
        except OSError:
            continue
        if _is_review_frontmatter(fm):
            out.append(p.stem)
    return out


def render_review_surface(
    cfg: Config, *, action: str, review: dict, notes: str
) -> str:
    """Build the ``type: status-review-<action>`` surface document."""
    slug = review["slug"]
    ref = (
        f"{review['repo']}#{review['issue']}"
        if review.get("repo") and review.get("issue")
        else slug
    )
    footer = REVIEW_SPEAKING_FOOTERS[action].format(
        url=cfg.page_url(f"review-{slug}"), ref=ref
    )
    return f"""---
priority: action
type: status-review-{action}
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
detail: status-review-{slug}
source: status-site
page: review-{slug}
review: {slug}
repo: {review.get("repo", "")}
issue: {review.get("issue", "")}
action: {action}
---

# Jason chose to {action.upper()} a plan on the status page

Item: {review["title"]}
Reference: {ref}
Plan link: {review.get("url") or "(none)"}

His notes:
{notes or "(no notes)"}

---
{footer}
"""


def render_item_surface(cfg: Config, *, action: str, item: dict, notes: str) -> str:
    """The ``type: status-review-<action>`` surface for a review item."""
    slug = item["slug"]
    if item.get("kind") == "todo":
        footer = "For Speaking: act on his answer. The line has left his list."
    else:
        footer = REVIEW_ITEM_FOOTERS[action].format(url=cfg.page_url(f"review-{slug}"), slug=slug)
    chose = "APPROVED" if action == "approve" else "ASKED FOR CHANGES TO"
    technical = "\n".join(f"- {t['label']}: {t['url']}" for t in item.get("technical") or []) or "(none)"
    return f"""---
priority: action
type: status-review-{action}
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
detail: status-review-{slug}
source: status-site
page: review-{slug}
review: {slug}
action: {action}
---

# {_owner.name()} {chose} something on {_owner.named("his")} review page

Item: {item["title"]}
He was asked: {item.get("ask") or ""}
Approving does: {item.get("approve_does") or ""}
Technical details:
{technical}

His notes:
{notes or "(no notes)"}

---
{footer}
"""


def _sm_comment_body(action: str, notes: str) -> str | None:
    """Comment body for ``gh issue comment`` or ``None`` if nothing to post.

    Issue #719 contract:

    * ``approve`` → ``[SM] select art=code`` + a note that Jason acted
      from the status-site Review tab.
    * ``reject``  → ``[SM] reject reason=<notes>`` (reason falls back
      to a default phrase when Jason provided no text).
    * ``modify``  → free-form comment with Jason's notes and a footer
      that keeps the issue at ``sm:design_review`` for revision.
    """
    text = notes.strip()
    if action == "approve":
        verb = "[SM] select art=code"
        return f"{verb}\n\nJason approved via status-site Review tab."
    if action == "reject":
        reason = text or "(no reason given)"
        verb = f"[SM] reject reason={reason}"
        return f"{verb}\n\nJason rejected via status-site Review tab."
    if action == "modify":
        return (
            f"{text or '(see status-site Review tab)'}\n\n"
            "(Change request via status-site Review tab — leaving at "
            "sm:design_review for revision.)"
        )
    return None


# Dependency-inject-able; tests patch this to assert the gh invocation
# without shelling out. Takes ``(repo, number, body)`` and returns a
# ``subprocess.CompletedProcess``-ish object; raise on hard failure.
_GhCommentRunner = Callable[[str, int, str], subprocess.CompletedProcess]


def _run_gh_issue_comment(repo: str, number: int, body: str) -> subprocess.CompletedProcess:
    """Default ``gh issue comment`` invoker used by :func:`handle_review_action`."""
    return subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            repo,
            "--body",
            body,
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _post_review_to_gh(
    review: dict,
    action: str,
    notes: str,
    *,
    runner: _GhCommentRunner | None = None,
) -> dict:
    """Post Jason's decision back to GitHub as an SM verb comment.

    Returns ``{"posted": bool, "error": str | None}``. ``posted`` is
    True only on a successful gh invocation; empty repo/issue (non-GH
    review notes), a non-zero gh exit, or a subprocess exception all
    return ``{"posted": False, "error": "<reason>"}``.

    Never raises — the local decision is already recorded; a failed
    comment should not turn a 200 into a 500.
    """
    repo = str(review.get("repo") or "").strip()
    issue = str(review.get("issue") or "").strip()
    if not repo or not issue:
        return {"posted": False, "error": None}  # non-GH review, by design
    body = _sm_comment_body(action, notes)
    if body is None:
        return {"posted": False, "error": f"no body for action {action!r}"}
    try:
        number = int(issue)
    except (TypeError, ValueError):
        return {"posted": False, "error": f"bad issue number {issue!r}"}
    try:
        result = (runner or _run_gh_issue_comment)(repo, number, body)
    except (OSError, subprocess.SubprocessError) as e:
        return {"posted": False, "error": f"gh invocation failed: {e!r}"}
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()[:500]
        return {"posted": False, "error": f"gh returncode={result.returncode}: {err}"}
    return {"posted": True, "error": None}


# ---------------------------------------------------------------- WoY actions
#
# Slice-2 (#881 follow-up). Jason wanted one-click Accept / Reject on
# every item under "Waiting on you". The server does the work the
# frontend can't do safely from the browser: for PR items it shells out
# to ``gh pr merge --squash``; for non-PR items it just records the
# action. In every case it appends a thread message and enqueues a
# dismissal in ``.woy-dismissed.jsonl`` so the next ``/index.md`` render
# drops the item from the Waiting-on-you list. Jason's ``index.md`` is
# never rewritten — the file stays his authored content; dismissal is
# a server-side in-memory overlay.

WOY_ACTIONS = ("accept", "reject")
WOY_DISMISSED_FILE = ".woy-dismissed.jsonl"
# Max dismissal records read from the on-disk log per render. The server
# only cares about ``slug``; the cap is just a defensive bound.
WOY_DISMISSED_MAX = 1000
# Max characters we accept in a /api/woy-steer text payload.
WOY_STEER_MAX = 2000

# ---------------------------------------------------------------- effort level
#
# Slice-effort. Jason picks how much rigor each item deserves — Spike
# (quickest), Prototype, Solid, Autonomous — and the pick travels with
# the item into Alice's turn context as an ``effort=<level>`` header
# line in the reply surface. Precedence: Jason's pick overrides Alice's
# own guess (an internal guess she may have made before he touched the
# picker), so the UI treats this field as authoritative when set.
#
# Storage mirrors ``.woy-dismissed.jsonl``: append-only JSONL in
# ``cfg.status_dir`` with ``{slug, level, ts}`` per line. Last write
# wins on load. Empty / missing / unknown level clears the item back
# to "unset" (no header line emitted to Alice — absence means she can
# guess).
WOY_EFFORT_LEVELS = ("spike", "prototype", "solid", "autonomous")
WOY_EFFORT_FILE = ".woy-effort.jsonl"
# Defensive bound for the on-disk log read per request. Each slug keeps
# only its newest entry in memory, so the cap just limits the IO size.
WOY_EFFORT_MAX = 5000
# Matches ``[scheme://]github.com/<owner>/<repo>/pull/<N>`` anchored
# at either a word boundary or an http(s) scheme. We require the
# scheme or a non-word char preceding ``github.com`` so that
# ``evilgithub.com/x/y/pull/1`` does NOT match, and we stop the
# path with ``(?![A-Za-z0-9._/-])`` so ``…/pull/12345broken`` won't
# be truncated to ``pull/12345``. Owner/repo charset mirrors GitHub.
_PULL_URL_RE = re.compile(
    r"(?:^|(?<=[^A-Za-z0-9._-]))(?:https?://)?github\.com"
    r"/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)(?![A-Za-z0-9_])"
)


# Callable shape for dependency injection in tests.
_GhPrMergeRunner = Callable[[str, int], subprocess.CompletedProcess]


def _run_gh_pr_merge(repo: str, number: int) -> subprocess.CompletedProcess:
    """Default ``gh pr merge --squash`` invoker used by
    :func:`handle_woy_action`. Tests patch this via ``cfg._gh_pr_merge_runner``
    to avoid actually merging anything.
    """
    return subprocess.run(
        [
            "gh",
            "pr",
            "merge",
            str(number),
            "--repo",
            repo,
            "--squash",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _run_gh_pr_status(repo: str, number: int) -> subprocess.CompletedProcess:
    """Fetch a PR's rolled-up status check conclusion. Used to gate
    ``gh pr merge --squash`` so we don't merge a red PR on a repo
    (like ``jcronq/alice``) that has no required-checks protection.
    See ``feedback_gh_auto_merge_no_ci_gate_on_alice``.
    """
    return subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "statusCheckRollup,mergeStateStatus",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _check_pr_ci_green(
    repo: str,
    number: int,
    *,
    runner: Callable[[str, int], subprocess.CompletedProcess] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(green, reason_if_not_green)``.

    Green iff every ``statusCheckRollup`` entry concludes SUCCESS (or
    NEUTRAL / SKIPPED, which GitHub treats as non-blocking). A pending
    IN_PROGRESS / QUEUED check is treated as not-green so Accept
    doesn't silently merge mid-run. An empty rollup is treated as
    green (the PR has no checks at all).
    """
    try:
        res = (runner or _run_gh_pr_status)(repo, number)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"status probe failed: {e!r}"
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:200]
        return False, err or f"gh returncode={res.returncode}"
    try:
        body = json.loads(res.stdout or "{}")
    except ValueError:
        return False, "gh status returned non-JSON"
    rollup = body.get("statusCheckRollup") or []
    if not isinstance(rollup, list):
        return False, "unexpected statusCheckRollup shape"
    red: list[str] = []
    pending: list[str] = []
    for entry in rollup:
        if not isinstance(entry, dict):
            continue
        # CheckRun carries ``conclusion`` + ``status``; StatusContext carries ``state``.
        conclusion = str(entry.get("conclusion") or "").upper()
        state = str(entry.get("state") or "").upper()
        status_ = str(entry.get("status") or "").upper()
        name = str(entry.get("name") or entry.get("context") or "check")
        verdict = conclusion or state
        if status_ and status_ not in ("COMPLETED",) and not conclusion:
            pending.append(name)
            continue
        if verdict in ("", "SUCCESS", "NEUTRAL", "SKIPPED"):
            continue
        red.append(f"{name}:{verdict}")
    if red:
        return False, "red checks: " + ", ".join(red[:4])
    if pending:
        return False, "pending checks: " + ", ".join(pending[:4])
    return True, None


def _detect_pr(text: str) -> tuple[str, int] | None:
    """Return ``(owner_slash_repo, number)`` if ``text`` names a PR, else None.

    We only trust the full URL form — a bare ``#NNN`` is ambiguous
    between issue and PR, and we don't want to silently merge the wrong
    thing. The PR URL may live in the bold title or the description
    tail, so callers concatenate both before calling.
    """
    m = _PULL_URL_RE.search(text or "")
    if not m:
        return None
    owner, repo, num = m.group(1), m.group(2), int(m.group(3))
    return f"{owner}/{repo}", num


# Pages/sections we treat as "Waiting on you" lookup scope. We used to
# scan every ``*.md`` under STATUS_DIR, which meant an identical title
# in ``done-today.md`` could win over the actual WoY item and steer
# Accept to the wrong PR. Restrict to the two places WoY items live.
_WOY_LOOKUP_PAGES = ("waiting-on-you", "index")
_WOY_INDEX_SECTIONS = ("Waiting on you", "waiting on you")


def _find_waiting_item(status_dir: Path, slug: str) -> dict | None:
    """Scan the WoY pages for an item with ``slug``.

    Restricted to ``waiting-on-you.md`` and ``index.md``'s
    ``## Waiting on you`` section. ``waiting-on-you.md`` wins on tie:
    it's the hand-maintained source. Returns
    ``{"slug", "title", "text", "page", "section"}`` or ``None``.
    """
    s = safe_slug(slug)
    if not s:
        return None
    for stem in _WOY_LOOKUP_PAGES:
        p = Path(status_dir) / f"{stem}.md"
        if not p.is_file():
            continue
        try:
            md = p.read_text(errors="replace")
        except OSError:
            continue
        for it in parse_page(md, p.stem):
            if it.slug != s:
                continue
            # On index.md, only accept items that live under the
            # Waiting-on-you section — an identical title in Done-today
            # must not steer Accept to the wrong PR.
            if stem == "index":
                section = (it.section or "").strip()
                if section not in _WOY_INDEX_SECTIONS:
                    continue
            return {
                "slug": it.slug,
                "title": it.title,
                "text": it.text,
                "page": it.page,
                "section": it.section,
            }
    return None


def read_woy_dismissed(status_dir: Path) -> set[str]:
    """Load the set of dismissed slugs from ``.woy-dismissed.jsonl``.

    Append-only JSONL; each entry is at minimum ``{slug, action, ts}``.
    Malformed lines are skipped so a bad write can't poison the whole
    render. Returns an empty set when the file is missing, which is
    the common case on a fresh checkout.
    """
    p = Path(status_dir) / WOY_DISMISSED_FILE
    try:
        lines = p.read_text(errors="replace").splitlines()
    except OSError:
        return set()
    out: set[str] = set()
    for line in lines[-WOY_DISMISSED_MAX:]:
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if not isinstance(v, dict):
            continue
        s = safe_slug(v.get("slug"))
        if s:
            out.add(s)
    return out


def _append_woy_dismissed(status_dir: Path, *, slug: str, action: str) -> None:
    status_dir.mkdir(parents=True, exist_ok=True)
    rec = {"slug": slug, "action": action, "ts": now_iso()}
    with open(status_dir / WOY_DISMISSED_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def read_woy_effort(status_dir: Path) -> dict[str, str]:
    """Load effort levels keyed by slug from ``.woy-effort.jsonl``.

    Append-only JSONL; each entry is at minimum ``{slug, level, ts}``.
    Later lines win so Jason can change his mind — there is no
    separate "clear" verb, we just append ``level=""`` and drop the
    slug on load. Malformed lines are skipped so a bad write can't
    poison the whole load. Missing file → ``{}``.
    """
    p = Path(status_dir) / WOY_EFFORT_FILE
    try:
        lines = p.read_text(errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in lines[-WOY_EFFORT_MAX:]:
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if not isinstance(v, dict):
            continue
        s = safe_slug(v.get("slug"))
        if not s:
            continue
        level = str(v.get("level") or "").strip().lower()
        if level in WOY_EFFORT_LEVELS:
            out[s] = level
        else:
            # Explicit clear (``level=""`` or anything out of band)
            # drops the slug — Alice goes back to guessing.
            out.pop(s, None)
    return out


def _append_woy_effort(status_dir: Path, *, slug: str, level: str) -> None:
    """Append one effort-pick record. ``level`` of ``""`` clears the slug."""
    status_dir.mkdir(parents=True, exist_ok=True)
    rec = {"slug": slug, "level": level, "ts": now_iso()}
    with open(status_dir / WOY_EFFORT_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def _iter_hand_zone_items(md: str):
    """Yield ``(indent, slug, raw_line, title)`` tuples for each
    top-level bold-titled list item in ``md`` — one tuple per matching
    bullet in source order. Honors ``_FENCE_RE`` + ``_LIST_RE`` +
    ``_BOLD_RE`` the same way the dismissal filter does.
    """
    in_fence = False
    for raw in md.splitlines():
        line = raw.expandtabs(4)
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not line.strip():
            continue
        m = _LIST_RE.match(line)
        if not m:
            continue
        indent = len(line) - len(line.lstrip())
        body = m.group(5)
        bold = _BOLD_RE.search(body)
        if not bold:
            continue
        title = re.sub(r"\s+", " ", bold.group("t")).strip()
        slug = _title_slug(title)
        if slug:
            yield indent, slug, raw, title


def filter_dismissed_hand_zone(md: str, dismissed: set[str]) -> str:
    """Drop top-level list items whose bold-title slug is dismissed.

    Walks ``md`` line-by-line (mirroring the tracker's parse rules for
    list-items + code fences). When a list marker opens an item whose
    first bold span slugifies into ``dismissed``, that line and every
    continuation line (more-indented, or a lazy right-after) is
    skipped until a new list item at the same or shallower indent — or
    an unindented paragraph after a blank line — resumes emission.
    Non-list context (headings, prose, code fences) is passed through
    verbatim.
    """
    if not md or not dismissed:
        return md
    out: list[str] = []
    skip_indent: int | None = None  # the marker indent of the item being skipped
    in_fence = False
    blank = False
    for raw in md.splitlines():
        line = raw.expandtabs(4)
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(raw)
            skip_indent = None
            blank = False
            continue
        if in_fence:
            out.append(raw)
            continue
        if not line.strip():
            out.append(raw)
            blank = True
            continue
        indent = len(line) - len(line.lstrip())
        m = _LIST_RE.match(line)
        if m:
            # A new list item. If it's at shallower-or-equal indent to
            # the skipped parent, the skip ends (possibly entering a
            # fresh skip if this item itself is dismissed).
            if skip_indent is not None and indent <= skip_indent:
                skip_indent = None
            # Does this item carry a dismissed bold title?
            body = m.group(5)
            bold = _BOLD_RE.search(body)
            if bold:
                title = re.sub(r"\s+", " ", bold.group("t")).strip()
                if _title_slug(title) in dismissed:
                    skip_indent = indent
                    blank = False
                    continue
            if skip_indent is None:
                out.append(raw)
            blank = False
            continue
        # Non-list line. An unindented paragraph / heading / HTML
        # block always terminates the skip — headings in particular
        # (``## Next section``) are section delimiters and must not
        # be eaten just because they lack a preceding blank line.
        # Anything indented beyond the skipped marker is a
        # continuation of the dismissed item and stays dropped.
        if indent <= (skip_indent if skip_indent is not None else 0) and skip_indent is not None:
            # Heading lines (``#…``) and other non-list block-starts
            # at indent 0 always end the skip; a HEAD_RE check keeps
            # us conservative in case Jason writes a paragraph that
            # happens to be unindented.
            if indent == 0:
                skip_indent = None
            elif blank:
                skip_indent = None
        if skip_indent is None:
            out.append(raw)
        blank = False
    # Preserve a trailing newline when the input had one.
    tail = "\n" if md.endswith("\n") else ""
    return "\n".join(out) + tail


def filter_dismissed_asks(
    rows: list[dict], dismissed: set[str]
) -> list[dict]:
    """Drop asks whose bold-title slug (or ``id``) matches a dismissal.

    Asks are rendered as ``- [ ] <text>`` lines, so we compute the
    slug off their text the same way the tracker does for bold items:
    strip a leading ``**Title**`` wrapper if present, else slug the
    whole line.
    """
    if not rows or not dismissed:
        return rows
    kept: list[dict] = []
    for r in rows:
        if safe_slug(r.get("id") or "") in dismissed:
            continue
        text = str(r.get("text") or "").strip()
        bold = _BOLD_RE.search(text)
        head = bold.group("t") if bold else text
        if head and _title_slug(head) in dismissed:
            continue
        kept.append(r)
    return kept


def needs_approval_slugs(hand_zone_md: str) -> list[str]:
    """Return the slugs of hand-zone items the server flags as one-click
    actionable — today "the title contains a github.com PR URL".

    The list is ordered the same way the items appear in the markdown,
    deduped. An empty hand-zone yields ``[]`` so callers can treat the
    field as always-present on the sections payload.
    """
    out: list[str] = []
    seen: set[str] = set()
    if not hand_zone_md:
        return out
    for _indent, slug, _raw, title in _iter_hand_zone_items(hand_zone_md):
        # We only mark PR-shaped items. Non-PR items keep the
        # expand-to-reply UX but no inline Accept/Reject on the row.
        if _detect_pr(title) is None:
            continue
        if slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
    return out


def handle_woy_action(cfg: "Config", d: dict) -> dict:
    """Validate one Accept / Reject click on a Waiting-on-you item.

    Body: ``{key, slug, action}`` where ``action`` is ``accept`` /
    ``reject``. Behaviour by type:

    - **Accept + PR item**: shell out to ``gh pr merge <N> --repo
      <owner/repo> --squash``. Success posts "Accepted — merged" to
      the item's thread and enqueues dismissal. Failure posts
      "Accept failed — <stderr>" and leaves the item visible.
    - **Accept + non-PR item**: posts "Accepted" and enqueues dismissal.
    - **Reject (any item)**: posts "Rejected" and enqueues dismissal.

    Returns ``{"ok": True, "slug", "action", "dismissed": bool,
    "merged": bool | None, "thread_message": str}`` or raises
    :class:`ReplyError` on client errors.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    action = str(d.get("action", "")).lower()
    if action not in WOY_ACTIONS:
        raise ReplyError(400, "bad action")
    slug_raw = str(d.get("slug", ""))
    slug = safe_slug(slug_raw)
    if not slug:
        raise ReplyError(400, "bad slug")

    item = _find_waiting_item(cfg.status_dir, slug)
    # ``item`` may be None when a page has been edited since the client
    # fetched the slug. We still want Reject to work (Jason's intent is
    # "get this off my list"); Accept-on-PR needs the title/body to
    # find the merge target, so we fail cleanly there.
    is_pr = False
    pr_ref: tuple[str, int] | None = None
    if item is not None:
        probe = f"{item.get('title') or ''} {item.get('text') or ''}"
        pr_ref = _detect_pr(probe)
        is_pr = pr_ref is not None

    merged: bool | None = None
    merge_error: str | None = None
    thread_message: str
    dismissed = False

    # Subprocess shell-outs (gh pr view / gh pr merge) run OUTSIDE
    # cfg.lock: a 60-second gh call must not stall every other
    # handler. We acquire cfg.lock only for the final thread +
    # dismissal file writes.
    if action == "accept" and is_pr and pr_ref is not None:
        repo, number = pr_ref
        # CI gate: ``jcronq/alice`` has no required checks, so a bare
        # ``gh pr merge --squash`` would land broken code if Jason
        # clicked Accept on a red PR. Probe the rollup first and
        # refuse to merge if anything's red or still running.
        status_runner = getattr(cfg, "_gh_pr_status_runner", None)
        green, status_reason = _check_pr_ci_green(
            repo, number, runner=status_runner
        )
        if not green:
            merged = False
            merge_error = status_reason or "CI not green"
        else:
            runner = getattr(cfg, "_gh_pr_merge_runner", None) or _run_gh_pr_merge
            try:
                result = runner(repo, number)
            except (OSError, subprocess.SubprocessError) as e:
                merged = False
                merge_error = f"gh invocation failed: {e!r}"
            else:
                if result.returncode == 0:
                    merged = True
                    stdout = (result.stdout or "").strip()[:200]
                    thread_message = (
                        "Accepted — merged" + (f" ({stdout})" if stdout else "")
                    )
                else:
                    merged = False
                    err = (result.stderr or result.stdout or "").strip()[:500]
                    merge_error = (
                        err or f"gh returncode={result.returncode}"
                    )
        with cfg.lock:
            if merged is True:
                append_thread(
                    cfg,
                    slug,
                    {
                        "from": "alice",
                        "at": now_iso(),
                        "text": thread_message,
                        "action": "accept",
                    },
                )
                _append_woy_dismissed(cfg.status_dir, slug=slug, action=action)
                dismissed = True
            else:
                thread_message = f"Accept failed — {merge_error or 'unknown error'}"
                append_thread(
                    cfg,
                    slug,
                    {
                        "from": "alice",
                        "at": now_iso(),
                        "text": thread_message,
                        "action": "accept",
                        "ok": False,
                    },
                )
                # Keep the item visible on the list so Jason can retry.
                dismissed = False
    else:
        thread_message = "Accepted" if action == "accept" else "Rejected"
        with cfg.lock:
            append_thread(
                cfg,
                slug,
                {
                    "from": "alice",
                    "at": now_iso(),
                    "text": thread_message,
                    "action": action,
                },
            )
            _append_woy_dismissed(cfg.status_dir, slug=slug, action=action)
            dismissed = True

    # If the slug maps to a ``kind=woy`` SM task, mirror the chip click
    # into the task store so the structured source agrees with the
    # dismissal overlay on the next tick. Failures here must not break
    # the HTTP response — the dismissal is already recorded.
    woy_task_outcome: Optional[dict] = None
    if dismissed:
        try:
            woy_task_outcome = _maybe_close_woy_task(
                slug=slug, chip_action=action, actor="jason"
            )
        except Exception as e:  # noqa: BLE001 — never block the response
            woy_task_outcome = {"error": f"task mirror failed: {e!r}"}

    resp: dict = {
        "ok": True,
        "slug": slug,
        "action": action,
        "dismissed": dismissed,
        "thread_message": thread_message,
        "is_pr": is_pr,
    }
    if merged is not None:
        resp["merged"] = merged
    if merge_error:
        resp["error"] = merge_error
    if woy_task_outcome:
        resp["woy_task"] = woy_task_outcome
    return resp


# ------------------------------------------------------------------ WoY task actions
#
# The dedicated ``/api/woy/action`` endpoint handles the three
# accept_descriptor actions attached to structured ``kind=woy`` task
# rows: ``task-close`` / ``task-snooze`` / ``task-reject``. Lives
# alongside the markdown-zone ``/api/woy-action`` handler above so
# both call sites share the dismissal + thread-append plumbing.


WOY_TASK_ACTIONS = ("task-close", "task-snooze", "task-reject")

#: Default snooze window — "tomorrow 09:00 in the container-local
#: timezone". Keeps the semantic simple: a snooze pushes the item off
#: today's list without auto-expiring too aggressively. Jason can
#: still call ``task snooze`` with a custom ``--until`` for anything
#: more exotic.
_DEFAULT_SNOOZE_HOUR = 9


def _default_snooze_until(now: Optional[datetime] = None) -> str:
    """ISO-8601 ``snooze_until`` for a "snooze till tomorrow 9am" click.

    ``tomorrow`` is relative to the container clock; the frontend
    chip's explanatory text should match. Returned string carries a
    numeric timezone offset (``-05:00`` style), never ``Z`` — same
    as the rest of the task store.
    """
    base = (now or datetime.now()).astimezone()
    # "Tomorrow at 09:00 local" — if it's already past 9 am today
    # we still roll to tomorrow (snoozing BACK to this morning is a
    # no-op).
    tomorrow = (base + timedelta(days=1)).replace(
        hour=_DEFAULT_SNOOZE_HOUR, minute=0, second=0, microsecond=0
    )
    return tomorrow.isoformat(timespec="seconds")


def _woy_tasks_root() -> Path:
    return _tasks_dir()


def _resolve_woy_slug_to_task_id(slug: str) -> Optional[str]:
    """Walk the task store for a kind=woy task whose title slug matches."""
    return _woy_tasks.slug_to_task_id(_woy_tasks_root(), slug)


def _maybe_close_woy_task(
    *, slug: str, chip_action: str, actor: str
) -> Optional[dict]:
    """Mirror a markdown-zone accept/reject into the task store.

    Returns a dict describing what happened (task_id + outcome) when
    the slug matched a kind=woy task; ``None`` when the slug didn't
    resolve or chip_action wasn't accept/reject. Exceptions propagate —
    the caller wraps them in a best-effort try/except because the
    thread/dismissal write is already committed.
    """
    task_id = _resolve_woy_slug_to_task_id(slug)
    if not task_id:
        return None
    outcome = {"accept": "done", "reject": "rejected"}.get(chip_action)
    if outcome is None:
        return {"task_id": task_id, "skipped": chip_action}
    from alice_forge.task_store import TaskStore as _TS

    store = _TS(_woy_tasks_root())
    record = store.woy_close(
        task_id, outcome=outcome, actor=actor, reason=f"WoY chip: {chip_action}"
    )
    return {"task_id": task_id, "outcome": record.status}


def handle_woy_task_action(cfg: "Config", d: dict) -> dict:
    """Execute a ``task-close`` / ``task-snooze`` / ``task-reject`` descriptor.

    Body: ``{key, action, (task_id|slug), [until]}``. ``action`` must
    be one of :data:`WOY_TASK_ACTIONS`; ``task-snooze`` honours an
    optional ``until`` ISO-8601 override, otherwise defaults to
    tomorrow 09:00 local.

    Either ``task_id`` (``task-NNNN`` shape) or ``slug`` (the WoY row
    slug, matching :func:`status_site.history.title_slug` on
    ``"{verb} {target}"``) may be supplied; ``slug`` is the shape the
    Overview chip DOM carries. Supplying both is allowed; ``task_id``
    wins (chip renderer may embed both for robustness).

    Authenticated against ``cfg.key`` — the shared reply key the Chat
    tab and the ``/api/woy-action`` endpoint already use. Writes the
    transition into the backing task AND appends a thread entry under
    the task's WoY slug so the item timeline stays coherent.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    action = str(d.get("action", "")).lower()
    if action not in WOY_TASK_ACTIONS:
        raise ReplyError(400, "bad action")
    task_id_raw = str(d.get("task_id") or "").strip()
    slug_raw = str(d.get("slug") or "").strip()
    if not task_id_raw and slug_raw:
        # Slug → task_id lookup — chip renderer POSTs slug-only.
        resolved = _resolve_woy_slug_to_task_id(safe_slug(slug_raw))
        if not resolved:
            raise ReplyError(404, "slug did not resolve to a kind=woy task")
        task_id_raw = resolved
    if not task_id_raw:
        raise ReplyError(400, "missing task_id or slug")
    # Shape guard: `task-NNNN` style ids only.
    if not re.match(r"^task-\d{4,}$", task_id_raw):
        raise ReplyError(400, "bad task_id")

    from alice_forge.task_store import (
        TaskNotFound as _TNF,
        TaskStore as _TS,
        TaskStoreError as _TSErr,
    )

    store = _TS(_woy_tasks_root())
    try:
        record = store.load(task_id_raw)
    except _TNF:
        raise ReplyError(404, "task not found")
    if (record.kind or "").lower() != "woy":
        raise ReplyError(409, "task is not kind=woy")

    verb = (record.verb or "").strip()
    target = (record.target or "").strip()
    title_text = " ".join(b for b in [verb, target] if b).strip() or record.title
    slug = _title_slug(title_text) if title_text else safe_slug(task_id_raw)

    try:
        if action == "task-close":
            updated = store.woy_close(
                task_id_raw, outcome="done", actor="jason",
                reason="WoY descriptor: task-close",
            )
            thread_message = "Done"
            payload_outcome = {
                "task_id": task_id_raw, "outcome": updated.status,
            }
            dismiss = True
        elif action == "task-reject":
            updated = store.woy_close(
                task_id_raw, outcome="rejected", actor="jason",
                reason="WoY descriptor: task-reject",
            )
            thread_message = "Rejected"
            payload_outcome = {
                "task_id": task_id_raw, "outcome": updated.status,
            }
            dismiss = True
        else:  # task-snooze
            raw_until = str(d.get("until") or "").strip()
            until = raw_until or _default_snooze_until()
            updated = store.snooze(
                task_id_raw, until=until, actor="jason",
                reason="WoY descriptor: task-snooze",
            )
            thread_message = f"Snoozed until {until}"
            payload_outcome = {
                "task_id": task_id_raw,
                "outcome": "snoozed",
                "snooze_until": until,
            }
            # Snooze dismisses too so the item hides immediately; the
            # next render will re-filter by snooze_until anyway, but
            # the overlay keeps the chip from bouncing back on a
            # fast Overview refresh before the FS write propagates.
            dismiss = True
    except _TSErr as exc:
        raise ReplyError(400, str(exc))

    with cfg.lock:
        append_thread(
            cfg,
            slug,
            {
                "from": "jason",
                "at": now_iso(),
                "text": thread_message,
                "action": action,
                "task_id": task_id_raw,
            },
        )
        if dismiss:
            _append_woy_dismissed(cfg.status_dir, slug=slug, action=action)

    resp = {
        "ok": True,
        "slug": slug,
        "task_id": task_id_raw,
        "action": action,
        "dismissed": dismiss,
        "thread_message": thread_message,
        **payload_outcome,
    }
    return resp


def handle_woy_steer(cfg: "Config", d: dict) -> dict:
    """Append a steering note to a WoY item's thread. Non-dismissing.

    Body: ``{key, slug, text}``. The steer appears in the item's
    timeline as ``Steer: <text>`` from Jason. The dispatcher wiring
    that reads these and nudges an in-flight bg-task lives in
    alice-mind; this endpoint is the stable landing pad.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    slug_raw = str(d.get("slug", ""))
    slug = safe_slug(slug_raw)
    if not slug:
        raise ReplyError(400, "bad slug")
    text = str(d.get("text") or "").strip()
    if not text:
        raise ReplyError(400, "empty text")
    if len(text) > WOY_STEER_MAX:
        raise ReplyError(413, f"text over {WOY_STEER_MAX} chars")

    with cfg.lock:
        append_thread(
            cfg,
            slug,
            {
                "from": "jason",
                "at": now_iso(),
                "text": f"Steer: {text}",
                "action": "steer",
            },
        )
    return {"ok": True, "slug": slug, "action": "steer"}


# Max characters accepted in a /api/steer text payload. Matches
# WOY_STEER_MAX so Jason gets consistent limits across steering surfaces.
SUBAGENT_STEER_MAX = 2000
# Max length of a task_id in /api/steer. The SM schema is ``task-NNNN``
# but we accept a bit of slack for display suffixes (e.g. ``task-1025-alt``).
SUBAGENT_STEER_TASK_MAX = 40
# Matches the shape ``task-NNNN`` (1+ digits). SM v2 tasks mint 4-digit ids
# today but the schema doesn't enforce a minimum width — ``task-1`` is a
# legal id early in the counter sequence (and used heavily in tests).
_STEER_TASK_RE = re.compile(r"^task-\d{1,10}$")


def _render_steer_surface(
    cfg: "Config",
    *,
    task_id: str,
    text: str,
) -> str:
    """Build the ``type: status-steer`` surface Speaking consumes.

    Speaking's intake loop picks this up and routes the ``text`` to
    ``SendMessage(to=task_id, message=text)`` — the Claude Code Remote
    Control primitive. Status-site stays stdlib-only (it can't call the
    SDK itself), so the surface-drop is the stable landing pad.
    """
    return f"""---
priority: action
type: status-steer
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
detail: status-steer-{task_id}
source: status-site
task_id: {task_id}
---

# Jason steered a sub-agent from the status page

Target sub-agent: {task_id}
Steer message (route via SendMessage(to={task_id}, message=...)):

{text}
"""


def handle_steer(cfg: "Config", d: dict) -> dict:
    """Route a Jason-authored steer message to a Remote-Control sub-agent.

    Body: ``{key, task_id, text}``.

    Design: ``cortex-memory/designs/2026-11-24-subagent-driven-running-now.md``
    §7.6. The in-process SDK call to
    ``SendMessage(to=task_id, message=text)`` lives in Speaking's own
    harness — the status-site container is stdlib-only alpine and can't
    reach claude_agent_sdk. We honour that by writing a
    ``type: status-steer`` surface into SURFACE_DIR so Speaking's intake
    loop reads it and makes the call inside a turn (where SendMessage is
    available). The response shape is ``{ok: true, task_id, dropped: <path>}``
    on success; the UI surfaces ``{ok: false, error}`` on validation /
    IO failures. Steer surfaces do NOT trigger a reply back to Jason —
    the running-now row refreshes on the next SSE tick.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    task_id_raw = str(d.get("task_id") or "").strip()[:SUBAGENT_STEER_TASK_MAX]
    if not _STEER_TASK_RE.match(task_id_raw):
        raise ReplyError(400, "bad task_id")
    text = str(d.get("text") or d.get("message") or "").strip()
    if not text:
        raise ReplyError(400, "empty text")
    if len(text) > SUBAGENT_STEER_MAX:
        raise ReplyError(413, f"text over {SUBAGENT_STEER_MAX} chars")

    doc = _render_steer_surface(cfg, task_id=task_id_raw, text=text)
    with cfg.lock:
        cfg.surface_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{time.strftime('%Y-%m-%dT%H-%M-%S')}-status-steer-{task_id_raw}.md"
        tmp = cfg.surface_dir / f".tmp-steer-{os.getpid()}-{time.time_ns()}"
        try:
            tmp.write_text(doc)
        except OSError as exc:
            raise ReplyError(500, f"write failed: {exc}") from exc
        dest = cfg.surface_dir / fname
        n = 1
        while dest.exists():
            n += 1
            dest = cfg.surface_dir / fname.replace(".md", f"-{n}.md")
        try:
            os.rename(tmp, dest)
        except OSError as exc:
            raise ReplyError(500, f"rename failed: {exc}") from exc
    return {"ok": True, "task_id": task_id_raw, "dropped": dest.name}


def handle_review_todo_click(cfg: "Config", d: dict) -> dict:
    """Slice review-TODO: record a click-through as a dismissal.

    Body: ``{key, slug}``. The frontend fires this when Jason opens
    the ``target`` of a review-TODO (vault file / PR / email draft
    URL). We write the slug into ``.woy-dismissed.jsonl`` so the next
    render drops the row and record a thread entry so the timeline
    shows ``Reviewed — opened <target>``. Response includes the slug
    + ``{dismissed: True}``.

    Opening the target itself is the frontend's job (``target_blank``
    link next to the title); this endpoint is the backend
    acknowledgement. We intentionally do not require the target in
    the request — slug-only matches Slice-2's dismissal contract.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    slug_raw = str(d.get("slug", ""))
    slug = safe_slug(slug_raw)
    if not slug:
        raise ReplyError(400, "bad slug")
    with cfg.lock:
        append_thread(
            cfg,
            slug,
            {
                "from": "jason",
                "at": now_iso(),
                "text": "Reviewed — opened target",
                "action": "review-todo-click",
            },
        )
        _append_woy_dismissed(
            cfg.status_dir, slug=slug, action="review-todo-click"
        )
    return {"ok": True, "slug": slug, "dismissed": True}


def handle_effort_action(cfg: "Config", d: dict) -> dict:
    """Persist Jason's effort pick for a Waiting-on-you item.

    Body: ``{key, slug, level}`` where ``level`` is one of
    :data:`WOY_EFFORT_LEVELS` or the empty string / ``null`` to clear
    the slug back to "unset" (Alice resumes her own guess).

    Precedence rule is server-silent: this endpoint just records the
    pick. The precedence ("Jason > Alice's guess") is enforced in
    :func:`render_surface`, which prepends ``effort=<level>`` only
    when the slug has a level set, suppressing whatever internal
    guess Alice might otherwise have reached for.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    slug_raw = str(d.get("slug", ""))
    slug = safe_slug(slug_raw)
    if not slug:
        raise ReplyError(400, "bad slug")
    # Accept "" / None / absent as the clear verb; anything else must
    # be one of WOY_EFFORT_LEVELS. We treat an unknown level as a
    # client bug rather than silently clearing — easier to notice.
    raw_level = d.get("level", "")
    if raw_level is None:
        level = ""
    else:
        level = str(raw_level).strip().lower()
    if level and level not in WOY_EFFORT_LEVELS:
        raise ReplyError(400, "bad level")

    with cfg.lock:
        _append_woy_effort(cfg.status_dir, slug=slug, level=level)
    return {"ok": True, "slug": slug, "level": level}


# ---------------------------------------------------------------- stage timeline
#
# Slice-timeline. Each Waiting-on-you / In-flight item earns five dots
# (design → build → review → check → merge) inside its expanded card.
# Dots light up when a run attaches to a stage; grey when no run has
# touched it. The attribution layer is in :mod:`status_site.stage_runs`
# — this endpoint is the authenticated write edge and the read edge
# that the frontend ``TimelineDots`` hits on open + refresh.


def handle_stage_run(cfg: "Config", d: dict) -> dict:
    """Append one stage-run record for an item.

    Body: ``{key, item_slug, stage, status[, task_id, started_at, ended_at,
    summary]}``. ``stage`` must be one of :data:`stage_runs.STAGES`;
    ``status`` one of :data:`stage_runs.STATUSES`. ``started_at`` defaults
    to now; ``ended_at`` of ``null`` or absent means the run is still
    in-flight. A follow-up POST with the same ``task_id`` closes the run
    (last write wins at read time).

    Returns the normalised record so the caller can log exactly what
    landed on disk. Rejects malformed bodies with 400 / unauthenticated
    callers with 403 — same gate as :func:`handle_effort_action`.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    item_slug_raw = str(d.get("item_slug", ""))
    item_slug = _stage_runs.safe_slug(item_slug_raw)
    if not item_slug:
        raise ReplyError(400, "bad item_slug")
    try:
        stage = _stage_runs.validate_stage(d.get("stage"))
        status = _stage_runs.validate_status(d.get("status"))
    except ValueError as e:
        raise ReplyError(400, str(e)) from None
    task_id = str(d.get("task_id") or "")
    started_at = str(d.get("started_at") or "") if d.get("started_at") else ""
    ended_raw = d.get("ended_at")
    if ended_raw is None:
        ended_at: str | None = None
    elif isinstance(ended_raw, str):
        ended_at = ended_raw.strip() or None
    else:
        raise ReplyError(400, "bad ended_at")
    summary = str(d.get("summary") or "")

    with cfg.lock:
        rec = _stage_runs.append_stage_run(
            cfg.status_dir,
            item_slug=item_slug,
            stage=stage,
            status=status,
            task_id=task_id,
            started_at=started_at,
            ended_at=ended_at,
            summary=summary,
        )
    return {"ok": True, "record": rec.to_json()}


def read_item_timeline(status_dir: Path, slug: str) -> dict:
    """Thin wrapper so the HTTP handler stays small (and testable)."""
    return _stage_runs.aggregate_timeline(status_dir, slug)


def read_bug(status_dir: Path, report_id: int) -> dict | None:
    """One bug's frontmatter projection, or ``None`` if the file is missing.

    Mirrors :func:`read_review` for ``waiting-on-review`` bugs — each
    tile has a ``bug-<N>.md`` detail file with ``status`` / ``pr_url``
    frontmatter already produced by the dispatcher. We re-read it on
    every action so stale on-disk edits don't ship wrong semantics
    (pr_url may have been cleared by a concurrent writer).
    """
    try:
        rid = int(report_id)
    except (TypeError, ValueError):
        return None
    p = status_dir / f"bug-{rid}.md"
    try:
        text = p.read_text(errors="replace")[:200_000]
    except OSError:
        return None
    fm, body = parse_frontmatter(text)
    title = (fm.get("title") or "").strip() or _bug_title_from_heading(body, rid)
    return {
        "report_id": rid,
        "title": title,
        "status": (fm.get("status") or "").strip().lower(),
        "pr_url": (fm.get("pr_url") or "").strip(),
        "repo": (fm.get("repo") or "").strip(),
        "summary": (fm.get("summary") or "").strip(),
        "approved_at": (fm.get("approved_at") or "").strip(),
        "body": body.strip(),
    }


def render_bug_action_surface(
    cfg: Config, *, action: str, bug: dict, notes: str
) -> str:
    """Build the ``type: status-bug-<action>`` surface document.

    Mirrors :func:`render_review_surface`: a Speaking-targeted markdown
    note carrying the action + context + Jason's optional notes. The
    footer tells Speaking exactly what to execute on GitHub.
    """
    report_id = bug["report_id"]
    pr_url = bug.get("pr_url") or "(none)"
    footer = BUG_SPEAKING_FOOTERS[action].format(
        url=cfg.page_url("bugs"), report_id=report_id, pr_url=pr_url
    )
    return f"""---
priority: action
type: status-bug-{action}
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
detail: status-bug-{report_id}
source: status-site
page: bugs
report_id: {report_id}
pr_url: {bug.get("pr_url", "")}
action: {action}
---

# Jason chose to {action.upper()} a bug-fix on the Bugs page

Item: bug-{report_id} — {bug.get("title") or ""}
PR: {pr_url}

His notes:
{notes or "(no notes)"}

---
{footer}
"""


def handle_bug_action(cfg: Config, d: dict) -> dict:
    """Validate one Approve / Deny click on a waiting-on-review bug tile.

    Mirrors :func:`handle_review_action`: key-authed, writes a Speaking
    surface into ``SURFACE_DIR``. The bug file itself is left alone —
    the item stays in ``waiting-on-review`` until Speaking merges /
    rejects on GitHub and updates the bug's frontmatter. Only bugs
    with a ``pr_url`` (i.e. actually in the waiting-on-review bucket)
    are actionable; anything else is a 400 so a stale client can't
    approve a bug that's no longer waiting.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    action = str(d.get("action", "")).lower()
    if action not in BUG_ACTIONS:
        raise ReplyError(400, "bad action")
    raw_id = d.get("report_id")
    try:
        report_id = int(raw_id)
    except (TypeError, ValueError):
        raise ReplyError(400, "bad report_id") from None
    bug = read_bug(cfg.status_dir, report_id)
    if bug is None:
        raise ReplyError(404, "no such bug")
    if not bug.get("pr_url"):
        raise ReplyError(400, "bug is not waiting on review")
    notes = str(d.get("notes", "")).strip()[:MAX_TEXT]

    doc = render_bug_action_surface(cfg, action=action, bug=bug, notes=notes)
    with cfg.lock:
        cfg.surface_dir.mkdir(parents=True, exist_ok=True)
        fname = (
            f"{time.strftime('%Y-%m-%dT%H-%M-%S')}-status-bug-{action}-"
            f"{report_id}.md"
        )
        tmp = cfg.surface_dir / f".tmp-bug-{os.getpid()}-{time.time_ns()}"
        tmp.write_text(doc)
        dest = cfg.surface_dir / fname
        n = 1
        while dest.exists():
            n += 1
            dest = cfg.surface_dir / fname.replace(".md", f"-{n}.md")
        os.rename(tmp, dest)

        # Approve additionally stamps ``approved_at`` into the bug file
        # so ``collect_bugs`` stops promoting it back to
        # ``waiting-on-review`` on the next pass. Reject leaves the
        # file untouched — the surface alone tells Speaking to bounce
        # the PR. Done under the same ``cfg.lock`` as the surface
        # write so a reader can't race onto a torn frontmatter.
        if action == "approve":
            bug_path = cfg.status_dir / f"bug-{report_id}.md"
            try:
                bug_text = bug_path.read_text(errors="replace")
            except OSError:
                bug_text = None
            if bug_text is not None:
                fm, body = parse_frontmatter(bug_text)
                fm["approved_at"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                bug_path.write_text(_render_frontmatter(fm, body))

    return {"ok": True, "action": action, "report_id": report_id}


def _drop_review_surface(cfg: Config, action: str, slug: str, doc: str) -> None:
    """Hand one answer to Speaking. The caller holds ``cfg.lock``."""
    cfg.surface_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{time.strftime('%Y-%m-%dT%H-%M-%S')}-status-review-{action}-{slug}.md"
    tmp = cfg.surface_dir / f".tmp-review-{os.getpid()}-{time.time_ns()}"
    tmp.write_text(doc)
    dest = cfg.surface_dir / fname
    n = 1
    while dest.exists():
        n += 1
        dest = cfg.surface_dir / fname.replace(".md", f"-{n}.md")
    os.rename(tmp, dest)


def handle_review_action(cfg: Config, d: dict) -> dict:
    """Validate one Approve / Modify / Reject click and drop its surface.

    Mirrors ``handle_reply``: key-authed, writes into ``SURFACE_DIR`` for
    Speaking. A review item (``status-review``) records the answer and leaves
    his list; ``rev`` in the body is the version he was looking at, so he can't
    approve one he hasn't seen. A bug fix goes through :func:`handle_bug_action`.
    A plan note is left alone.

    Issue #719: for GH-issue-backed reviews the decision is also
    posted directly to the originating issue as an SM verb comment.
    The comment failure is non-fatal — the surface and local record
    still succeed.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    action = str(d.get("action", "")).lower()
    if action not in REVIEW_ACTIONS:
        raise ReplyError(400, "bad action")
    review = read_review(cfg, str(d.get("slug", "")))
    if review is None:
        raise ReplyError(404, "no such review")
    notes = str(d.get("notes", "")).strip()[:MAX_TEXT]
    if action == "modify" and not notes:
        raise ReplyError(400, "say what to change")

    if review["kind"] == "bug":
        if review["status"] != "open":
            raise ReplyError(409, "this one is already settled")
        verb = "approve" if action == "approve" else "reject"
        handle_bug_action(
            cfg, {**d, "action": verb, "report_id": review["slug"][len("bug-"):], "notes": notes}
        )
        return {"ok": True, "action": action, "slug": review["slug"]}
    if review["kind"] in ("item", "todo") and action == "reject":
        raise ReplyError(400, "bad action")
    if review["kind"] == "item":
        def deliver(item: dict) -> None:
            _drop_review_surface(cfg, action, item["slug"], render_item_surface(cfg, action=action, item=item, notes=notes))

        try:
            with cfg.lock:
                item = _review_items.answer(cfg.status_dir, review["slug"], action, notes, d.get("rev"), deliver)
        except _review_items.ItemError as e:
            raise ReplyError(409, str(e)) from None
        return {"ok": True, "action": action, "slug": item["slug"], "status": item["status"]}

    with cfg.lock:
        if review["kind"] == "todo":
            doc = render_item_surface(cfg, action=action, item=review, notes=notes)
            _append_woy_dismissed(cfg.status_dir, slug=review["dismiss"], action=f"review-{action}")
        else:
            doc = render_review_surface(cfg, action=action, review=review, notes=notes)
        _drop_review_surface(cfg, action, review["slug"], doc)
    if review["kind"] == "todo":
        return {"ok": True, "action": action, "slug": review["slug"]}

    gh_result = _post_review_to_gh(
        review, action, notes, runner=getattr(cfg, "_gh_comment_runner", None)
    )
    resp: dict = {"ok": True, "action": action, "slug": review["slug"]}
    if gh_result.get("posted"):
        resp["gh_posted"] = True
    elif gh_result.get("error"):
        resp["gh_error"] = gh_result["error"]
    return resp


def list_pages(cfg: Config) -> list[str]:
    """Slugs of every top-level markdown page (detail pages included)."""
    return sorted(
        p.stem for p in cfg.status_dir.glob("*.md") if not p.name.startswith(".")
    )


def handle_presence(cfg: Config, d: dict) -> dict:
    """Record a presence heartbeat.

    Body: ``{"key": "<shared>", "focused": bool}``.
    Returns the detailed snapshot — the caller already proved
    knowledge of the key via the body, so adding ``focused_within_s``
    to the response is no new exposure and helps the client
    sanity-check that its heartbeat advanced the stamp as expected.
    """
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    focused_raw = d.get("focused", False)
    if not isinstance(focused_raw, bool):
        raise ReplyError(400, "bad focused")
    cfg.presence.record(focused=focused_raw)
    snap = cfg.presence.snapshot(detailed=True)
    snap["ok"] = True
    return snap


def handle_page_visibility(cfg: Config, d: dict) -> dict:
    """Dismiss or restore a nav tab: sets/clears "hidden" on its pages.json entry."""
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    slug = re.sub(r"[^a-z0-9-]", "", str(d.get("slug", "")).lower())[:40]
    action = str(d.get("action", "dismiss"))
    if not slug or slug == "index":
        raise ReplyError(400, "that tab can't be dismissed")
    if action not in ("dismiss", "restore", "open"):
        raise ReplyError(400, "bad action")
    path = cfg.status_dir / "pages.json"
    with cfg.lock:
        try:
            pages = json.loads(path.read_text())
        except (OSError, ValueError):
            raise ReplyError(500, "pages.json unreadable") from None
        hit = False
        for p in pages:
            if isinstance(p, dict) and p.get("slug") == slug:
                hit = True
                if action == "dismiss":
                    p["hidden"] = True
                else:
                    p.pop("hidden", None)
        if not hit and action == "open":
            md = cfg.status_dir / f"{slug}.md"
            if not md.is_file():
                raise ReplyError(404, "no such page")
            title = slug.replace("-", " ").capitalize()
            for line in md.read_text().splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()[:60]
                    break
            pages.append({"slug": slug, "title": title})
            hit = True
        elif hit and action == "open":
            for p in pages:
                if isinstance(p, dict) and p.get("slug") == slug:
                    p.pop("hidden", None)
        if not hit:
            raise ReplyError(404, "no such tab")
        tmp = path.with_name(".pages.json.tmp")
        tmp.write_text(json.dumps(pages, indent=1) + "\n")
        os.replace(tmp, path)
    return {"ok": True, "slug": slug, "hidden": action == "dismiss", "pages": pages}


WAITING_ORDER_MAX = 500
WAITING_SLUG_RE = re.compile(r"[a-z0-9-]{1,60}")


def read_waiting_order(cfg: Config) -> list[str]:
    try:
        data = json.loads(cfg.waiting_order.read_text())
    except (OSError, ValueError):
        return []
    order = data.get("order") if isinstance(data, dict) else None
    if not isinstance(order, list):
        return []
    return [s for s in order if isinstance(s, str) and WAITING_SLUG_RE.fullmatch(s)]


def handle_waiting_order(cfg: Config, d: dict) -> dict:
    """Persist the drag-sorted slug sequence for the "Waiting on you" list."""
    if not isinstance(d, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(d.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    order = d.get("order")
    if not isinstance(order, list) or len(order) > WAITING_ORDER_MAX:
        raise ReplyError(400, "bad order")
    clean: list[str] = []
    for s in order:
        if not isinstance(s, str) or not WAITING_SLUG_RE.fullmatch(s):
            raise ReplyError(400, "bad slug in order")
        if s not in clean:
            clean.append(s)
    path = cfg.waiting_order
    with cfg.lock:
        tmp = path.with_name(".waiting-order.json.tmp")
        tmp.write_text(json.dumps({"order": clean}) + "\n")
        os.replace(tmp, path)
    return {"ok": True, "order": clean}


# ---------------------------------------------------------------- Phase 2 Todo routes
#
# Agent UI port, Phase 2 backend: four POST endpoints the P2 frontend
# calls to mutate per-item TODO state. Each one maps to a write on
# ``asks.jsonl`` / per-thread file / ``.woy-effort.jsonl`` and (when
# the broadcaster is wired) fans a ``todo.upsert`` / ``todo.removed``
# / ``thread.message`` event to every open SSE connection.
#
# Routes live on the dynamic path pattern ``/api/todos/<id>/<action>``
# so the Phase 2 frontend can address a TODO by its ask id without
# having to carry it in the body. Idempotency per
# ``(id, messageId)`` for the ``/messages`` endpoint is the only
# non-obvious semantic — a dup write is a no-op on disk and emits no
# event. The other three routes are idempotent by construction (last
# write wins for effort; resolve on an already-resolved record is a
# no-op; reopen on an open record ditto).

_TODO_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TODO_ROUTE_RE = re.compile(
    r"^/api/todos/(?P<id>[A-Za-z0-9_-]{1,64})/(?P<action>effort|messages|resolve|reopen|snooze)$"
)
# Messages route cap: match ``MAX_TEXT`` so a Phase 2 reply has the
# same length budget as a Phase 1 ``/api/reply`` post.
TODO_MESSAGE_MAX_TEXT = MAX_TEXT
# Idempotency cap: track the most recent N messageIds per thread so
# a retried POST doesn't double-append. Small — the frontend only
# retries on failure, so a dozen keys per thread is plenty.
TODO_MESSAGE_ID_MAX = 128
# Legal effort body values. ``null`` clears the slug (matches
# ``shared/src/effort.ts``'s ``SetEffortBody``).
TODO_EFFORT_LEVELS = {1, 2, 3, 4}
# Level → word label so the existing ``.woy-effort.jsonl`` schema
# (which stores words) stays the single source of truth.
_EFFORT_LEVEL_TO_WORD = {1: "spike", 2: "prototype", 3: "solid", 4: "autonomous"}
TODO_RESOLUTIONS = ("resolved", "dismissed")


def _write_asks_atomic(path: Path, records: list[dict]) -> None:
    """Rewrite ``asks.jsonl`` atomically (used by resolve / reopen).

    Mirrors ``cli._write_asks`` — same sort-keys-on-write + atomic
    rename so a crash mid-write doesn't truncate the file. ``cli.py``
    keeps its private helper to avoid an import cycle with this module.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        for r in records:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    # This container runs as root but ``asks.jsonl`` is shared with the
    # uid-1000 ``waiting-ask`` CLI, which appends to it — keep the
    # existing mode and hand the file to the dir's owner so a console
    # Done/Snooze never leaves a root-owned ledger behind.
    with contextlib.suppress(FileNotFoundError):
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
    if os.geteuid() == 0:
        owner = os.stat(path.parent)
        os.chown(tmp, owner.st_uid, owner.st_gid)
    tmp.replace(path)


def _read_thread(cfg: Config, tid: str) -> list[dict]:
    """Return the thread file as a list of messages (empty on missing)."""
    return read_threads(cfg).get(tid, [])


def _publish_todo_event(cfg: Config, ev: dict) -> None:
    """Fan one Agent UI event to every open SSE subscriber.

    Silently drops when the broadcaster isn't wired (tests that don't
    spin one up). Never raises — the HTTP response must land even if
    the fanout fails.
    """
    bc = cfg.broadcaster
    if bc is None:
        return
    try:
        bc.publish_event(ev)
    except Exception as e:  # noqa: BLE001 — never break a handler for a bad fanout
        print(f"status_site: todo event publish failed: {e!r}", flush=True)


def build_todo_for(cfg: Config, record: dict) -> dict:
    """Build the Todo dict for one ask record (used by upsert events)."""
    tid = str(record.get("id") or "")
    thread = _read_thread(cfg, tid)
    # The effort ledger keys on the WoY slug, which equals the ask id
    # for Phase 2 records (the frontend addresses them by id). Fall
    # back to the title slug when the ledger doesn't know the id (so
    # Phase 1 records still match).
    effort_map = read_woy_effort(cfg.status_dir)
    raw = effort_map.get(tid)
    if raw is None:
        title_slug = safe_slug(_todos.title_and_excerpt(str(record.get("text") or ""))[0])
        if title_slug:
            raw = effort_map.get(title_slug)
    effort = _todos.effort_level(raw)
    effort_by = "user" if effort is not None else None
    return _todos.build_todo(
        record, thread=thread, effort=effort, effort_by=effort_by
    )


def build_todo_snapshot_fields(cfg: Config) -> dict:
    """Produce the Agent UI snapshot fields for one SSE connection.

    Loaded from the ask log + per-thread files + the effort ledger on
    every snapshot — cheap enough (small log) and keeps the snapshot
    fresh without a separate poll.
    """
    asks = _read_asks(_asks_path(cfg.status_dir))
    threads = read_threads(cfg)
    effort_map = read_woy_effort(cfg.status_dir)
    # Index effort by both id and title-slug so Phase 2 (id-keyed) and
    # Phase 1 (slug-keyed) records both pick up a level.
    effort_by_id: dict[str, object] = {}
    for rec in asks:
        rid = str(rec.get("id") or "")
        if rid and rid in effort_map:
            effort_by_id[rid] = effort_map[rid]
            continue
        title_slug = safe_slug(
            _todos.title_and_excerpt(str(rec.get("text") or ""))[0]
        )
        if title_slug and title_slug in effort_map:
            effort_by_id[rid] = effort_map[title_slug]
    todos = _todos.build_todos(
        asks, threads=threads, effort_by_id=effort_by_id
    )
    return _todo_events.snapshot_fields(
        todos,
        work_statuses=[],
        agent_status=_todo_events.AGENT_STATUS_IDLE,
    )


def _find_ask(records: list[dict], ask_id: str) -> dict | None:
    for r in records:
        if r.get("id") == ask_id:
            return r
    return None


def handle_todo_effort(
    cfg: Config, todo_id: str, body: dict
) -> dict:
    """``POST /api/todos/<id>/effort`` — set/clear the TODO's effort level.

    Body: ``{key, effort: 1|2|3|4|null}``. Writes the effort ledger
    (reusing the existing ``.woy-effort.jsonl`` store so both
    Phase 1 and Phase 2 pick up the same level), and fires a
    ``todo.upsert`` event with the refreshed Todo. Idempotent — the
    ledger is append-only and last-write-wins at read time.
    """
    if not isinstance(body, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(body.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    raw = body.get("effort")
    if raw is None:
        level_word = ""  # clears the slug
        level_num: int | None = None
    elif isinstance(raw, bool):
        # bool is a subclass of int in Python — reject explicitly so
        # ``effort: true`` isn't silently coerced to ``spike``.
        raise ReplyError(400, "bad effort")
    elif isinstance(raw, int) and raw in TODO_EFFORT_LEVELS:
        level_num = raw
        level_word = _EFFORT_LEVEL_TO_WORD[raw]
    else:
        raise ReplyError(400, "bad effort")

    asks_file = _asks_path(cfg.status_dir)
    with cfg.lock:
        records = _read_asks(asks_file)
        ask = _find_ask(records, todo_id)
        if ask is None:
            raise ReplyError(404, "no such todo")
        _append_woy_effort(cfg.status_dir, slug=todo_id, level=level_word)

    todo = build_todo_for(cfg, ask)
    # Overlay the just-written effort — ``build_todo_for`` reads from
    # the ledger again but a fresh writer may race with its own read
    # on the next tick. Explicit overlay keeps the response + event
    # deterministic.
    if level_num is None:
        todo.pop("effort", None)
        todo.pop("effortBy", None)
    else:
        todo["effort"] = level_num
        todo["effortBy"] = "user"
    _publish_todo_event(cfg, _todo_events.todo_upsert_event(todo))
    return {"ok": True, "todo": todo}


def handle_todo_messages(
    cfg: Config, todo_id: str, body: dict
) -> dict:
    """``POST /api/todos/<id>/messages`` — append a user message to the thread.

    Body: ``{key, text, messageId?, images?}``. Appends to the
    per-thread file and fires a ``thread.message`` event. Idempotent
    per ``messageId`` — a duplicate id is a no-op (same recent write
    count, same response). Images are accepted in the body for schema
    completeness; the stub doesn't persist them (the real Claude
    backend lives in a separate slice).
    """
    if not isinstance(body, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(body.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    text = str(body.get("text") or "").strip()[:TODO_MESSAGE_MAX_TEXT]
    message_id = str(body.get("messageId") or "").strip()[:TODO_MESSAGE_MAX_TEXT]
    images_raw = body.get("images") or []
    if images_raw and not isinstance(images_raw, list):
        raise ReplyError(400, "bad images")
    if not text:
        raise ReplyError(400, "empty message")

    with cfg.lock:
        existing = _read_thread(cfg, todo_id)
        if message_id:
            # Idempotent per (id, messageId): a second POST with the
            # same id is a no-op. Scan the recent tail only.
            tail = existing[-TODO_MESSAGE_ID_MAX:]
            for m in tail:
                if m.get("id") == message_id or m.get("messageId") == message_id:
                    return {"ok": True, "deduped": True, "messageId": message_id}
        message = {
            "from": "jason",
            "role": "user",
            "at": now_iso(),
            "text": text,
        }
        if message_id:
            message["id"] = message_id
            message["messageId"] = message_id
        if images_raw:
            # Record the count only — stub doesn't persist bytes.
            message["imageCount"] = len(images_raw)
        append_thread(cfg, todo_id, message)

        asks_file = _asks_path(cfg.status_dir)
        records = _read_asks(asks_file)
        ask = _find_ask(records, todo_id)

    # Fan ``thread.message`` + a ``todo.upsert`` so clients that
    # don't track thread state still see ``messageCount`` tick up.
    event_msg = _todos.build_last_message(message)
    _publish_todo_event(
        cfg, _todo_events.thread_message_event(todo_id, event_msg)
    )
    if ask is not None:
        _publish_todo_event(
            cfg, _todo_events.todo_upsert_event(build_todo_for(cfg, ask))
        )
    return {"ok": True, "messageId": message_id or None, "message": event_msg}


def handle_todo_resolve(
    cfg: Config, todo_id: str, body: dict
) -> dict:
    """``POST /api/todos/<id>/resolve`` — mark the Todo done or dismissed.

    Body: ``{key, resolution: "resolved"|"dismissed"}``. Writes
    ``resolved=True`` + ``resolved_at`` to the ask record and fires
    ``todo.removed``. Idempotent — re-resolving is a no-op.
    """
    if not isinstance(body, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(body.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    resolution = str(body.get("resolution") or "").strip().lower()
    if resolution not in TODO_RESOLUTIONS:
        raise ReplyError(400, "bad resolution")

    asks_file = _asks_path(cfg.status_dir)
    with cfg.lock:
        records = _read_asks(asks_file)
        ask = _find_ask(records, todo_id)
        if ask is None:
            raise ReplyError(404, "no such todo")
        if not ask.get("resolved"):
            ask["resolved"] = True
            ask["resolved_at"] = now_iso()
            ask["resolution"] = resolution
            _write_asks_atomic(asks_file, records)

    _publish_todo_event(cfg, _todo_events.todo_removed_event(todo_id))
    return {"ok": True, "id": todo_id, "resolution": resolution}


def handle_todo_snooze(
    cfg: Config, todo_id: str, body: dict
) -> dict:
    """``POST /api/todos/<id>/snooze`` — hide an ask until ``until``.

    Body: ``{key, until?}``; ``until`` defaults to tomorrow 09:00 local
    (same as a WoY task snooze). Writes ``snooze_until`` on the ask;
    :func:`waiting_on_you.unresolved_asks` hides it until then.
    """
    if not isinstance(body, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(body.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")
    until = str(body.get("until") or "").strip() or _default_snooze_until()
    try:
        datetime.fromisoformat(until.replace("Z", "+00:00"))
    except ValueError:
        raise ReplyError(400, "bad until") from None

    asks_file = _asks_path(cfg.status_dir)
    with cfg.lock:
        records = _read_asks(asks_file)
        ask = _find_ask(records, todo_id)
        if ask is None:
            raise ReplyError(404, "no such todo")
        ask["snooze_until"] = until
        _write_asks_atomic(asks_file, records)

    _publish_todo_event(cfg, _todo_events.todo_removed_event(todo_id))
    return {"ok": True, "id": todo_id, "snooze_until": until}


def handle_todo_reopen(
    cfg: Config, todo_id: str, body: dict
) -> dict:
    """``POST /api/todos/<id>/reopen`` — the Undo endpoint.

    Body: ``{key}``. Clears ``resolved`` / ``resolved_at`` on the
    ask record and fires ``todo.upsert`` with the refreshed Todo.
    Idempotent — reopening an already-open record is a no-op.
    """
    if not isinstance(body, dict):
        raise ReplyError(400, "bad json")
    if not hmac.compare_digest(str(body.get("key", "")).encode(), cfg.key.encode()):
        raise ReplyError(403, "bad key")

    asks_file = _asks_path(cfg.status_dir)
    with cfg.lock:
        records = _read_asks(asks_file)
        ask = _find_ask(records, todo_id)
        if ask is None:
            raise ReplyError(404, "no such todo")
        if ask.get("resolved"):
            ask["resolved"] = False
            ask.pop("resolved_at", None)
            ask.pop("resolution", None)
            _write_asks_atomic(asks_file, records)

    todo = build_todo_for(cfg, ask)
    _publish_todo_event(cfg, _todo_events.todo_upsert_event(todo))
    return {"ok": True, "todo": todo}


class Handler(BaseHTTPRequestHandler):
    cfg: Config  # set by make_server

    def _is_multipart(self) -> bool:
        return (self.headers.get("Content-Type") or "").lower().startswith(
            "multipart/form-data"
        )

    def _chat_multipart(self, key: str) -> None:
        """Chat send with files streamed to disk (``multipart/form-data``).

        Fields: ``text``, ``reply_to``, ``client_id`` (``channel`` is
        ignored) + repeated ``attachments`` file parts. The caller has
        already authenticated ``key`` (``?k=``) — the body is only read
        after that, so an unauthenticated client can't fill the disk.
        """
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if n <= 0:
            return self._json(400, {"error": "bad multipart"})
        if n > self.cfg.max_multipart_body:
            self.close_connection = True
            mb = self.cfg.max_upload // (1024 * 1024)
            return self._json(413, {"error": f"upload too large (max {mb} MB per file)"})
        try:
            fields, uploads = _multipart.parse(
                self.rfile,
                self.headers.get("Content-Type", ""),
                n,
                self.cfg.spool_dir,
                max_file_bytes=self.cfg.max_upload,
                max_files=MAX_FILES,
            )
        except _multipart.MultipartError as e:
            # The rest of the body is unread — don't reuse the socket.
            self.close_connection = True
            return self._json(e.code, {"error": e.msg})
        uploads = [u for u in uploads if u.field == "attachments" and u.filename]
        body = {
            "key": key,
            "text": fields.get("text", ""),
            "reply_to": fields.get("reply_to", ""),
            "reply_quote": fields.get("reply_quote", ""),
            "reply_label": fields.get("reply_label", ""),
            "client_id": fields.get("client_id", ""),
            "input": fields.get("input", ""),
            "speaker": fields.get("speaker", ""),
            "voice_clip": fields.get("voice_clip", ""),
            "voice_mode": fields.get("voice_mode", ""),
            "thread": fields.get("thread", ""),
            "about": fields.get("about", ""),
        }
        try:
            return self._json(200, handle_chat(self.cfg, body, uploads=uploads))
        except ReplyError as e:
            return self._json(e.code, {"error": e.msg})

    def _send_file(
        self, fpath: Path, ctype: str, head: bool = False, disposition: str = ""
    ) -> None:
        """Serve a file with single-range ``Range`` support, streamed.

        Browsers' ``<video>`` (iOS Safari in particular) refuse to play a
        source that doesn't answer byte-range requests with 206.
        """
        st = fpath.stat()
        size = st.st_size
        start, end = 0, size - 1
        code = 200
        rng = self.headers.get("Range") or ""
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if m and size > 0 and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        length = end - start + 1 if size else 0
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
        self.end_headers()
        if head or not length:
            return
        try:
            with open(fpath, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
    server_version = "StatusSite/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (stdlib signature)
        # Never log query strings: Jason's link carries ?k=<key>.
        path = self.path.split("?", 1)[0] if isinstance(self.path, str) else "-"
        print(
            f"{self.address_string()} {self.command} {path} {args[1] if len(args) > 1 else ''}",
            flush=True,
        )

    def _send(
        self,
        code: int,
        body: bytes,
        ctype: str,
        mtime: float | None = None,
        head: bool = False,
        revalidate: bool = False,
    ) -> None:
        """Send ``body``; gzip it when the client accepts gzip.

        ``revalidate`` (static files, polled content, ``/api/chat``)
        swaps ``no-store`` for ``no-cache`` + a body-hash ``ETag`` so a
        repeat GET of unchanged bytes is a bodiless 304.
        """
        etag = None
        if revalidate and code == 200:
            etag = body_etag(body)
            if etag_matches(self.headers.get("If-None-Match"), etag):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
        gz = code == 200 and wants_gzip(self.headers.get("Accept-Encoding"), ctype, len(body))
        if gz:
            body = gzip_bytes(body, etag)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if etag else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Vary", "Accept-Encoding")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        if etag:
            self.send_header("ETag", etag)
        if mtime is not None:
            self.send_header("Last-Modified", formatdate(mtime, usegmt=True))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(
        self, code: int, obj: object, head: bool = False, revalidate: bool = False
    ) -> None:
        self._send(
            code, json.dumps(obj).encode(), "application/json", head=head, revalidate=revalidate
        )

    def _sse(self, head: bool) -> None:
        """Serve ``GET /api/events`` — long-lived Server-Sent Events.

        Key auth via ``?k=<key>`` (EventSource can't set headers; even
        though the client uses fetch, the key still rides in the URL
        so shape + reconnects stay URL-only). The broadcaster is
        attached at boot — if it isn't wired yet, we 404 so tests that
        spin up a bare server don't need SSE plumbing they didn't ask
        for.
        """
        broadcaster = self.cfg.broadcaster
        if broadcaster is None:
            return self._json(404, {"error": "events disabled"}, head=head)
        q = parse_qs(urlsplit(self.path).query)
        key = (q.get("k") or [""])[0]
        if not _sse_check_key(self.cfg.key, key):
            return self._json(403, {"error": "bad key"}, head=head)
        if head:
            # A probe can check the endpoint is up without pinning a
            # connection — same headers as the full GET, no body.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return
        # These headers are the connectivity-guide recipe:
        # ``no-transform`` keeps intermediaries from buffering,
        # ``X-Accel-Buffering: no`` turns off nginx's accrual buffer.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        # Opening comment is a cheap way to flush the headers through
        # any TLS buffer + prove the stream is alive before the
        # snapshot lands. Clients drop ``:`` comments.
        try:
            self.wfile.write(b": alice-sse v1\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        try:
            _sse_stream_events(
                self.wfile,
                broadcaster,
                heartbeat_seconds=self.cfg.heartbeat_seconds,
            )
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        # The stream closed — don't keep the TCP connection warm for a
        # follow-up request on this socket.
        self.close_connection = True

    def _chat_send_shim(self) -> None:
        """Serve ``POST /api/chat/send`` — shared-component shim.

        The shared ``<alice-chat>`` component sends
        ``{text, files: [{name, type, size, data}], channel, reply_to}``
        with no auth key (it has no reliable place to put one). This
        endpoint accepts the key via ``?k=<key>`` in the URL,
        translates the body shape with
        :func:`chat_shim.translate_send_body`, injects the key, and
        hands off to :func:`handle_chat` so there's exactly one
        chat-log writer. Returns ``{"ok": true}`` on success, same
        shape as ``POST /api/chat``, so the component's own result
        parsing stays happy.
        """
        q = parse_qs(urlsplit(self.path).query)
        key = (q.get("k") or [""])[0]
        if not _sse_check_key(self.cfg.key, key):
            self.close_connection = True  # body left unread
            return self._json(403, {"error": "bad key"})
        if self._is_multipart():
            return self._chat_multipart(key)
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if n > self.cfg.max_body:
            self.close_connection = True
            return self._json(413, {"error": "too long"})
        if n <= 0:
            return self._json(400, {"error": "bad json"})
        try:
            raw = json.loads(self.rfile.read(n))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        body = _chat_shim.translate_send_body(raw)
        body["key"] = key
        try:
            return self._json(200, handle_chat(self.cfg, body))
        except ReplyError as e:
            return self._json(e.code, {"error": e.msg})

    def _activity_json(self, head: bool) -> None:
        """``GET /api/activity?k=<key>``: what Alice is doing right now.

        Generic ("Working" / "Idle") unless ``view=full``, which is for
        servers that have checked it's the owner looking (CozyHem's
        proxy): the key alone doesn't say who that is."""
        q = parse_qs(urlsplit(self.path).query)
        if not _sse_check_key(self.cfg.key, (q.get("k") or [""])[0]):
            return self._json(403, {"error": "bad key"}, head=head)
        view = _activity.view_module(_ALICE_CHAT_BUNDLE_DIR)
        if view is None:
            return self._json(503, {"error": "activity unavailable"}, head=head)
        detailed = (q.get("view") or [""])[0] == "full"
        return self._json(200, view.read(_activity.file_path(), detailed=detailed), head=head)

    def _chat_stream_sse(self, head: bool) -> None:
        """Serve ``GET /api/chat/stream`` — SSE for the shared component.

        Tails ``.chat.jsonl`` from EOF and emits one
        ``data: {"type":"chat.message","row":{...}}`` frame per new
        row. The initial back-fill is left to the component's
        on-mount ``GET /api/chat`` — SSE is a push-delta channel only.
        Key auth matches ``/api/events``: ``?k=<key>`` in the URL.
        """
        q = parse_qs(urlsplit(self.path).query)
        key = (q.get("k") or [""])[0]
        if not _sse_check_key(self.cfg.key, key):
            return self._json(403, {"error": "bad key"}, head=head)
        try:
            thread = chat_thread((q.get("thread") or [None])[0])
        except ReplyError as e:
            return self._json(e.code, {"error": e.msg}, head=head)
        if head:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        # Before the opener: a row landing between it and the tail's start
        # would be missed.
        view = _activity.view_module(_ALICE_CHAT_BUNDLE_DIR)
        activity = view.Feed(_activity.file_path()).poll if view else None
        try:
            self.wfile.write(b": alice-chat-stream v1\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        try:
            _chat_shim.stream_chat(
                self.wfile,
                self.cfg,
                heartbeat=float(self.cfg.heartbeat_seconds),
                log_path=self.cfg.chat_log_for(thread),
                activity=activity,
            )
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        self.close_connection = True

    def _resolve(self, path: str) -> Path | None:
        name = unquote(path).lstrip("/") or "index.html"
        if name in STATIC_FILES:
            return STATIC_DIR / name
        # Phase 4 — shared <alice-chat> bundle. Served from a fixed
        # whitelist so the mount can't become a directory-traversal
        # vector. ``_ALICE_CHAT_BUNDLE_DIR`` is ``None`` when the bundle
        # directory isn't reachable from this process (bad deploy); in
        # that case every request under the prefix is a clean 404 so
        # the client sees "component unavailable" instead of a 500.
        if path.startswith(_ALICE_CHAT_PREFIX):
            if _ALICE_CHAT_BUNDLE_DIR is None:
                return None
            tail = unquote(path[len(_ALICE_CHAT_PREFIX):])
            if tail in _ALICE_CHAT_FILES:
                p = _ALICE_CHAT_BUNDLE_DIR / tail
                if p.is_file():
                    return p
            return None
        if CONTENT_NAME_RE.fullmatch(name):
            p = self.cfg.status_dir / name
            if p.is_file():
                return p
        if ASSET_PATH_RE.fullmatch(name) and ".." not in name:
            root = (self.cfg.status_dir / "assets").resolve()
            p = (self.cfg.status_dir / name).resolve()
            if p.is_relative_to(root) and p.is_file():
                return p
        return None

    def _has_key(self) -> bool:
        key = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0] or self.headers.get("X-Status-Key") or ""
        return _sse_check_key(self.cfg.key, key)

    def _get(self, head: bool) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            return self._json(200, {"ok": True}, head=head)
        if not open_to_all(path) and not self._has_key():
            # Before anything that depends on what is there.
            return self._json(403, {"error": "bad key"}, head=head)
        if path == "/api/note":
            q = parse_qs(urlsplit(self.path).query)
            note = read_note(self.cfg, (q.get("slug") or [""])[0])
            if note is None:
                return self._json(404, {"error": "no note"}, head=head)
            return self._json(200, note, head=head)
        if path == "/api/history":
            q = parse_qs(urlsplit(self.path).query)
            hist = read_history(self.cfg.status_dir, (q.get("slug") or [""])[0])
            if hist is None:
                return self._json(400, {"error": "bad slug"}, head=head)
            return self._json(200, hist, head=head)
        if path == "/api/reviews":
            return self._json(200, list_reviews(self.cfg), head=head)
        if path == "/api/review-items":
            key = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0]
            if not _sse_check_key(self.cfg.key, key):
                return self._json(403, {"error": "bad key"}, head=head)
            return self._json(200, {"items": _review_items.listing(self.cfg.status_dir)}, head=head)
        if path == "/api/review":
            q = parse_qs(urlsplit(self.path).query)
            slug = (q.get("slug") or [""])[0]
            review = read_review(self.cfg, slug)
            if review is None:
                return self._json(404, {"error": "no review"}, head=head)
            return self._json(200, review, head=head)
        if path == "/api/pages":
            return self._json(200, list_pages(self.cfg), head=head)
        if path == "/api/effort":
            # Read-only companion to the POST handler. Returns the
            # whole slug→level map; the UI picks its slug out client-
            # side.
            return self._json(
                200, read_woy_effort(self.cfg.status_dir), head=head
            )
        if path.startswith("/api/item-timeline/"):
            # Slice-timeline: GET /api/item-timeline/<slug> returns the
            # five-stage rollup for the expanded card's dots.
            # Unknown slugs return the five empty-stage
            # envelope so the client can render dim/grey dots without
            # branching on 404 vs 200.
            raw = unquote(path[len("/api/item-timeline/"):])
            return self._json(
                200,
                read_item_timeline(self.cfg.status_dir, raw),
                head=head,
            )
        if path == "/api/threads":
            return self._json(200, read_threads(self.cfg), head=head)
        if path == "/api/waiting-order":
            return self._json(
                200, {"order": read_waiting_order(self.cfg)}, head=head
            )
        if path == "/api/item-state":
            return self._json(200, read_item_state(self.cfg.status_dir), head=head)
        if path == "/api/presence/status":
            # alice-speaking asks before a Signal ping; ``focused_within_s`` is
            # for its log line. See docs/designs/slice-presence-aware-notifs.md.
            return self._json(
                200,
                self.cfg.presence.snapshot(detailed=True),
                head=head,
            )
        if path == "/api/chat/voice-modes":
            # The console asks before it takes a phone call: a server from
            # before calls would run the turn with private notes.
            return self._json(200, {"voice_modes": list(CHAT_VOICE_MODES), "quick": True}, head=head)
        if path == "/api/chat":
            q = parse_qs(urlsplit(self.path).query)
            try:
                thread = chat_thread((q.get("thread") or [None])[0])
            except ReplyError as e:
                return self._json(e.code, {"error": e.msg}, head=head)
            before = (q.get("before") or [None])[0]
            if before is None:
                # Polled every few seconds by every open chat: unchanged
                # history is a bodiless 304 (ETag over the JSON body).
                return self._json(
                    200,
                    {"messages": read_chat(self.cfg, thread=thread)},
                    head=head,
                    revalidate=True,
                )
            try:
                limit = int((q.get("limit") or [CHAT_PAGE_DEFAULT])[0])
            except ValueError:
                limit = CHAT_PAGE_DEFAULT
            if limit < 1:
                limit = CHAT_PAGE_DEFAULT
            limit = min(limit, CHAT_PAGE_MAX)
            return self._json(
                200,
                {"messages": read_chat(self.cfg, limit=limit, before=before, thread=thread)},
                head=head,
            )
        if path.startswith("/chat-upload/"):
            q = parse_qs(urlsplit(self.path).query)
            key = (q.get("k") or [""])[0]
            if not _sse_check_key(self.cfg.key, key):
                return self._json(403, {"error": "bad key"}, head=head)
            # Strip the leading segment, split <date>/<filename>, reject
            # anything with '..' or '/' in the filename part.
            rel = unquote(path[len("/chat-upload/"):])
            parts = rel.split("/")
            # ``alice/<date>/<file>`` — Alice's own files (status-chat --attach).
            sub = "chat"
            if len(parts) == 3 and parts[0] == "alice":
                sub = "alice"
                parts = parts[1:]
            if len(parts) != 2 or ".." in parts or not parts[0] or not parts[1]:
                return self._json(404, {"error": "not found"}, head=head)
            date_part, fname = parts
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_part):
                return self._json(404, {"error": "not found"}, head=head)
            if "/" in fname or fname.startswith(".") or "\0" in fname:
                return self._json(404, {"error": "not found"}, head=head)
            fpath = (self.cfg.upload_dir / sub / date_part / fname).resolve()
            uploads_root = (self.cfg.upload_dir / sub).resolve()
            try:
                fpath.relative_to(uploads_root)
            except ValueError:
                return self._json(404, {"error": "not found"}, head=head)
            if not fpath.is_file():
                return self._json(404, {"error": "not found"}, head=head)
            ctype = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
            # ``?download=1`` → save under the original filename (the
            # download button; iOS Safari → Save to Files). Unsafe types
            # are always a download.
            want_dl = (q.get("download") or [""])[0] not in ("", "0")
            kind = "attachment" if want_dl or not inline_safe(ctype) else "inline"
            disp = content_disposition(kind, original_filename(fname))
            return self._send_file(fpath, ctype, head=head, disposition=disp)
        if m := re.fullmatch(r"/review-file/([^/]+)/([^/]+)", path):
            key = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0]
            if not _sse_check_key(self.cfg.key, key):
                return self._json(403, {"error": "bad key"}, head=head)
            hit = _review_items.file_path(self.cfg.status_dir, unquote(m[1]), unquote(m[2]))
            if hit is None:
                return self._json(404, {"error": "not found"}, head=head)
            fpath, meta = hit
            # From the name, not from item.json: what a browser may run inline is
            # decided here.
            ctype = guess_mime(fpath.name) or "application/octet-stream"
            kind = "inline" if inline_safe(ctype) else "attachment"
            disp = content_disposition(kind, str(meta.get("name") or fpath.name))
            return self._send_file(fpath, ctype, head=head, disposition=disp)
        if path == "/bugs.md":
            body, mtime = render_bugs_md(self.cfg.status_dir)
            return self._send(
                200,
                body.encode("utf-8"),
                "text/markdown; charset=utf-8",
                mtime=mtime if mtime > 0 else None,
                head=head,
            )
        if path == "/resources.md":
            # Issue #860 — rendered live from alice-state.db's
            # ``resource_samples`` + ``token_usage`` tables. Lazy
            # import so a missing alice_state_db at boot doesn't
            # break the whole server (same pattern as
            # ``/api/pipeline-history`` below).
            from status_site.sources.resources import render_resources_md

            body = render_resources_md()
            return self._send(
                200,
                body.encode("utf-8"),
                "text/markdown; charset=utf-8",
                head=head,
            )
        if path == "/api/surfaces":
            items = scan_surfaces(self.cfg.surface_dir)
            return self._json(
                200, surfaces_api_payload(items, now=time.time()), head=head
            )
        if path == "/api/events":
            return self._sse(head=head)
        if path == "/api/chat/stream":
            return self._chat_stream_sse(head=head)
        if path == "/api/activity":
            return self._activity_json(head=head)
        if path == "/api/pipeline-history":
            # Item-history drawer + full-history page backend (issue #832).
            # Read-only JOIN over ``transitions`` for one item; shape
            # matches ``fetch_item_history_from_db``.
            q = parse_qs(urlsplit(self.path).query)
            item_id = (q.get("item") or [""])[0]
            if not item_id:
                return self._json(400, {"error": "missing item"}, head=head)
            try:
                limit_raw = (q.get("limit") or ["10"])[0]
                limit = int(limit_raw) if limit_raw else 0
            except ValueError:
                limit = 10
            if limit < 0:
                limit = 10
            # Lazy import so the server module doesn't force an
            # alice_state_db dependency at boot — mirrors the CLI's
            # lazy-import of the same module.
            from status_site.sources.db_readers import (
                fetch_item_history_from_db,
                fetch_item_meta_from_db,
            )
            meta = fetch_item_meta_from_db(item_id)
            if meta is None:
                # Distinguish "no transitions yet" from "no such item" —
                # same pattern as ``/api/review``'s 404 on unknown slug.
                return self._json(404, {"error": "no such item"}, head=head)
            rows = fetch_item_history_from_db(item_id, limit=limit)
            return self._json(
                200,
                {
                    "item_id": item_id,
                    "title": meta["title"],
                    "state": meta["state"],
                    "entered_at": meta["entered_at"],
                    "transitions": rows,
                },
                head=head,
            )
        if path.startswith("/history/"):
            # SPA shell for ``/history/<url-encoded-item-id>`` — the
            # frontend reads ``location.pathname`` on mount and
            # dispatches to ``ItemHistoryPage``. The server just serves
            # ``index.html``; teaching ``_resolve`` / ``CONTENT_NAME_RE``
            # about this path would conflate SPA routes with flat
            # content files, which is the wrong seam.
            try:
                body = (STATIC_DIR / "index.html").read_bytes()
            except OSError:
                return self._json(404, {"error": "not found"}, head=head)
            return self._send(
                200, body, "text/html; charset=utf-8", head=head
            )
        if path == "/index.md":
            index_path = self.cfg.status_dir / "index.md"
            if index_path.is_file():
                try:
                    source = index_path.read_text(errors="replace")
                    file_mtime = index_path.stat().st_mtime
                except OSError:
                    return self._json(404, {"error": "not found"}, head=head)
                items = scan_surfaces(self.cfg.surface_dir)
                newest = max(
                    (float(it["mtime"]) for it in items), default=0.0
                )
                now = time.time()
                sections = overview_splice_sections(
                    self.cfg, items=items, now=now
                )
                rendered = _splice_sections(source, sections)
                cache = read_thinking_queue(self.cfg.status_dir)
                rendered = splice_thinking_queue(
                    rendered, render_thinking_queue(cache, now)
                )
                try:
                    thinking_mtime = (
                        self.cfg.status_dir / THINKING_QUEUE_CACHE
                    ).stat().st_mtime
                except OSError:
                    thinking_mtime = 0.0
                mtime = max(file_mtime, newest, thinking_mtime)
                return self._send(
                    200,
                    rendered.encode("utf-8"),
                    "text/markdown; charset=utf-8",
                    mtime=mtime if mtime > 0 else None,
                    head=head,
                )
        p = self._resolve(path)
        if p is None:
            return self._json(404, {"error": "not found"}, head=head)
        try:
            body = p.read_bytes()
            mtime = p.stat().st_mtime
        except OSError:
            return self._json(404, {"error": "not found"}, head=head)
        ctype = (
            CONTENT_TYPES.get(p.suffix)
            or mimetypes.guess_type(p.name)[0]
            or "application/octet-stream"
        )
        if p.suffix in (".html", ".js"):
            ctype += "; charset=utf-8"
        self._send(200, body, ctype, mtime=mtime, head=head, revalidate=True)

    def do_GET(self) -> None:
        self._get(head=False)

    def do_HEAD(self) -> None:
        self._get(head=True)

    def do_POST(self) -> None:
        route = urlsplit(self.path).path
        # Phase 4 — simple-shape send endpoint for the shared
        # ``<alice-chat>`` component. Key rides in ``?k=<key>`` (the
        # component speaks an auth-free body); we translate the body
        # shape and hand off to ``handle_chat``.
        if route == "/api/chat/send":
            return self._chat_send_shim()
        # Streamed attachments (alice-console forwards phone videos this
        # way): key in ``?k=`` so it's checked before the body is read.
        if route == "/api/chat" and self._is_multipart():
            q = parse_qs(urlsplit(self.path).query)
            key = (q.get("k") or [""])[0]
            if not _sse_check_key(self.cfg.key, key):
                self.close_connection = True
                return self._json(403, {"error": "bad key"})
            return self._chat_multipart(key)
        handlers = {
            "/api/reply": handle_reply,
            "/api/page-visibility": handle_page_visibility,
            "/api/chat": handle_chat,
            "/api/chat/react": handle_chat_react,
            "/api/chat/history-op": handle_chat_history_op,
            "/api/chat/cancel-queued": handle_chat_cancel_queued,
            "/api/chat/send-now": handle_chat_send_now,
            "/api/waiting-order": handle_waiting_order,
            "/api/review-action": handle_review_action,
            "/api/bug-action": handle_bug_action,
            "/api/woy-action": handle_woy_action,
            "/api/woy/action": handle_woy_task_action,
            "/api/woy-steer": handle_woy_steer,
            # /api/steer — Running-now sub-agent steering (design §7.6).
            "/api/steer": handle_steer,
            "/api/review-todo-click": handle_review_todo_click,
            "/api/effort": handle_effort_action,
            "/api/stage-run": handle_stage_run,
            "/api/presence": handle_presence,
        }
        # Phase 2 Agent UI: ``/api/todos/<id>/<action>`` is dynamic —
        # match the pattern BEFORE the exact-path dispatch so a
        # future exact-path handler doesn't accidentally mask it.
        todo_m = _TODO_ROUTE_RE.match(route)
        todo_dispatch: tuple[Callable[[Config, str, dict], dict], str] | None = None
        if todo_m is not None:
            action = todo_m.group("action")
            todo_id = todo_m.group("id")
            action_map = {
                "effort": handle_todo_effort,
                "messages": handle_todo_messages,
                "resolve": handle_todo_resolve,
                "reopen": handle_todo_reopen,
                "snooze": handle_todo_snooze,
            }
            todo_dispatch = (action_map[action], todo_id)

        fn = handlers.get(route)
        if fn is None and todo_dispatch is None:
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if n > self.cfg.max_body:
            self.close_connection = True
            return self._json(413, {"error": "too long"})
        if n <= 0:
            return self._json(400, {"error": "bad json"})
        try:
            d = json.loads(self.rfile.read(n))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        try:
            if todo_dispatch is not None:
                todo_fn, todo_id = todo_dispatch
                return self._json(200, todo_fn(self.cfg, todo_id, d))
            if route in ("/api/chat/send-now", "/api/chat/react") and isinstance(d, dict) and "key" not in d:
                # The shared <alice-chat> component has no place for the
                # key in the body: the status-site page passes ``?k=``.
                d["key"] = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0]
            return self._json(200, fn(self.cfg, d))  # type: ignore[misc]
        except ReplyError as e:
            return self._json(e.code, {"error": e.msg})


def make_server(cfg: Config) -> ThreadingHTTPServer:
    cfg.threads_dir.mkdir(parents=True, exist_ok=True)
    handler = type("BoundHandler", (Handler,), {"cfg": cfg})
    srv = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    srv.daemon_threads = True
    return srv


def drop_root_privileges(status_dir: Path) -> Optional[tuple[int, int]]:
    """When started as root, become the owner of ``status_dir`` for good.

    The aimax1 override runs this container as root so its boot command
    can ``apk add`` gh / ffmpeg. Every write the server then made — the
    tmp + ``os.replace`` rewrites of ``.chat.jsonl`` (cancel-queued,
    history ops), ``.item-state.json``, ``.woy-dismissed.jsonl``,
    uploads, surfaces — landed root:root 0644 and locked the uid-1000
    writers in the ``alice`` container (``status-chat``) out with
    PermissionError. Dropping to the mounted dir's owner before any
    file is touched fixes every writer at once instead of chowning per
    helper. No-op when not root or when the dir itself is root-owned.
    Returns the ``(uid, gid)`` switched to, else ``None``.
    """
    if os.geteuid() != 0:
        return None
    st = os.stat(status_dir)
    if st.st_uid == 0:
        return None
    os.setgroups([])
    os.setgid(st.st_gid)
    os.setuid(st.st_uid)
    # HOME=/root is 0700 and now unreadable; gh/git want a writable one.
    home = os.environ.get("HOME", "")
    if not home or not os.access(home, os.W_OK | os.X_OK):
        os.environ["HOME"] = "/tmp"
    return st.st_uid, st.st_gid


def main() -> None:
    dropped = drop_root_privileges(
        Path(os.environ.get("STATUS_DIR", "/srv/status"))
    )
    if dropped:
        print(f"status_site: dropped root -> uid={dropped[0]} gid={dropped[1]}", flush=True)
    cfg = Config.from_env()
    _owner.apply(globals())
    srv = make_server(cfg)
    # Slice-2: rename ``item-history/`` and ``threads/`` files that
    # were written under the pre-fix ``title_slug`` algorithm (which
    # kept raw ``[text](url)`` inside the slug). Idempotent: a clean
    # checkout renames nothing. Runs before the tracker thread so a
    # scan can't race the rename.
    if os.environ.get("SLUG_MIGRATE_ON_BOOT", "1") != "0":
        try:
            n = migrate_stale_slugs(cfg.status_dir)
            if n:
                print(
                    f"status_site: slug-migrate renamed {n} file(s)",
                    flush=True,
                )
        except Exception as e:  # never let a migration bug block boot
            print(
                f"status_site: slug-migrate failed: {e!r}",
                flush=True,
            )
    resume_reaction_turns(cfg)
    if os.environ.get("ITEM_HISTORY", "1") != "0":
        Tracker(cfg.status_dir, cfg.lock).start(
            float(os.environ.get("ITEM_HISTORY_INTERVAL", "10"))
        )
    if os.environ.get("OVERVIEW_POLLERS", "1") != "0":
        pollers = OverviewPollers(
            cfg,
            review_poll=float(
                os.environ.get(
                    "REVIEW_POLL_SECONDS", str(DEFAULT_REVIEW_POLL_SECONDS)
                )
            ),
            running_now_poll=float(
                os.environ.get(
                    "RUNNING_NOW_POLL_SECONDS",
                    str(DEFAULT_RUNNING_NOW_POLL_SECONDS),
                )
            ),
            done_today_poll=float(
                os.environ.get(
                    "DONE_TODAY_POLL_SECONDS",
                    str(DEFAULT_DONE_TODAY_POLL_SECONDS),
                )
            ),
            pipeline_poll=float(
                os.environ.get(
                    "PIPELINE_POLL_SECONDS",
                    str(DEFAULT_PIPELINE_POLL_SECONDS),
                )
            ),
        )
        cfg.pollers = pollers
        pollers.start()
    if os.environ.get("ARCHIVE_ON_ROLL", "1") != "0":
        start_archive_roller(
            cfg, float(os.environ.get("ARCHIVE_INTERVAL", str(ARCHIVE_INTERVAL)))
        )
    if os.environ.get("SSE_BROADCAST", "1") != "0":
        # Snapshot-first SSE for #639 slice-1. Tick cadence is short
        # (2s default) but each render just formats already-cached
        # data, so CPU on an idle box is in the noise.
        cfg.heartbeat_seconds = float(
            os.environ.get("SSE_HEARTBEAT_SECONDS", str(cfg.heartbeat_seconds))
        )
        cfg.sse_tick_seconds = float(
            os.environ.get("SSE_TICK_SECONDS", str(cfg.sse_tick_seconds))
        )
        broadcaster = SectionBroadcaster(
            section_renderers(cfg),
            tick_seconds=cfg.sse_tick_seconds,
            # Phase 2 Agent UI port — merge ``todos`` / ``workStatuses``
            # / ``agentStatus`` into every snapshot so a P2 client reads
            # them off the first frame. Phase 1 clients ignore the extra
            # keys (``sections`` stays authoritative for them).
            snapshot_augmentor=lambda: build_todo_snapshot_fields(cfg),
        )
        cfg.broadcaster = broadcaster
        broadcaster.start()
    print(f"status_site: serving {cfg.status_dir} on {cfg.host}:{cfg.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
