"""Synthetic completion event for background sub-agent dispatches.

The :class:`mcp__alice__dispatch_background_task` tool fires off a
sub-agent in an asyncio task, returns a handle to Alice immediately,
and lets her parent turn end naturally. When the sub-agent eventually
finishes, the daemon-owned waiter pushes a
:class:`BackgroundTaskCompleteEvent` onto the dispatcher queue.

The dispatcher routes that event through
:class:`BackgroundTaskCompletionSource` to
:func:`alice_speaking._dispatch.handle_background_task_complete`,
which starts a fresh turn so Alice can read the result and decide
what to forward to the originating channel (Signal/Discord/CLI).

This source has no producer — events are pushed by the tool's
asyncio task lifecycle, not polled. :meth:`producer` returns None
to signal that to the daemon's startup loop.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from core.note_fields import NOBODY_KNOWS, NoteFields
from core.note_fields import read as read_note_fields

from ..transports.base import ChannelRef, DaemonContext

if TYPE_CHECKING:
    from ..home_box import Whose
    from ..other_people import OtherPerson
    from ..soul import Audience


log = logging.getLogger(__name__)


@dataclass
class BackgroundTaskCompleteEvent:
    """A background sub-agent has finished; deliver the result to Alice.

    Attributes:
        handle: The ``bg-<uuid>`` correlation id returned to Alice when
            she dispatched the task. Lets her map the completion back
            to the user-facing promise she made at dispatch time.
        description: The short label Alice gave the task at dispatch.
            Surfaced in the new-turn prompt so she has context.
        result_text: The sub-agent's final text output. Empty when the
            sub-agent crashed or returned no text — :attr:`is_error`
            disambiguates.
        is_error: True if the sub-agent raised or returned an error
            result. The handler uses this to frame the prompt
            differently ("X failed:" vs "X completed:").
        channel: The originating reply channel captured at dispatch
            time. Restored on ``ctx._current_reply_channel`` for the
            new turn so Alice's ``send_message(recipient="self")``
            routes back to whoever originally asked.
        principal_name: Display name of the principal who originally
            triggered the dispatch. Surfaced in the prompt for
            context and used for outbound event tagging.
        item_slug: Status-site item slug this dispatch is in service
            of, or ``None`` when the dispatch doesn't tie to a WoY
            item (most generic Agent / Bash calls). When set, the
            completion handler emits the ended-at stage-run POST so
            the item's stage dots advance from running → terminal.
            See :mod:`alice_speaking.stage_run_client`.
        stage: Which stage-timeline bucket (``design`` / ``build`` /
            ``review``) the dispatch belongs to. Only meaningful when
            ``item_slug`` is set; ignored otherwise.
        started_at: ISO string captured at dispatch time, echoed back
            on the ended-at POST so the latest-run tooltip can show
            both anchors. Empty when stage-run emission is disabled.
    """

    handle: str
    description: str
    result_text: str
    is_error: bool
    channel: Optional[ChannelRef]
    principal_name: str
    item_slug: Optional[str] = None
    stage: Optional[str] = None
    started_at: str = ""
    #: ``"agent"`` for a sub-agent, ``"command"`` for a background shell
    #: command (:mod:`.bg_command`), which owes no worker report; ``"cut_off"``
    #: for the news that a restart cut jobs off (:mod:`.open_jobs`).
    kind: str = "agent"
    #: The turn that started this job was allowed to see private vault
    #: notes, so the turn that delivers its result is too.
    may_look_up: bool = False
    #: Whether that turn could use ``search_notes``.
    may_search: bool = False
    #: Whom that turn was for (``calls.Turn.person``); bounds whom the turn
    #: with the result may call. ``None``: not known, so nobody.
    asked_by: Optional[str] = None
    #: Who would read or hear that turn's reply (soul pages; ``None`` = off
    #: or not known).
    audience: Optional[Audience] = None
    #: Whose turn that was, if they may not see the owner's things
    #: (:mod:`..other_people`). The turn with the result is theirs too.
    other: Optional[OtherPerson] = None
    #: Whose that turn's notes were: so are those on the result (:mod:`..note_owner`).
    noted: NoteFields = NOBODY_KNOWS
    #: Nothing of that turn is noted, so neither is anything of the result (:mod:`..private_notes`).
    unnoted: bool = False
    #: Who reads what comes of it (:mod:`..retrieval.readers`). ``None``: not told, so by ``noted``.
    readers: Optional[tuple[str, ...]] = None
    #: The group whose member wanted it, when the request came over the wall: transport, address, name,
    #: and "work" or "private" (:mod:`..wall`).
    from_group: Optional[tuple[str, str, str, str]] = None
    #: Has the job looked into notes or private files, or the turn that began it?
    looked: bool = False
    #: Whose the job is, for the closed room (:mod:`..home_box`): the turn with its result is theirs too.
    #: ``None``: from a time when that was off.
    whose: Optional[Whose] = None


def job_to_json(event: BackgroundTaskCompleteEvent) -> dict[str, Any]:
    job = dataclasses.asdict(event)
    if event.other is not None:
        job["other"]["files"] = sorted(event.other.files)
    if event.whose is not None:
        from ..home_box.whose import to_json

        job["whose"] = to_json(event.whose)
    return job


def job_from_json(job: dict[str, Any]) -> BackgroundTaskCompleteEvent:
    from ..home_box.whose import from_json
    from ..other_people import OtherPerson
    from ..soul import Audience

    whose = from_json(job.pop("whose", None))
    channel, audience, other = job.pop("channel"), job.pop("audience"), job.pop("other", None)
    noted = read_note_fields(job.pop("noted", {}))
    readers, group = job.pop("readers", None), job.pop("from_group", None)
    return BackgroundTaskCompleteEvent(
        **job,
        channel=ChannelRef(**channel) if channel else None,
        audience=Audience(**audience) if audience else None,
        other=OtherPerson(**{**other, "files": frozenset(other["files"])}) if other else None,
        noted=noted or NOBODY_KNOWS,
        readers=None if readers is None else tuple(readers),
        from_group=tuple(group) if group else None,
        whose=whose,
    )


class BackgroundTaskCompletionSource:
    """Internal-source wrapper for background-task completion routing.

    Mirrors :class:`SurfaceWatcher` / :class:`EmergencyWatcher` shape
    so the registry can route by ``event_type``. Difference: we have
    no producer (events are pushed directly by the tool's asyncio
    task callback), so :meth:`producer` returns None and the daemon
    skips supervision.
    """

    name = "background_tasks"
    event_type = BackgroundTaskCompleteEvent

    def producer(self, ctx: DaemonContext) -> Optional[asyncio.Task]:
        # No producer loop — events arrive via direct queue.put() from
        # the dispatch_background_task tool's per-subagent waiter.
        return None

    async def handle(
        self, ctx: DaemonContext, event: BackgroundTaskCompleteEvent
    ) -> None:
        # Late-bound to avoid a circular import: _dispatch imports
        # this module's event class for type hints, and this module
        # would otherwise import _dispatch for the handler function.
        from .._dispatch import handle_background_task_complete

        await handle_background_task_complete(ctx, event)
