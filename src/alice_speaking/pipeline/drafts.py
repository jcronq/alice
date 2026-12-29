"""Live reply drafts for streaming chat clients (CLI / WS transports).

While a CLI- or WS-originated turn runs, Alice's user-visible reply is
being *generated* as the ``message`` argument of a ``send_message`` tool
call (or, when she never calls it, as her plain assistant text — the
PR #973 fallback). Both arrive from the kernel as incremental deltas
(:class:`core.kernel.StreamDelta`). :class:`DraftStreamer` turns them
into a small additive wire vocabulary pushed through the transport's
``push_lifecycle_event`` (same path as ``text_chunk`` / ``turn_end``):

``{"type": "draft", "turn_id", "reply_index", "text", "source"}``
    The *whole* reply text so far (not a delta — idempotent, a client
    that drops one just renders the next). ``source`` is
    ``"send_message"`` or ``"text"`` (fallback candidate). Throttled.
``{"type": "draft_cancel", "turn_id", "reply_index"}``
    Drop that draft bubble (e.g. narration text turned out not to be
    the reply because Alice then called ``send_message``).
``{"type": "reply", "turn_id", "reply_index", "text", "attachments"?}``
    Final text for ``reply_index``; supersedes the draft. Emitted from
    the daemon's ``_send_message`` right before the usual ``chunk``
    events, so old clients (chunk-only) are unaffected. ``attachments``
    (only when ``send_message`` carried files) is
    ``[{path, name, bytes, content_type}]``; ``path`` is a durable copy
    under ``<outbox>/chat/`` (see :func:`persist_reply_attachments`) that
    the client copies out — the tool's own staged copy is deleted as
    soon as the send returns.
``{"type": "activity", "turn_id", "state": "thinking"|"writing"}``
    What the model is doing right now — metadata only, never text.
    ``thinking`` when a reasoning block opens (local models think for
    minutes before the reply starts), ``writing`` when reply text
    starts. Emitted on transitions only.
``{"type": "trace", "turn_id", "step": {...}}``
    **Trace mode only** (``DraftStreamer(trace=True)``): the whole
    current state of one thinking / tool-call step, upserted by
    ``step.id`` (idempotent, like ``draft``). Thinking steps carry the
    reasoning text so far; tool steps carry ``name``, a redacted +
    truncated ``input`` preview and, once finished, a redacted +
    truncated ``result`` preview. See :data:`TRACE_*` caps and
    :mod:`pipeline.trace_redact`.

Partial content is never retracted on failure: when the turn ended in
an error (kernel timeout, crash, failed send) :meth:`DraftStreamer.close`
leaves its open drafts in place instead of cancelling them, so a client
can keep what was already streamed. On a clean turn the
plain-text draft (narration that never became the reply) is cancelled,
as is any unfinished draft once another reply was delivered (a
superseded send attempt); an unfinished ``send_message`` draft on a
turn that delivered nothing is the only reply text there is and is
left for the client to keep.

Scope + safety:

- Installed only for non-silent turns whose reply channel is ``cli`` or
  ``ws`` (see :func:`draft_channel_for`). Signal and every other
  transport never see a draft and keep the missed-reply guardrail.
- Drafts only stream for ``send_message`` calls whose ``recipient`` is
  a self-alias (the inbound channel). A CLI turn that messages someone
  on Signal never leaks that text to the console.
- Fail-safe: every public entry point swallows its own exceptions; on
  any error the streamer disables itself for the rest of the turn and
  the turn proceeds exactly as before.
- Metadata hygiene: nothing here logs reply text or tool inputs.
- Trace mode (thinking text + tool inputs/results) is a deliberate,
  narrow exception to "thinking/tool inputs never leave the daemon"
  (jcronq/alice#976): only when the CLI client explicitly asked for it
  on that message (``trace: true`` — the owner's alice-console with
  ``ALICE_CONSOLE_CHAT_TRACE`` on), only on the ``cli`` transport, and
  always redacted (:func:`pipeline.trace_redact.preview`). Signal and
  every other transport never construct a streamer at all.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import pathlib
import re
import shutil
import time
import uuid
from typing import Any, Callable, Optional

from core import send_log
from core.kernel import NullHandler, StreamDelta

from .trace_redact import preview, redact_text, truncate


log = logging.getLogger(__name__)


__all__ = [
    "DRAFT_TRANSPORTS",
    "TRACE_TRANSPORTS",
    "DraftStreamer",
    "draft_channel_for",
    "extract_partial_string",
    "persist_reply_attachments",
]


# ---------------------------------------------------------------------------
# Reply attachments (CLI / WS)

#: Durable copies older than this are swept on the next persist call.
REPLY_ATTACHMENT_TTL_S = 2 * 24 * 3600

# tools.messaging stages files as ``<uuid4 hex>-<original name>``.
_STAGED_PREFIX = re.compile(r"^[0-9a-f]{32}-")


def _sweep(dest_dir: pathlib.Path, now: float) -> None:
    try:
        entries = list(dest_dir.iterdir())
    except OSError:
        return
    for p in entries:
        try:
            if p.is_file() and now - p.stat().st_mtime > REPLY_ATTACHMENT_TTL_S:
                p.unlink()
        except OSError:
            pass


def persist_reply_attachments(
    paths: Optional[list[str]], dest_dir: pathlib.Path
) -> list[dict]:
    """Copy each outbound attachment into ``dest_dir`` and describe it.

    The ``send_message`` tool deletes its staged copy the moment the
    send returns, but a streaming chat client (alice-console) only
    copies the file after it reads the ``reply`` event — so the event
    must point at a copy that outlives the send. Copies are world-
    readable (the console may read them as another uid) and swept after
    :data:`REPLY_ATTACHMENT_TTL_S`.

    Returns ``[{path, name, bytes, content_type}]``; a file that can't
    be copied is skipped with a warning (never raises — attachments
    must not break the text reply).
    """
    if not paths:
        return []
    out: list[dict] = []
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(dest_dir, 0o755)
    except OSError as exc:
        log.warning("reply attachments: cannot create %s: %s", dest_dir, exc)
        return []
    _sweep(dest_dir, time.time())
    for raw in paths:
        try:
            src = pathlib.Path(raw)
            name = _STAGED_PREFIX.sub("", src.name) or "attachment"
            dest = dest_dir / f"{uuid.uuid4().hex[:12]}-{name}"
            shutil.copyfile(src, dest)
            os.chmod(dest, 0o644)
            out.append(
                {
                    "path": str(dest),
                    "name": name,
                    "bytes": dest.stat().st_size,
                    "content_type": mimetypes.guess_type(name)[0]
                    or "application/octet-stream",
                }
            )
        except OSError as exc:
            log.warning("reply attachment skipped (%s): %s", type(exc).__name__, exc)
    return out


#: Reply-channel transports that get live drafts.
DRAFT_TRANSPORTS = frozenset({"cli", "ws"})
#: Reply-channel transports that may get a trace (client opt-in only).
TRACE_TRANSPORTS = frozenset({"cli"})

#: Trace caps — the console block is a summary, not a log viewer.
TRACE_MAX_STEPS = 200
TRACE_THINKING_CAP = 20_000
TRACE_INPUT_CAP = 2_000
TRACE_RESULT_CAP = 1_500
TRACE_NAME_CAP = 80
#: Minimum seconds between two pushes of the same thinking step.
TRACE_MIN_INTERVAL_S = 0.25

_SEND_MESSAGE_NAMES = frozenset({"send_message", "mcp__alice__send_message"})
# Mirrors tools.messaging._SELF_ALIASES + the SELF sentinel. Kept local
# so the hot path doesn't import the messaging module.
_SELF_RECIPIENTS = frozenset({"self", "reply", "user", "sender", "__self__"})

#: Minimum seconds between two draft pushes for the same reply.
DEFAULT_MIN_INTERVAL_S = 0.05


def draft_channel_for(channel: Any) -> Optional[Any]:
    """Return ``channel`` iff its transport streams drafts, else None."""
    if channel is None:
        return None
    if getattr(channel, "transport", None) in DRAFT_TRANSPORTS:
        return channel
    return None


# ---------------------------------------------------------------------------
# Tolerant partial-JSON string extraction


_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _skip_ws(buf: str, i: int) -> int:
    n = len(buf)
    while i < n and buf[i] in " \t\r\n":
        i += 1
    return i


def _read_string(buf: str, i: int) -> tuple[str, int, bool]:
    """Decode a JSON string starting just *after* its opening quote.

    Returns ``(decoded, next_index, closed)``. Tolerant of truncation:
    a buffer cut mid-escape (``\\``, ``\\u00``) or mid surrogate pair
    stops cleanly before the incomplete sequence instead of emitting
    garbage. Invalid escapes are passed through literally.
    """
    out: list[str] = []
    n = len(buf)
    while i < n:
        c = buf[i]
        if c == '"':
            return "".join(out), i + 1, True
        if c != "\\":
            # Fast path: copy a run of plain characters.
            j = i + 1
            while j < n and buf[j] != '"' and buf[j] != "\\":
                j += 1
            out.append(buf[i:j])
            i = j
            continue
        if i + 1 >= n:
            break  # truncated right after a backslash
        e = buf[i + 1]
        if e in _ESCAPES:
            out.append(_ESCAPES[e])
            i += 2
            continue
        if e == "u":
            hexpart = buf[i + 2 : i + 6]
            if len(hexpart) < 4:
                break  # truncated \uXXXX
            try:
                cp = int(hexpart, 16)
            except ValueError:
                out.append(buf[i : i + 6])
                i += 6
                continue
            if 0xD800 <= cp <= 0xDBFF:
                # High surrogate: render only together with its low half.
                rest = buf[i + 6 : i + 12]
                if len(rest) < 6 and (rest == "" or rest.startswith("\\")):
                    break  # pair may still be arriving — wait for more
                if rest.startswith("\\u"):
                    try:
                        lcp = int(rest[2:6], 16)
                    except ValueError:
                        lcp = -1
                    if 0xDC00 <= lcp <= 0xDFFF:
                        out.append(
                            chr(0x10000 + ((cp - 0xD800) << 10) + (lcp - 0xDC00))
                        )
                        i += 12
                        continue
                out.append("\ufffd")
                i += 6
                continue
            if 0xDC00 <= cp <= 0xDFFF:
                out.append("�")
            else:
                out.append(chr(cp))
            i += 6
            continue
        # Unknown escape: keep the character, drop the backslash.
        out.append(e)
        i += 2
    return "".join(out), i, False


def _skip_value(buf: str, i: int) -> Optional[int]:
    """Skip one complete JSON value starting at ``i``; None if truncated."""
    n = len(buf)
    if i >= n:
        return None
    c = buf[i]
    if c == '"':
        _s, j, closed = _read_string(buf, i + 1)
        return j if closed else None
    if c in "{[":
        depth = 0
        while i < n:
            ch = buf[i]
            if ch == '"':
                _s, i, closed = _read_string(buf, i + 1)
                if not closed:
                    return None
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return None
    # number / true / false / null
    j = i
    while j < n and buf[j] not in ",}] \t\r\n":
        j += 1
    return j if j < n else None


def extract_partial_string(buf: str, key: str) -> Optional[str]:
    """Return the (possibly incomplete) string value of top-level ``key``
    in a partial JSON object, or ``None`` if it hasn't started yet.

    ``buf`` is the concatenation of tool-input JSON deltas so far, e.g.
    ``'{"recipient": "self", "message": "Hel'`` → ``"Hel"`` for
    ``key="message"``. Only top-level keys are matched; nested objects
    and non-string values are skipped. Never raises.
    """
    found = _extract(buf, key)
    return None if found is None else found[0]


def _extract(buf: str, key: str) -> Optional[tuple[str, bool]]:
    """``(value, closed)`` for top-level string ``key``, else None."""
    try:
        n = len(buf)
        i = _skip_ws(buf, 0)
        if i >= n or buf[i] != "{":
            return None
        i += 1
        while True:
            i = _skip_ws(buf, i)
            if i >= n:
                return None
            if buf[i] == ",":
                i += 1
                continue
            if buf[i] == "}":
                return None
            if buf[i] != '"':
                return None
            name, i, closed = _read_string(buf, i + 1)
            if not closed:
                return None
            i = _skip_ws(buf, i)
            if i >= n:
                return None
            if buf[i] != ":":
                return None
            i = _skip_ws(buf, i + 1)
            if i >= n:
                return None
            if name == key:
                if buf[i] != '"':
                    return None
                value, _j, closed = _read_string(buf, i + 1)
                return value, closed
            nxt = _skip_value(buf, i)
            if nxt is None:
                return None
            i = nxt
    except Exception:  # noqa: BLE001 — tolerant by contract
        return None


# ---------------------------------------------------------------------------
# DraftStreamer


class _ToolBlock:
    __slots__ = ("buf", "is_send", "reply_index", "recipient_ok", "last_text")

    def __init__(self, is_send: bool) -> None:
        self.buf: list[str] = []
        self.is_send = is_send
        self.reply_index: Optional[int] = None
        # None = recipient not parsed yet; True = self; False = elsewhere.
        self.recipient_ok: Optional[bool] = None
        self.last_text = ""


class DraftStreamer(NullHandler):
    """Kernel handler that pushes live reply drafts to one CLI/WS channel.

    One instance per turn. ``push`` is the transport's
    ``push_lifecycle_event`` (async ``(channel, event) -> None``).
    """

    def __init__(
        self,
        *,
        push: Callable[[Any, dict], Any],
        channel: Any,
        turn_id: str,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        trace: bool = False,
        wall: Callable[[], float] = time.time,
        trace_interval_s: float = TRACE_MIN_INTERVAL_S,
    ) -> None:
        self._push = push
        self.channel = channel
        self.turn_id = turn_id
        self._min_interval = min_interval_s
        self._clock = clock
        self._next_index = 0
        self._blocks: dict[str, _ToolBlock] = {}
        # Self-addressed send_message reply indexes in call order.
        # ``_completed``: its tool block finished (on_tool_use seen);
        # ``_finalized``: the daemon delivered it (finalize seen). The
        # two can arrive in either order (the SDK may run the MCP tool
        # before the AssistantMessage reaches us).
        self._order: list[int] = []
        self._completed: set[int] = set()
        # Text-fallback draft (the plain assistant text of the turn).
        self._text_parts: list[str] = []
        self._text_index: Optional[int] = None
        self._text_enabled = True
        # Last push time + last-pushed text per reply index (throttle).
        self._last_push: dict[int, float] = {}
        self._pushed_text: dict[int, str] = {}
        self._unpushed: dict[int, tuple[str, str]] = {}
        self._finalized: set[int] = set()
        # Draft indexes that came from the plain-text fallback.
        self._text_indexes: set[int] = set()
        self._activity: Optional[str] = None
        # Set by the daemon when the turn errored: keep partial drafts.
        self.turn_failed = False
        self.closed = False
        self.failed = False
        # Trace mode (owner console opt-in): thinking + tool-call steps.
        self.trace = bool(trace)
        self._wall = wall
        self._trace_interval = trace_interval_s
        self._steps: dict[str, dict] = {}
        self._thinking_by_key: dict[str, str] = {}
        self._thinking_raw: dict[str, list[str]] = {}
        self._thinking_order: list[str] = []
        self._thinking_synced = 0
        self._step_seq = 0
        self._step_last_push: dict[str, float] = {}
        self._step_dirty: set[str] = set()

    # -- helpers -------------------------------------------------------

    def _alloc(self) -> int:
        idx = self._next_index
        self._next_index += 1
        return idx

    async def _emit(self, event: dict) -> None:
        try:
            await self._push(self.channel, event)
        except Exception:  # noqa: BLE001
            # A dead client connection is not our problem; a bug is.
            # Either way: stop streaming, never propagate.
            self.failed = True
            log.debug("draft push failed; disabling drafts for turn", exc_info=True)

    async def _draft(self, idx: int, text: str, source: str, *, force: bool = False) -> None:
        if not text or self._pushed_text.get(idx) == text:
            self._unpushed.pop(idx, None)
            return
        now = self._clock()
        last = self._last_push.get(idx)
        if not force and last is not None and now - last < self._min_interval:
            self._unpushed[idx] = (text, source)
            return
        self._unpushed.pop(idx, None)
        self._last_push[idx] = now
        self._pushed_text[idx] = text
        await self._emit(
            {
                "type": "draft",
                "turn_id": self.turn_id,
                "reply_index": idx,
                "text": text,
                "source": source,
            }
        )

    async def _flush(self, idx: int) -> None:
        pending = self._unpushed.get(idx)
        if pending is not None:
            await self._draft(idx, pending[0], pending[1], force=True)

    async def _cancel(self, idx: int) -> None:
        self._unpushed.pop(idx, None)
        if idx in self._pushed_text and idx not in self._finalized:
            self._pushed_text.pop(idx, None)
            await self._emit(
                {"type": "draft_cancel", "turn_id": self.turn_id, "reply_index": idx}
            )

    async def _disable_text(self) -> None:
        """Alice called send_message: her plain text is narration, not
        the reply (the fallback won't fire). Retire the text draft."""
        self._text_enabled = False
        if self._text_index is not None:
            await self._cancel(self._text_index)

    def _active(self) -> bool:
        return not (self.closed or self.failed)

    async def _set_activity(self, state: str) -> None:
        if self._activity == state:
            return
        self._activity = state
        await self._emit({"type": "activity", "turn_id": self.turn_id, "state": state})

    # -- trace helpers (trace mode only) -------------------------------

    def _evict_oldest_step(self) -> None:
        """Make room for a new step: drop the oldest finished step (else
        the oldest). The trace is a sliding window over the NEWEST steps —
        keeping the first ``TRACE_MAX_STEPS`` froze the live block on long
        turns while Alice kept working. Clients apply the same window."""
        victim = next((k for k, v in self._steps.items() if v.get("state") != "running"), None)
        if victim is None:
            victim = next(iter(self._steps))
        self._steps.pop(victim, None)
        self._thinking_raw.pop(victim, None)
        self._step_last_push.pop(victim, None)
        self._step_dirty.discard(victim)

    def _new_step(self, kind: str, sid: Optional[str] = None, **fields: Any) -> Optional[dict]:
        while self._steps and len(self._steps) >= TRACE_MAX_STEPS:
            self._evict_oldest_step()
        self._step_seq += 1
        sid = sid or f"s{self._step_seq}"
        step = {"id": sid, "kind": kind, "state": "running", "started": round(self._wall(), 3)}
        step.update(fields)
        self._steps[sid] = step
        return step

    async def _push_step(self, step: dict, *, force: bool = True) -> None:
        sid = step["id"]
        now = self._clock()
        last = self._step_last_push.get(sid)
        if not force and last is not None and now - last < self._trace_interval:
            self._step_dirty.add(sid)
            return
        self._step_dirty.discard(sid)
        self._step_last_push[sid] = now
        await self._emit({"type": "trace", "turn_id": self.turn_id, "step": dict(step)})

    def _thinking_text(self, sid: str) -> str:
        raw = "".join(self._thinking_raw.get(sid, ()))
        return truncate(redact_text(raw), TRACE_THINKING_CAP)

    async def _thinking_open(self, key: str) -> None:
        if key in self._thinking_by_key:
            return
        step = self._new_step("thinking", text="")
        if step is None:
            return
        self._thinking_by_key[key] = step["id"]
        self._thinking_raw[step["id"]] = []
        self._thinking_order.append(step["id"])
        await self._push_step(step)

    async def _thinking_delta(self, key: str, text: str) -> None:
        if key not in self._thinking_by_key:
            await self._thinking_open(key)
        sid = self._thinking_by_key.get(key)
        if sid is None or not text:
            return
        buf = self._thinking_raw.get(sid)
        step = self._steps.get(sid)
        if buf is None or step is None:
            return  # evicted from the trace window
        if sum(len(x) for x in buf) > TRACE_THINKING_CAP * 2:
            return  # already far past the cap; stop growing
        buf.append(text)
        step["text"] = self._thinking_text(sid)
        await self._push_step(step, force=False)

    async def _thinking_close(self, sid: str, full: Optional[str] = None) -> None:
        step = self._steps.get(sid)
        if step is None:
            return
        if full is not None:
            self._thinking_raw[sid] = [full]
            step["text"] = self._thinking_text(sid)
        if step["state"] == "running":
            step["state"] = "done"
            step["ended"] = round(self._wall(), 3)
        await self._push_step(step)

    async def _trace_tool_use(self, name: str, input: Any, id: str) -> None:
        sid = f"tc:{id}" if id else None
        if sid is not None and sid in self._steps:
            return
        step = self._new_step(
            "tool",
            sid,
            name=str(name or "tool")[:TRACE_NAME_CAP],
            input=preview(send_log.tool_input(name, input), TRACE_INPUT_CAP),
        )
        if step is not None:
            await self._push_step(step)

    async def _trace_tool_result(self, tool_use_id: str, content: Any, is_error: bool) -> None:
        step = self._steps.get(f"tc:{tool_use_id}")
        if step is None:
            return
        step["result"] = preview(send_log.tool_result(content), TRACE_RESULT_CAP)
        step["state"] = "error" if is_error else "done"
        step["ended"] = round(self._wall(), 3)
        await self._push_step(step)

    async def _trace_flush(self) -> None:
        for sid in list(self._step_dirty):
            step = self._steps.get(sid)
            if step is not None:
                await self._push_step(step)
        self._step_dirty.clear()

    # -- kernel handler surface ---------------------------------------

    async def on_stream_delta(self, delta: StreamDelta) -> None:
        if not self._active():
            return
        try:
            await self._on_delta(delta)
        except Exception:  # noqa: BLE001
            self.failed = True
            log.exception("draft streamer failed; drafts off for this turn")

    async def _on_delta(self, d: StreamDelta) -> None:
        if d.kind == "thinking_start":
            # Drafts never carry thinking text — just the fact. Trace
            # mode opens a (redacted) thinking step for the block.
            await self._set_activity("thinking")
            if self.trace:
                await self._thinking_open(d.key)
            return
        if d.kind == "thinking":
            if self.trace:
                await self._thinking_delta(d.key, d.delta)
            return
        if d.kind == "tool_start":
            # A new tool block ends any thinking phase.
            self._activity = None
            is_send = (d.name or "") in _SEND_MESSAGE_NAMES
            self._blocks[d.key] = _ToolBlock(is_send)
            if is_send:
                await self._disable_text()
            return
        if d.kind == "tool_input":
            blk = self._blocks.get(d.key)
            if blk is None or not blk.is_send or blk.recipient_ok is False:
                return
            blk.buf.append(d.delta)
            raw = "".join(blk.buf)
            if blk.recipient_ok is None:
                found = _extract(raw, "recipient")
                # Decide only once the recipient string is complete.
                if found is None or not found[1]:
                    return
                blk.recipient_ok = found[0].strip().lower() in _SELF_RECIPIENTS
                if not blk.recipient_ok:
                    return
                blk.reply_index = self._alloc()
                self._order.append(blk.reply_index)
            text = extract_partial_string(raw, "message")
            if text and blk.reply_index is not None:
                blk.last_text = text
                await self._set_activity("writing")
                await self._draft(blk.reply_index, text, "send_message")
            return
        if d.kind == "text":
            if not self._text_enabled or not d.delta:
                return
            self._text_parts.append(d.delta)
            if self._text_index is None:
                self._text_index = self._alloc()
                self._text_indexes.add(self._text_index)
            await self._set_activity("writing")
            # Mirror the fallback's ``final_text.strip()`` so the draft
            # and the delivered text line up.
            await self._draft(self._text_index, "".join(self._text_parts).strip(), "text")
            return
        if d.kind == "block_end":
            if self.trace and d.key in self._thinking_by_key:
                await self._thinking_close(self._thinking_by_key[d.key])
                return
            blk = self._blocks.get(d.key)
            if blk is not None and blk.reply_index is not None:
                await self._flush(blk.reply_index)
            elif self._text_index is not None:
                await self._flush(self._text_index)

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:
        """Completed tool block. For send_message this is authoritative:
        push the full message as the last draft (covers backends that
        never streamed input deltas). Trace mode also records every
        completed tool call as a step."""
        if not self._active():
            return
        if self.trace:
            try:
                await self._trace_tool_use(name, input, id)
            except Exception:  # noqa: BLE001
                log.debug("trace tool_use failed", exc_info=True)
        if name not in _SEND_MESSAGE_NAMES:
            return
        try:
            await self._disable_text()
            if not isinstance(input, dict):
                return
            rec = str(input.get("recipient") or "").strip().lower()
            if rec not in _SELF_RECIPIENTS:
                return
            idx = next((c for c in self._order if c not in self._completed), None)
            if idx is None:
                idx = self._alloc()
                self._order.append(idx)
            self._completed.add(idx)
            if idx in self._finalized:
                return
            msg = input.get("message")
            if isinstance(msg, str) and msg:
                await self._draft(idx, msg, "send_message", force=True)
        except Exception:  # noqa: BLE001
            self.failed = True
            log.exception("draft streamer on_tool_use failed")

    async def on_tool_result(self, tool_use_id: str, content: Any, is_error: bool) -> None:
        if not self.trace or not self._active():
            return
        try:
            await self._trace_tool_result(tool_use_id, content, is_error)
        except Exception:  # noqa: BLE001
            log.debug("trace tool_result failed", exc_info=True)

    async def on_thinking(self, text: str) -> None:
        """Completed reasoning block (authoritative text). Syncs the
        oldest streamed thinking step, or adds one for backends that
        never streamed thinking deltas."""
        if not self.trace or not self._active() or not text:
            return
        try:
            if self._thinking_synced < len(self._thinking_order):
                sid = self._thinking_order[self._thinking_synced]
            else:
                step = self._new_step("thinking", text="")
                if step is None:
                    return
                sid = step["id"]
                self._thinking_order.append(sid)
            self._thinking_synced += 1
            await self._thinking_close(sid, full=text)
        except Exception:  # noqa: BLE001
            log.debug("trace on_thinking failed", exc_info=True)

    # -- daemon surface ------------------------------------------------

    async def finalize(
        self, text: str, attachments: Optional[list[dict]] = None
    ) -> None:
        """Called by the daemon's ``_send_message`` when a reply goes out
        on this streamer's channel. Emits ``reply`` for the matching
        draft (oldest pending send_message, else the text draft, else a
        fresh index) so the client swaps the draft for the final text.

        ``attachments`` — ``[{path, name, bytes, content_type}]`` for the
        files riding this reply (see :func:`persist_reply_attachments`).
        The key is omitted when there are none, so old clients see the
        exact same event."""
        if self.closed:
            return
        try:
            idx = next((c for c in self._order if c not in self._finalized), None)
            if idx is None and self._text_index is not None and self._text_index not in self._finalized:
                idx = self._text_index
            if idx is None:
                idx = self._alloc()
                self._order.append(idx)
            self._finalized.add(idx)
            self._unpushed.pop(idx, None)
            if not self.failed:
                event: dict[str, Any] = {
                    "type": "reply",
                    "turn_id": self.turn_id,
                    "reply_index": idx,
                    "text": text,
                }
                if attachments:
                    event["attachments"] = list(attachments)
                await self._emit(event)
        except Exception:  # noqa: BLE001
            self.failed = True
            log.exception("draft finalize failed")

    async def close(self, *, failed: bool = False) -> None:
        """Turn over. Never retract partial reply content: a failed turn
        (``failed`` / :attr:`turn_failed`) cancels nothing. A clean turn
        cancels the narration text draft, and — only if some reply was
        delivered — any other unfinished draft (a superseded attempt)."""
        if self.closed:
            return
        try:
            if self.trace and not self.failed:
                await self._trace_flush()
                for sid in self._thinking_order:
                    if self._steps.get(sid, {}).get("state") == "running":
                        await self._thinking_close(sid)
        except Exception:  # noqa: BLE001
            log.debug("trace close failed", exc_info=True)
        try:
            keep_all = failed or self.turn_failed
            if not self.failed and not keep_all:
                # A clean turn that delivered a reply: any other open
                # draft was narration or a superseded send attempt.
                delivered = bool(self._finalized)
                for idx in sorted(self._pushed_text):
                    if idx in self._finalized:
                        continue
                    if delivered or idx in self._text_indexes:
                        await self._cancel(idx)
        except Exception:  # noqa: BLE001
            log.exception("draft close failed")
        finally:
            self.closed = True

