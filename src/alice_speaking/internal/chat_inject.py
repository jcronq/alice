"""Chat-tab "Send now": a queued chat message jumps into the running turn.

A Chat-tab message sent while Speaking is busy waits as a ``type:
status-chat`` surface in ``inner/surface/`` (its bubble reads "Queued").
Tapping **Send now** on that bubble makes the status site drop a request
file next to it::

    inner/surface/.inject-<hash>.json   {"message_at", "surface", "text"}

The surface watcher picks requests up on its poll tick and hands each to
:meth:`SpeakingDaemon.inject_chat_message`, which reuses the mid-turn
injection path Signal follow-ups use (the mid-turn inbox, drained by the
Claude PostToolUse hook or the pi steer inbox), framed as a mid-turn
correction from Jason.

The surface itself stays the durable copy until the message is
delivered, so the message is never dropped:

* delivered into the turn → the surface is archived and a ``read`` status
  row clears the bubble's "Queued" tag; the still-queued surface event
  then finds no file and does nothing;
* not delivered (no turn in flight, the turn already replied, or it ended
  before another tool call) → the surface's own queued turn runs as
  normal, exactly as if Send now was never tapped.

The status site and Speaking share ``inner/surface/`` (separate
containers), so a request file is the whole transport — no new socket.
Stdlib-only apart from :mod:`status_site.chat_claim`.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger(__name__)

#: Request files the status site writes (dot-files: the surface watcher's
#: ``*.md`` glob never sees them).
REQUEST_GLOB = ".inject-*.json"
#: Mid-turn inbox key for Send-now chat injections. Separate from every
#: channel key: it targets whatever turn is in flight, not one channel.
INJECT_KEY = "inject:status-chat"
#: Turn kinds a correction never lands in (no live conversation).
NO_INJECT_TURN_KINDS = frozenset({"idle_flush"})
MAX_TEXT = 8000

__all__ = [
    "INJECT_KEY",
    "NO_INJECT_TURN_KINDS",
    "REQUEST_GLOB",
    "ChatInject",
    "archive_delivered",
    "format_block",
    "process_requests",
    "release_claim",
    "request_path",
]


@dataclass
class ChatInject:
    """One Send-now request: the stand-in "original event" the mid-turn
    inbox stores for it (never pushed back onto the dispatcher queue —
    the surface's own queued event is the fallback)."""

    message_at: str
    surface: pathlib.Path
    text: str


_OTHERS_RE = re.compile(
    r"^(voice_mode:\s*(table|counselor)|speaker:\s*(multiple|unknown|unconfirmed:.*))\s*$",
    re.M,
)


def others_may_hear(inj: ChatInject) -> bool:
    """True when the message was spoken with other people in the room, or by a
    voice nobody enrolled. An unreadable surface counts too."""
    try:
        return bool(_OTHERS_RE.search(inj.surface.read_text().split("\n---", 1)[0]))
    except OSError:
        return True


def request_path(surface_dir: pathlib.Path, message_at: str) -> pathlib.Path:
    return _claim_module().inject_request_path(surface_dir, message_at)


def format_block(texts: list[str]) -> str:
    """What the model sees after its next tool call."""
    head = (
        "--- Jason sent a mid-turn correction from the Chat tab (he tapped "
        "\"Send now\" on a message that was queued behind this turn) ---"
    )
    body = [f"Jason: {t}" for t in texts]
    tail = (
        "--- Read it before you continue. If it changes what he wants, "
        "change course now. Reply on the Chat tab (`status-chat \"...\"`), "
        "not Signal. ---"
    )
    return "\n".join([head, *body, tail])


def _claim_module():
    from status_site import chat_claim

    return chat_claim


def release_claim(surface_dir: pathlib.Path, message_at: str) -> None:
    """Undo an injection's ``delivered`` claim when the message falls back
    to its own turn, so Edit can still take it out of the queue. Best
    effort: Speaking's surface handler accepts its own ``delivered``
    claim, so a failed release never drops the message."""
    try:
        cc = _claim_module()
        p = cc.claim_path(surface_dir, message_at)
        if p.read_text().strip() == cc.DELIVERED:
            p.unlink()
    except Exception:  # noqa: BLE001
        log.debug("inject: claim release failed for %s", message_at, exc_info=True)


def archive_delivered(inj: ChatInject) -> None:
    """Delivered into a running turn: move the waiting surface to the
    dated handled-dir so its queued surface event finds nothing to run."""
    path = inj.surface
    try:
        body = path.read_text(errors="replace")
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("inject: could not read %s: %s", path.name, exc)
        return
    now = datetime.datetime.now().astimezone()
    dest_dir = path.parent / ".handled" / now.date().isoformat()
    trailer = (
        "\n\n---\n"
        f"resolved: {now.isoformat(timespec='seconds')}\n"
        "verdict: delivered mid-turn — Jason tapped Send now\n"
        "action_taken: injected into the running turn by the daemon\n"
    )
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        (dest_dir / path.name).write_text(body + trailer)
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        # Left in place the surface would run its own turn too: a repeat,
        # never a loss. Log loudly.
        log.warning("inject: archive failed for %s: %s", path.name, exc)


_FRONT_MESSAGE_AT = re.compile(r"^message_at:\s*(\S+)\s*$", re.M)
_FRONT_CHAT = re.compile(r"^type:\s*status-chat\s*$", re.M)


def _surface_matches(path: pathlib.Path, message_at: str) -> bool:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096).split("\n---", 1)[0]
    except OSError:
        return False
    m = _FRONT_MESSAGE_AT.search(head)
    return bool(_FRONT_CHAT.search(head) and m and m.group(1) == message_at)


def _parse(req: pathlib.Path, surface_dir: pathlib.Path) -> Optional[ChatInject]:
    try:
        data = json.loads(req.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    at = str(data.get("message_at") or "").strip()
    name = os.path.basename(str(data.get("surface") or ""))
    text = str(data.get("text") or "").strip()[:MAX_TEXT]
    if not at or not name.endswith(".md") or not text:
        return None
    return ChatInject(message_at=at, surface=surface_dir / name, text=text)


def _is_waiting_command(inj: ChatInject) -> bool:
    from .. import slash_commands

    try:
        typed = slash_commands.typed_command(inj.surface.read_text(errors="replace"))
    except OSError:
        return False
    return typed is not None and (typed.startswith("//") or slash_commands.is_command(typed))


def process_requests(ctx: Any, surface_dir: pathlib.Path) -> int:
    """Surface-watcher tick: consume every Send-now request file.

    Each request is removed once read; the outcome is in the daemon's
    event log (``chat_inject_*``). A request whose surface is gone was
    already delivered or taken back. Returns how many were injected.
    """
    try:
        reqs = sorted(pathlib.Path(surface_dir).glob(REQUEST_GLOB))
    except OSError:
        return 0
    injected = 0
    for req in reqs:
        inj = _parse(req, pathlib.Path(surface_dir))
        try:
            req.unlink()
        except FileNotFoundError:
            continue  # another tick got it
        except OSError as exc:
            log.warning("inject: could not consume %s: %s", req.name, exc)
            continue
        emit = getattr(getattr(ctx, "events", None), "emit", None)
        if inj is None:
            if emit:
                emit("chat_inject_bad_request", request=req.name)
            continue
        if not inj.surface.is_file() or not _surface_matches(inj.surface, inj.message_at):
            if emit:
                emit("chat_inject_gone", message_at=inj.message_at)
            continue
        if _is_waiting_command(inj):
            # It runs by itself when its turn comes; inside a running turn it
            # would only be read as text.
            if emit:
                emit("chat_inject_fallback", message_at=inj.message_at, reason="command")
            continue
        handler = getattr(ctx, "inject_chat_message", None)
        if handler is None:
            continue
        try:
            if handler(inj) == "injected":
                injected += 1
        except Exception:  # noqa: BLE001 — the queued surface is the fallback
            log.exception("inject: handler failed for %s", inj.message_at)
    return injected
