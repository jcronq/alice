"""Simple-shape chat endpoints for the shared ``<alice-chat>`` component.

Phase 4 of the micro-frontend chat-UI unification (see
``web_components/alice_chat/``). The shared component speaks a flat
``{text, files: [{name, type, size, data}], channel?, reply_to?}``
body; the status-site back-end's :func:`status_site.server.handle_chat`
wants ``{key, text, files: [{name, data}], reply_to?}``. This module
is the thin adapter between them.

Two tiny pieces:

* :func:`translate_send_body` — pure body translator, trivially unit
  tested. Takes the shared-component shape, drops MIME + size (not
  used by the status-site chat log), and hands a status-site shape
  back. The authentication ``key`` is intentionally layered on by
  the HTTP handler (it rides ``?k=<key>`` in the URL on this route,
  not in the body) so this module stays side-effect-free.

* :func:`stream_chat` — tiny SSE emitter. Tails ``cfg.chat_log``
  from EOF and writes ``data: {"type": "chat.message", "row": <row>}``
  frames as new lines land. The shared component's ``_applyEvent``
  handles this shape directly. A ``:`` keepalive comment rides every
  ``heartbeat`` seconds to defeat intermediate buffering.

Both are deliberately free of FastAPI / framework imports — the
status-site server is stdlib ``http.server``-based.
"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable
    from pathlib import Path

    from status_site.server import Config


def translate_send_body(body: Any) -> dict:
    """Shared-component send envelope → status-site ``handle_chat`` body.

    Shared shape::

        {"text": "...", "files": [{"name", "type", "size", "data"}],
         "channel"?: "...", "reply_to"?: "..."}

    Status-site shape::

        {"text": "...", "files": [{"name", "data"}],
         "reply_to"?: "..."}

    ``key`` is NOT injected here — the handler reads it from the URL
    query and layers it in before calling ``handle_chat``. ``channel``
    is dropped (status-site has a single running log).
    """
    if not isinstance(body, dict):
        body = {}
    raw_files = body.get("files") or []
    files: list[dict] = []
    if isinstance(raw_files, list):
        for f in raw_files:
            if isinstance(f, dict) and f.get("name"):
                files.append({"name": f.get("name"), "data": f.get("data", "")})
    out: dict = {
        "text": body.get("text", ""),
        "files": files,
    }
    rt = body.get("reply_to")
    if isinstance(rt, str) and rt.strip():
        out["reply_to"] = rt.strip()
        for k in ("reply_quote", "reply_label"):   # the quoted snippet + "Alice, 9:48 PM"
            v = body.get(k)
            if isinstance(v, str) and v.strip():
                out[k] = v.strip()[:200]
    cid = body.get("client_id")
    if isinstance(cid, str) and cid.strip():
        out["client_id"] = cid.strip()
    th = body.get("thread")           # per-principal thread (validated by handle_chat)
    if th is not None:
        out["thread"] = th
    vm = body.get("voice_mode")        # open-mic mode → Speaking's thinking level
    if isinstance(vm, str) and vm.strip():
        out["voice_mode"] = vm.strip()[:32]
    if body.get("input") == "voice":   # transcribed speech (voice mode)
        out["input"] = "voice"
        sp = body.get("speaker")      # speaker ID verdict (alice-console)
        if isinstance(sp, str) and sp.strip():
            out["speaker"] = sp.strip()[:48]
        vc = body.get("voice_clip")
        if isinstance(vc, str) and vc.strip():
            out["voice_clip"] = vc.strip()[:32]
    return out


def _size(path: "Path") -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def stream_chat(
    wfile,
    cfg: "Config",
    *,
    heartbeat: float = 15.0,
    poll_interval: float = 1.0,
    max_seconds: float | None = None,
    log_path: "Path | None" = None,
    activity: "Callable[[], dict | None] | None" = None,
) -> None:
    """Tail ``cfg.chat_log`` and emit new rows as SSE chat.message events.

    Positions the file cursor at the current EOF on entry so an
    initial GET-history (the shared component always does one on
    mount) covers the back-fill and this stream only carries deltas.

    The event shape matches what the shared component's
    ``_applyEvent`` handles directly::

        data: {"type": "chat.message", "row": {...}}

    Stops cleanly on broken-pipe / socket-reset. ``max_seconds`` bounds
    the function for tests; a ``None`` default runs until the client
    goes away.

    ``log_path`` (default ``cfg.chat_log``) tails another thread's log,
    e.g. ``cfg.chat_log_for("katie")``.

    A change to the reactions sidecar next to the log tells the client to
    fetch the history again (``section.update``).

    ``activity`` is polled every tick; an event it returns (the live
    status line) goes out as its own frame.
    """
    if log_path is None:
        log_path = cfg.chat_log
    pos = 0
    inode = None
    try:
        if log_path.is_file():
            st = log_path.stat()
            pos, inode = st.st_size, st.st_ino
    except OSError:
        pos = 0
    reactions_path = log_path.with_name(log_path.name.replace(".chat", ".chat-reactions", 1))
    reactions_seen = _size(reactions_path)
    last_beat = time.monotonic()
    started = time.monotonic()
    while True:
        try:
            if log_path.is_file():
                st = log_path.stat()
                size = st.st_size
                if inode is not None and st.st_ino != inode:
                    # Log was replaced (chat rewind / edit / delete
                    # rewrites it atomically): tell the client to reload
                    # rather than replaying or mis-seeking.
                    inode, pos = st.st_ino, size
                    wfile.write(b'data: {"type": "chat.reset"}\n\n')
                    wfile.flush()
                    last_beat = time.monotonic()
                    continue
                inode = st.st_ino
                if size < pos:  # truncation / rotation
                    pos = 0
                if size > pos:
                    with open(log_path, "rb") as f:
                        f.seek(pos)
                        chunk = f.read(size - pos)
                    pos = size
                    for line in chunk.splitlines():
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line.decode("utf-8", "replace"))
                        except ValueError:
                            continue
                        payload = json.dumps({"type": "chat.message", "row": row})
                        wfile.write(b"data: " + payload.encode("utf-8") + b"\n\n")
                        wfile.flush()
                        last_beat = time.monotonic()
            if _size(reactions_path) != reactions_seen:
                reactions_seen = _size(reactions_path)
                wfile.write(b'data: {"type": "section.update", "name": "chat"}\n\n')
                wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        event = None
        if activity is not None:
            try:
                event = activity()
            except Exception:  # noqa: BLE001 — cosmetic, never end the chat stream
                event = None
        if event is not None:
            try:
                wfile.write(b"data: " + json.dumps(event).encode("utf-8") + b"\n\n")
                wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
        now = time.monotonic()
        if now - last_beat > heartbeat:
            try:
                wfile.write(b": alice-chat-stream\n\n")
                wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            last_beat = now
        if max_seconds is not None and (now - started) >= max_seconds:
            return
        time.sleep(poll_interval)
