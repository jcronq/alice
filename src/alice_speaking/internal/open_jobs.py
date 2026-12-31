"""Background jobs that a restart cut off: she hears of them afterwards, with their briefs.

Jobs (``Agent`` workers and background commands) run inside the daemon and end with it. On
30 December 2026 eight of them did, were put down as finished with an empty result, and nobody told
her. So each job has a file here from its beginning to its end: whom it was for, what it was told to
do, and what was added later. A file that is there when the daemon starts belongs to a job that was
cut off. She gets one turn about all of them (one for each audience, should they differ), and only
when that has gone through are the files deleted. The briefs stay beside them for a week.

Of a job begun in a private conversation neither name nor brief is kept, only that there was one.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import pathlib
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from core.turn_failure import OUTAGES

from .background_task import BackgroundTaskCompleteEvent, job_from_json, job_to_json

log = logging.getLogger(__name__)

#: ``BackgroundTaskCompleteEvent.kind`` of the news about cut-off jobs.
CUT_OFF = "cut_off"
#: If the turn with the news broke off, she gets it again after this.
AGAIN_S = 600.0
_KEEP_BRIEFS_S = 7 * 86400
#: So many turns with the news failed, and it is set aside: maybe the news itself is the reason.
FAILURES = 2
#: Where to, within the folder, and how long it stays there.
ASIDE = "set-aside"
KEEP_ASIDE_S = 14 * 86400


@dataclass
class Job:
    """What is known of a job that hasn't ended."""

    event: BackgroundTaskCompleteEvent
    began: float
    #: ``None``: private.
    brief: Optional[str]
    added: list[str] = field(default_factory=list)
    #: Where its output went, if it is a command.
    output: str = ""
    #: Turns with the news of it that failed.
    failed: int = 0


class OpenJobs:
    """One file for each running job. Nothing here ever keeps a job from starting or ending."""

    def __init__(self, folder: pathlib.Path) -> None:
        self._folder = folder

    def _path(self, handle: str) -> pathlib.Path:
        return self._folder / f"{handle}.json"

    def _save(self, job: Job) -> None:
        doc = {**{f.name: getattr(job, f.name) for f in dataclasses.fields(job) if f.name != "event"},
               "job": job_to_json(job.event)}
        if not job.failed:
            del doc["failed"]           # an older version can read it, too
        _write(self._path(job.event.handle), json.dumps(doc, ensure_ascii=False))

    def began(self, event: BackgroundTaskCompleteEvent, brief: Optional[str], *, output: str = "") -> None:
        """``event``: the one that will say it has ended, still without a result."""
        try:
            self._save(Job(event, time.time(), brief, output=output))
        except Exception:  # noqa: BLE001
            log.exception("job file of %s can't be written", event.handle)

    def told(self, handle: str, text: str) -> None:
        """Something was added to the brief while it ran."""
        try:
            job = self._read(self._path(handle))
            if job is not None and job.brief is not None:
                job.added.append(text)
                self._save(job)
        except Exception:  # noqa: BLE001
            log.exception("job file of %s can't be written", handle)

    def over(self, handles: Iterable[str]) -> None:
        for handle in handles:
            try:
                self._path(handle).unlink(missing_ok=True)
            except OSError:
                log.exception("job file of %s can't be deleted", handle)

    def turn_failed(self, handles: Iterable[str]) -> bool:
        """A turn with the news of these failed. ``True``: it was one too many, and they are set aside:
        the files are kept, but she isn't told again by herself."""
        jobs = [job for h in handles if (job := self._read(self._path(h))) is not None]
        for job in jobs:
            job.failed += 1
            self._save(job)
        if not any(job.failed >= FAILURES for job in jobs):
            return False
        aside = self._folder / ASIDE
        aside.mkdir(mode=0o700, exist_ok=True)
        for job in jobs:
            for file in (self._path(job.event.handle), self._folder / f"{job.event.handle}.md"):
                if file.exists():
                    os.replace(file, aside / file.name)
                    os.utime(aside / file.name)         # its age counts from now
        return True

    def _read(self, path: pathlib.Path) -> Optional[Job]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            return Job(event=job_from_json(doc.pop("job")), **doc)
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001
            log.exception("job file %s can't be read; left where it is", path.name)
            return None

    def left(self) -> list[Job]:
        """At startup: the jobs that were running when the last daemon ended."""
        for old, keep in [*((f, _KEEP_BRIEFS_S) for f in self._folder.glob("*.md")),
                          *((f, KEEP_ASIDE_S) for f in (self._folder / ASIDE).glob("*.*"))]:
            try:
                if time.time() - old.stat().st_mtime > keep:
                    old.unlink()
            except OSError:
                pass
        jobs = [job for path in sorted(self._folder.glob("*.json")) if (job := self._read(path)) is not None]
        return sorted(jobs, key=lambda j: j.began)

    def news(self, jobs: list[Job], progress: dict[str, str]) -> list[BackgroundTaskCompleteEvent]:
        """What she is told of them. ``progress``: what each said last, by handle."""
        groups: dict[str, list[Job]] = {}
        for job in jobs:
            whose = {k: v for k, v in job_to_json(job.event).items() if k not in _OF_ONE_JOB}
            groups.setdefault(json.dumps(whose, sort_keys=True, default=str), []).append(job)
        return [
            dataclasses.replace(
                group[0].event, kind=CUT_OFF, is_error=True, item_slug=None, stage=None, started_at="",
                handle=", ".join(j.event.handle for j in group),
                # A private one keeps its neutral name: other code knows it by that.
                description=group[0].event.description if len(group) == 1 or group[0].brief is None else "jobs cut off by a restart",
                result_text=self._text(group, progress),
            )
            for group in groups.values()
        ]

    def _text(self, jobs: list[Job], progress: dict[str, str]) -> str:
        lines = []
        for job in jobs:
            e = job.event
            what = "command" if e.kind == "command" else "worker"
            line = f"- `{e.handle}`, {what}, begun {time.strftime('%H:%M', time.localtime(job.began))}: "
            if job.brief is None:
                lines.append(line + "begun in a private conversation, so nothing more is written down.")
                continue
            brief = self._folder / f"{e.handle}.md"
            try:
                _write(brief, "\n\n".join([f"# {e.description}", job.brief,
                                           *(f"## Added later ({n})\n\n{text}" for n, text in enumerate(job.added, 1))]) + "\n")
                where = f" All of it{f', with {len(job.added)} later addition(s)' if job.added else ''}: {brief}"
            except OSError:
                log.exception("brief of %s can't be written", e.handle)
                where = ""
            start = " ".join(job.brief.split())
            line += f"{e.description}\n  Its brief: \"{start[:300]}{'…' if len(start) > 300 else ''}\"{where}"
            if said := progress.get(e.handle):
                line += f"\n  The last it said: \"{said}\""
            if job.output:
                line += f"\n  Its output until then: {job.output}"
            lines.append(line)
        return "\n".join(lines)


#: The fields of an event that differ from job to job, and don't say whom it is for.
_OF_ONE_JOB = {"handle", "description", "result_text", "is_error", "item_slug", "stage", "started_at", "kind"}


def _write(path: pathlib.Path, text: str) -> None:
    """All of it or nothing, for nobody else to read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        f.write(text)
    os.replace(tmp, path)


def again(daemon: Any, event: Any, why: Optional[str] = None) -> None:
    """The turn with the news broke off: once more later, but not for ever. ``why``: it failed
    (:mod:`core.turn_failure`). While the model can't be reached at all, that says nothing about the news.
    (If the daemon ends meanwhile, the next one finds the files.)"""
    if why is not None and why not in OUTAGES:
        try:
            handles = event.handle.split(", ")
            if daemon._open_jobs.turn_failed(handles):
                daemon.events.emit("background_jobs_set_aside", handles=handles, reason=why)
                return
        except OSError:
            log.exception("the news of cut-off jobs can't be set aside")
    asyncio.get_running_loop().call_later(AGAIN_S, daemon._queue.put_nowait, event)


def prompt(event: Any) -> str:
    one = "," not in event.handle
    return (
        f"[A restart of your daemon cut off {'a background job' if one else 'background jobs'} of yours, begun for "
        f"{event.principal_name}. {'It' if one else 'They'} did NOT finish, there is no result, and nothing has been "
        f"started again.]\n{event.result_text}\n\n"
        "Take up again what still matters: a new worker, told to read the old brief and to go on from what is left (its "
        "working copy, its branch, its last commits) instead of starting over. Look first whether something was done "
        f"already. If {event.principal_name} is waiting for one of them and it will take noticeably longer, say so with "
        "send_message(recipient='self'); else nobody needs to hear of it."
    )
