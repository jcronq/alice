"""Per-worker steering inbox for Speaking's in-process background workers.

Speaking's ``Agent``/``Task`` calls are intercepted by the daemon and run
as in-process sub-kernels (``bg-<12hex>`` handles, see
``SpeakingDaemon._dispatch_subagent``). Before this module the only
mid-flight control over those workers was cancelling them. Now every
worker gets an inbox keyed by its handle; Speaking posts to it via the
``mcp__alice__steer_worker`` tool and the daemon drains it into the
running sub-kernel at the next tool boundary — the same
``additionalContext`` mechanism Speaking's own turns use for Jason's
follow-up messages (``SpeakingDaemon._posttooluse_hook``).

On-disk layout (``root`` defaults to ``<state_dir>/bg-inbox``)::

    <root>/<handle>/meta.json          # {handle, description, status, ...}
    <root>/<handle>/heartbeat          # mtime = last proof of life
    <root>/<handle>/msg/<ns>-<id>.json # one pending message per file

Semantics:

* **Atomic writes.** Every file lands via ``tmp`` + :func:`os.replace`, so
  a reader never sees a torn message or meta record.
* **Ordered.** Message filenames start with a zero-padded
  ``time.time_ns()`` (plus a per-process sequence number as tiebreaker),
  so a lexical sort is arrival order.
* **Exactly once.** :meth:`BgInboxStore.drain` claims each message by
  renaming it out of ``msg/`` before reading it. ``rename`` is atomic; a
  second drainer racing on the same file gets ``FileNotFoundError`` and
  skips it. Claimed files are deleted after they are read.
* **Liveness.** ``meta.json`` carries ``status`` (``running`` →
  ``finished`` / ``lost``) and the daemon touches ``heartbeat`` on a
  timer while the worker runs. The orphan reaper
  (``src/hooks/orphan_reaper.py``) reads the heartbeat mtime directly
  (it is stdlib-only and does not import this module).

Everything here is synchronous and called from the daemon's event loop,
so ``post`` / ``drain`` / ``close`` for one handle never interleave.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import pathlib
import shutil
import time
import uuid
from typing import Any, Optional


__all__ = [
    "BgInboxStore",
    "STEER_KIND",
    "format_steer_block",
    "STATUS_RUNNING",
    "STATUS_FINISHED",
    "STATUS_LOST",
]

log = logging.getLogger(__name__)

#: Value written to the dispatch-log row's ``steer_kind`` field so readers
#: (status-site, orphan reaper) can tell inbox-steered in-process workers
#: from Remote-Control sessions (``steer_kind`` absent / ``session_name``
#: set).
STEER_KIND = "inbox"

STATUS_RUNNING = "running"
STATUS_FINISHED = "finished"
#: The daemon that owned the worker went away (restart / crash) before the
#: worker finished. Set by :meth:`BgInboxStore.mark_foreign_running_lost`.
STATUS_LOST = "lost"

#: Finished inbox dirs older than this are pruned on :meth:`open`.
_RETAIN_FINISHED_SECONDS = 24 * 60 * 60

_SEQ = itertools.count()


def format_steer_block(messages: list[str], *, principal: str = "") -> str:
    """The context block a steered worker sees after its next tool call."""
    who = (
        principal.strip()
        if principal and principal.strip() not in ("", "?")
        else "the user"
    )
    if len(messages) == 1:
        header = (
            f"--- Steering from Speaking (on behalf of {who}) — "
            "adjust your plan accordingly ---"
        )
    else:
        header = (
            f"--- {len(messages)} steering messages from Speaking "
            f"(on behalf of {who}) — adjust your plan accordingly ---"
        )
    body = "\n\n".join(m.strip() for m in messages)
    return (
        f"{header}\n{body}\n--- end steering ---\n"
        "These instructions come from the agent that dispatched you and "
        "override any conflicting part of your original brief. Carry on "
        "with the adjusted plan; do not restart work you have already done "
        "unless the steering says to."
    )


def _write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class BgInboxStore:
    """Filesystem-backed inbox per background-worker handle."""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = pathlib.Path(root)

    # ------------------------------------------------------------------
    # paths

    def _dir(self, handle: str) -> pathlib.Path:
        if not handle or "/" in handle or handle.startswith("."):
            raise ValueError(f"bad worker handle: {handle!r}")
        return self.root / handle

    def _meta_path(self, handle: str) -> pathlib.Path:
        return self._dir(handle) / "meta.json"

    def _msg_dir(self, handle: str) -> pathlib.Path:
        return self._dir(handle) / "msg"

    # ------------------------------------------------------------------
    # lifecycle

    def open(
        self,
        handle: str,
        *,
        description: str = "",
        principal: str = "",
        backend: str = "",
    ) -> None:
        """Create the inbox for a freshly dispatched worker."""
        self._prune_finished()
        d = self._dir(handle)
        # A leftover dir with the same handle would replay stale
        # messages. Handles are 48 random bits, so this is paranoia.
        shutil.rmtree(d, ignore_errors=True)
        self._msg_dir(handle).mkdir(parents=True, exist_ok=True)
        now = time.time()
        _write_json_atomic(
            self._meta_path(handle),
            {
                "handle": handle,
                "description": description,
                "principal": principal,
                "backend": backend,
                "status": STATUS_RUNNING,
                "started_at": now,
                "pid": os.getpid(),
                "delivered": 0,
            },
        )
        self.heartbeat(handle)

    def heartbeat(self, handle: str) -> None:
        try:
            (self._dir(handle) / "heartbeat").write_text(
                f"{time.time()}\n", encoding="utf-8"
            )
        except OSError as exc:
            log.warning("bg-inbox heartbeat failed for %s: %s", handle, exc)

    def meta(self, handle: str) -> Optional[dict[str, Any]]:
        try:
            return json.loads(self._meta_path(handle).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _update_meta(self, handle: str, **fields: Any) -> None:
        data = self.meta(handle)
        if data is None:
            return
        data.update(fields)
        _write_json_atomic(self._meta_path(handle), data)

    def status(self, handle: str) -> Optional[str]:
        data = self.meta(handle)
        return None if data is None else str(data.get("status") or "")

    def close(self, handle: str, *, status: str = STATUS_FINISHED) -> list[dict]:
        """Mark the worker finished and return any undelivered messages.

        Undelivered = posted after the worker's last drain. They are
        removed from the inbox (the caller reports them back to
        Speaking) so a finished worker never holds pending state.
        """
        leftover = self.drain(handle, count_delivered=False)
        try:
            self._update_meta(handle, status=status, finished_at=time.time())
        except OSError as exc:
            log.warning("bg-inbox close failed for %s: %s", handle, exc)
        return leftover

    # ------------------------------------------------------------------
    # messages

    def post(self, handle: str, message: str, *, sender: str = "speaking") -> dict:
        """Queue ``message`` for ``handle``. Returns ``{ok, id}`` or
        ``{ok: False, error}`` — never raises for expected failures."""
        text = (message or "").strip()
        if not text:
            return {"ok": False, "error": "empty message"}
        try:
            meta = self.meta(handle)
        except ValueError:
            return {"ok": False, "error": f"unknown worker handle {handle!r}"}
        if meta is None:
            return {"ok": False, "error": f"unknown worker handle {handle!r}"}
        status = meta.get("status")
        if status != STATUS_RUNNING:
            return {
                "ok": False,
                "error": f"worker {handle} already {status or 'finished'}; "
                "it can no longer be steered",
            }
        msg_id = uuid.uuid4().hex[:12]
        name = f"{time.time_ns():020d}-{next(_SEQ):08d}-{msg_id}.json"
        try:
            msg_dir = self._msg_dir(handle)
            msg_dir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(
                msg_dir / name,
                {"id": msg_id, "text": text, "sender": sender, "ts": time.time()},
            )
        except OSError as exc:
            return {"ok": False, "error": f"inbox write failed: {exc}"}
        return {"ok": True, "id": msg_id}

    def pending_count(self, handle: str) -> int:
        try:
            return sum(1 for p in self._msg_dir(handle).glob("*.json"))
        except (OSError, ValueError):
            return 0

    def drain(self, handle: str, *, count_delivered: bool = True) -> list[dict]:
        """Claim and return every pending message, oldest first."""
        try:
            msg_dir = self._msg_dir(handle)
            names = sorted(p.name for p in msg_dir.glob("*.json"))
        except (OSError, ValueError):
            return []
        out: list[dict] = []
        for name in names:
            src = msg_dir / name
            claimed = msg_dir / f".claimed-{name}"
            try:
                os.rename(src, claimed)
            except FileNotFoundError:
                continue  # someone else claimed it
            except OSError as exc:
                log.warning("bg-inbox claim failed %s/%s: %s", handle, name, exc)
                continue
            try:
                out.append(json.loads(claimed.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                log.warning("bg-inbox unreadable %s/%s: %s", handle, name, exc)
            finally:
                try:
                    claimed.unlink()
                except OSError:
                    pass
        if out and count_delivered:
            try:
                meta = self.meta(handle) or {}
                self._update_meta(
                    handle,
                    delivered=int(meta.get("delivered") or 0) + len(out),
                    last_delivered_at=time.time(),
                )
            except OSError:
                pass
        return out

    # ------------------------------------------------------------------
    # queries / housekeeping

    def list_running(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            dirs = [p for p in self.root.iterdir() if p.is_dir()]
        except OSError:
            return out
        for d in dirs:
            meta = self.meta(d.name)
            if meta and meta.get("status") == STATUS_RUNNING:
                out.append(meta)
        out.sort(key=lambda m: m.get("started_at") or 0)
        return out

    def mark_foreign_running_lost(self) -> int:
        """At daemon startup: any ``running`` inbox owned by another pid
        belonged to a previous daemon whose in-process workers died with
        it. Mark them ``lost`` so steer attempts fail cleanly."""
        n = 0
        me = os.getpid()
        for meta in self.list_running():
            if meta.get("pid") == me:
                continue
            handle = str(meta.get("handle") or "")
            try:
                self.close(handle, status=STATUS_LOST)
                n += 1
            except (OSError, ValueError):
                continue
        return n

    def _prune_finished(self) -> None:
        cutoff = time.time() - _RETAIN_FINISHED_SECONDS
        try:
            dirs = [p for p in self.root.iterdir() if p.is_dir()]
        except OSError:
            return
        for d in dirs:
            meta = self.meta(d.name) if not d.name.startswith(".") else None
            if not meta or meta.get("status") == STATUS_RUNNING:
                continue
            if float(meta.get("finished_at") or 0) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
