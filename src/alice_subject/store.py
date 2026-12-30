"""The requests, each as an A2A task in a file of its own, so that a restart loses none.

========================  =============================================
``TASK_STATE_SUBMITTED``  accepted, waiting for its turn
``TASK_STATE_WORKING``    being worked on
``TASK_STATE_COMPLETED``  done
``TASK_STATE_REJECTED``   declined
``TASK_STATE_FAILED``     failed
========================  =============================================

The last message of the status is the reason or the answer, in plain words. News she has for the household are tasks of
her own, done from the start, in the context ``news``.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import pathlib
import re
import time
import uuid
from typing import Any, Callable, Optional

from a2a.helpers import get_message_text, new_text_message
from a2a.server.context import ServerCallContext
from a2a.server.tasks import TaskStore
from a2a.types import ListTasksRequest, ListTasksResponse, Role, Task, TaskState, TaskStatus
from google.protobuf.json_format import MessageToDict, ParseDict

log = logging.getLogger(__name__)

NEWS = "news"
WAITING, WORKING = TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING
DONE, DECLINED, FAILED = TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_REJECTED, TaskState.TASK_STATE_FAILED
OPEN = (WAITING, WORKING)
WORDS = {WAITING: "accepted", WORKING: "being worked on", DONE: "done", DECLINED: "declined", FAILED: "failed"}
KEEP_DAYS = 90
_ID = re.compile(r"[0-9a-fA-F-]{8,64}")


def said(task: Task) -> str:
    """The reason or the answer."""
    return get_message_text(task.status.message) if task.status.HasField("message") else ""


def asked(task: Task) -> str:
    return get_message_text(task.history[0]) if task.history else ""


def about(task: Task) -> dict[str, Any]:
    """Who asked, from where, for what kind of thing: from the ticket."""
    return MessageToDict(task.metadata)


class Requests(TaskStore):
    def __init__(self, folder: pathlib.Path) -> None:
        self._folder = folder
        #: Called when a request has been accepted and is on disk.
        self.on_new: Callable[[], None] = lambda: None
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._tasks: dict[str, Task] = {}
        old = time.time() - KEEP_DAYS * 86400
        for path in sorted(folder.glob("*.json")):
            try:
                task = ParseDict(json.loads(path.read_text(encoding="utf-8")), Task())
            except Exception:  # noqa: BLE001 — one bad file isn't the end of the others
                log.exception("subject agents: %s can't be read", path)
                continue
            if task.status.state not in OPEN and task.status.timestamp.seconds < old:
                path.unlink(missing_ok=True)
            else:
                self._tasks[task.id] = task

    # -- for the A2A server -------------------------------------------------

    async def save(self, task: Task, context: Optional[ServerCallContext] = None) -> None:
        # The server saves a moment later what was accepted. She may have begun by then.
        if task.id not in self._tasks:
            self.put(task)
            self.on_new()

    async def get(self, task_id: str, context: Optional[ServerCallContext] = None) -> Optional[Task]:
        task = self._tasks.get(task_id)
        return _copy(task) if task is not None else None

    async def list(self, params: ListTasksRequest, context: Optional[ServerCallContext] = None) -> ListTasksResponse:
        found = [t for t in self.newest() if not params.context_id or t.context_id == params.context_id]
        size = params.page_size or 50
        return ListTasksResponse(tasks=[_copy(t) for t in found[:size]], page_size=size, total_size=len(found))

    async def delete(self, task_id: str, context: Optional[ServerCallContext] = None) -> None:
        if self._tasks.pop(task_id, None) is not None:
            (self._folder / f"{task_id}.json").unlink(missing_ok=True)

    # -- for the agent --------------------------------------------------------

    def put(self, task: Task) -> None:
        if not _ID.fullmatch(task.id):
            raise ValueError("not the id of a request")
        if not task.status.timestamp.seconds:
            task.status.timestamp.GetCurrentTime()
        self._tasks[task.id] = _copy(task)
        tmp = self._folder / f".{task.id}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(MessageToDict(task), fh, ensure_ascii=False)
        os.replace(tmp, self._folder / f"{task.id}.json")

    def newest(self) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda t: t.status.timestamp.ToNanoseconds(), reverse=True)

    def open(self) -> list[Task]:
        """Those nobody has finished, the longest waiting first."""
        return [_copy(t) for t in sorted((t for t in self._tasks.values() if t.status.state in OPEN),
                                         key=lambda t: about(t).get("at", 0))]

    def move(self, task_id: str, state: int, text: str = "", **more: Any) -> Task:
        """One that is over stays as it is."""
        task = _copy(self._tasks[task_id])
        if task.status.state not in OPEN:
            return task
        task.status.CopyFrom(status(state, text))
        task.metadata.update(more)
        self.put(task)
        return task

    def news(self, text: str) -> Task:
        task = Task(id=str(uuid.uuid4()), context_id=NEWS, status=status(DONE, text))
        self.put(task)
        return task

    def news_today(self) -> int:
        today = dt.date.today()
        return sum(t.context_id == NEWS and dt.datetime.fromtimestamp(t.status.timestamp.seconds).date() == today
                   for t in self._tasks.values())


def _copy(task: Task) -> Task:
    out = Task()
    out.CopyFrom(task)
    return out


def status(state: int, text: str = "") -> TaskStatus:
    out = TaskStatus(state=state)
    if text:
        out.message.CopyFrom(new_text_message(text=text, role=Role.ROLE_AGENT))
    out.timestamp.GetCurrentTime()
    return out
