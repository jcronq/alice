"""Does Signal work, from end to end? What the daemon knows of it, for the app.

On 31 December 2026 signal-cli ran, messages came in, and for forty minutes not one was answered: the model's
safety filter stopped every turn. A check of signal-cli would have been green all the time. So there are three
parts, each with the last time it worked:

* **receiving**: signal-cli answers, the number is linked, its line to Signal's servers is up, and our reader of
  its log runs and isn't behind.
* **sending**: the last message that went out, and what went wrong since. Nothing is ever sent to find out.
* **answering**: turns that somebody's message on Signal began, and how they ended.

The daemon writes what it saw into one small file beside its logs, at every change and every ``BEAT_S``. What that
means, and in which words, is up to the console (``apps/alice-console/backend/signal_health.py``), which also sees
when nobody writes any more. In the file are times, counts and fixed words: no text, no name, no number.

After the second failed answer in a row the owner is told in the app's chat, which also reaches his devices, once
until it works again, and then once more.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import functools
import json
import logging
import os
import pathlib
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Iterable, Optional

from core import turn_failure

log = logging.getLogger(__name__)

FILE_NAME = "signal-health.json"
VERSION = 1
BEAT_S = 30.0
#: So many failed answers in a row, and the owner hears of it.
TELL_AFTER = 2

# signal-cli's own lines in its log. It doubles its delay while it can't get through, and doesn't say when it can.
_DROPPED = re.compile(r"Connection closed unexpectedly, reconnecting in (\d+) ms")
_REFUSED = re.compile(r"is not registered|AuthorizationFailed", re.I)
#: The sixth try in a row or later. Single drops are everyday life.
_LONG_DELAY_MS = 3200
_CONNECT_S = 90.0

RATE, CAPTCHA, IDENTITY, NOT_ON_SIGNAL, ACCOUNT, NO_LINE, OTHER = (
    "rate", "captcha", "identity", "not_on_signal", "account", "no_line", "other",
)
_SENDING = (
    (CAPTCHA, r"captcha|proof.?required|challenge"),
    (RATE, r"rate.?limit|too many requests|\b413\b|\b429\b"),
    (IDENTITY, r"untrusted|identity.?failure|safety number"),
    (ACCOUNT, r"authorization|user .{0,40}is not registered"),
    (NOT_ON_SIGNAL, r"unregistered"),
    (NO_LINE, r"network|timeout|connect|closed|unreachable|\b50\d\b"),
)


def why_not_sent(error: Any) -> str:
    """One word for an error of signal-cli. Its text may hold a number, so it goes no further."""
    text = f"{type(error).__name__} {error}" if isinstance(error, BaseException) else str(error)
    return next((kind for kind, pattern in _SENDING if re.search(pattern, text, re.I)), OTHER)


def problem_in(answer: Any) -> Optional[str]:
    """What signal-cli's answer to a ``send`` says went wrong; ``""``: it went out; ``None``: that can't be told."""
    if not isinstance(answer, dict):
        return None
    if answer.get("error"):
        return why_not_sent(json.dumps(answer["error"], default=str))
    result = answer.get("result")
    if not isinstance(result, dict):
        return None
    each = [str(r.get("type")) for r in result.get("results") or () if isinstance(r, dict) and r.get("type")]
    if each and "SUCCESS" not in each:
        return why_not_sent(each[0])
    return "" if each or result.get("timestamp") else None


def _never_raises(method: Callable[..., None]) -> Callable[..., None]:
    """A book about the work must never stand in its way."""
    @functools.wraps(method)
    def quietly(*args: Any, **kw: Any) -> None:
        try:
            method(*args, **kw)
        except Exception as exc:  # noqa: BLE001
            log.warning("signal health: %s: %s", method.__name__, type(exc).__name__)
    return quietly


class SignalHealth:
    def __init__(
        self,
        path: pathlib.Path,
        *,
        enabled: bool = True,
        receives: bool = True,
        account: str = "",
        ask: Optional[Callable[[], Awaitable[Any]]] = None,
        linked: Callable[[], bool] = lambda: True,
        held: Callable[[], int] = lambda: 0,
        quiet: Callable[[], bool] = lambda: False,
        aside: Iterable[pathlib.Path] = (),
        tell: Callable[[str], None] = lambda _text: None,
        emit: Callable[..., None] = lambda *_a, **_kw: None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path, self._account, self._now = pathlib.Path(path), account, now
        self._ask, self._linked, self._held, self._quiet = ask, linked, held, quiet
        self._aside, self._tell, self._emit = tuple(aside), tell, emit
        self._task: Optional[asyncio.Task[None]] = None
        self._dropped: Optional[tuple[float, float]] = None      # when, and how long until the next try
        old = self._read()

        def kept(part: str, new: dict[str, Any]) -> dict[str, Any]:
            before = old.get(part)
            return {k: before.get(k, v) for k, v in new.items()} if isinstance(before, dict) else new

        self.doc: dict[str, Any] = {
            "version": VERSION, "enabled": enabled, "receives": receives, "phase": "running", "started_at": now(),
            "receiving": {
                **kept("receiving", {"last_message_at": None, "last_good_at": None}),
                "linked": True, "refused": False, "unreachable_since": None, "line_down_since": None,
                "reader_at": None, "behind_since": None,
            },
            # What a restart finds here is still true after it.
            "sending": {**kept("sending", {"last_good_at": None, "failures": 0, "since": None, "why": None}), "held": 0, "quiet": False},
            "answering": kept("answering", {"last_good_at": None, "failures": 0, "since": None, "why": None, "told": False}),
            "aside": {"count": 0, "last_at": None},
        }

    # -- the file ----------------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) and doc.get("version") == VERSION else {}

    @_never_raises
    def save(self) -> None:
        self.doc["updated_at"] = self._now()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f".{self._path.name}.tmp")
        tmp.write_text(json.dumps(self.doc), encoding="utf-8")
        os.replace(tmp, self._path)

    # -- receiving -----------------------------------------------------------------

    def reader(self, at: int, size: int) -> None:
        """Our reader of signal-cli's log looked: it is at byte ``at`` of ``size``. Five times a second."""
        now, r = self._now(), self.doc["receiving"]
        r["reader_at"] = now
        r["behind_since"] = None if at >= size else r["behind_since"] or now

    @_never_raises
    def line(self, line: str) -> None:
        """A line of that log. Those in JSON came from Signal's servers; of the others only two kinds matter."""
        if not line:
            return
        r = self.doc["receiving"]
        if line.startswith("{"):
            self._dropped, r["line_down_since"], r["refused"] = None, None, False
        elif m := _DROPPED.search(line):
            now, delay = self._now(), int(m[1])
            self._dropped = (now, delay / 1000)
            if delay >= _LONG_DELAY_MS:
                r["line_down_since"] = r["line_down_since"] or now
        elif self._account and self._account in line and _REFUSED.search(line):
            r["refused"] = True

    @_never_raises
    def message(self, timestamp_ms: Any = None) -> None:
        """Somebody's message came in. After a restart it may be an older one."""
        now = self._now()
        at = timestamp_ms / 1000 if isinstance(timestamp_ms, (int, float)) and timestamp_ms > 0 else now
        r = self.doc["receiving"]
        r["last_message_at"] = max(r["last_message_at"] or 0, min(at, now))

    # -- sending ---------------------------------------------------------------------

    @_never_raises
    def sent(self, problem: Optional[str]) -> None:
        """One message to somebody: ``""`` went out, else one of the words above."""
        s = self.doc["sending"]
        if problem is None:
            return
        if problem == "":
            s.update(last_good_at=self._now(), failures=0, since=None, why=None)
            self.doc["receiving"]["refused"] = False
        else:
            s.update(failures=s["failures"] + 1, since=s["since"] or self._now(), why=problem)
        self.save()

    @property
    def unsent(self) -> int:
        """Messages in a row that didn't go out."""
        return int(self.doc["sending"]["failures"])

    # -- answering --------------------------------------------------------------------

    @_never_raises
    def answered(self) -> None:
        """A message on Signal had its turn, which ended as it should, with an answer or on purpose without."""
        a = self.doc["answering"]
        told, since = a["told"], a["since"]
        a.update(last_good_at=self._now(), failures=0, since=None, why=None, told=False)
        self.save()
        if told:
            self._emit("signal_answers_again", since=since)
            self._tell("I can answer on Signal again. What you wrote while I couldn't may need to be sent once more.")

    @_never_raises
    def not_answered(self, reason: str) -> None:
        a = self.doc["answering"]
        a.update(failures=a["failures"] + 1, since=a["since"] or self._now(), why=reason)
        tell = a["failures"] >= TELL_AFTER and not a["told"]
        a["told"] = a["told"] or tell
        self.save()                 # first: whatever happens to the notice, it goes out once
        if tell:
            self._emit("signal_answers_stopped", reason=reason, failures=a["failures"])
            self._tell(
                f"Messages on Signal arrive, but my last {a['failures']} answers there didn't come about: "
                f"{turn_failure.words(reason)}. I'll say here when it works again. "
                "More about it: your initial, top right, then Services."
            )

    # -- all the time ------------------------------------------------------------------

    def _look(self, reachable: Optional[bool]) -> None:
        now, r = self._now(), self.doc["receiving"]
        if reachable is not None:
            r["unreachable_since"] = None if reachable else r["unreachable_since"] or now
        r["linked"] = bool(self._linked())
        if self._dropped is not None and now - self._dropped[0] > self._dropped[1] + _CONNECT_S:
            self._dropped = r["line_down_since"] = None          # no further try: that one got through
        reads = now - (r["reader_at"] or 0) < 2 * BEAT_S
        if reachable and reads and r["linked"] and not (r["refused"] or r["line_down_since"] or r["behind_since"]):
            r["last_good_at"] = now
        self.doc["sending"].update(held=self._held(), quiet=self._quiet())
        times = [f.stat().st_mtime for folder in self._aside for f in folder.glob("*.json")]
        self.doc["aside"] = {"count": len(times), "last_at": max(times, default=None)}

    async def look(self) -> None:
        reachable: Optional[bool] = None
        if self._ask is not None:
            try:
                await self._ask()
                reachable = True
            except Exception:  # noqa: BLE001 — whatever it is, it doesn't answer
                reachable = False
        try:
            self._look(reachable)
        except Exception as exc:  # noqa: BLE001
            log.warning("signal health: %s", type(exc).__name__)
        self.save()

    async def _beat(self) -> None:
        while True:
            await self.look()
            await asyncio.sleep(BEAT_S)

    def start(self) -> None:
        if not self.doc["enabled"]:
            self.save()
        elif self._task is None:
            self._task = asyncio.create_task(self._beat(), name="signal-health")

    @_never_raises
    def restarting(self) -> None:
        self.doc["phase"] = "restarting"
        self.save()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})
        if self.doc["enabled"]:
            self.restarting()


def in_chat(chat_dir: Optional[pathlib.Path], text: str) -> None:
    """A line of hers in the owner's chat, without a turn. The console sends it on to his devices."""
    if chat_dir is None:
        return
    row = {
        "id": uuid.uuid4().hex, "from": "alice", "text": text, "kind": "status",
        "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with contextlib.suppress(OSError), (pathlib.Path(chat_dir) / ".chat.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


__all__ = ["FILE_NAME", "SignalHealth", "in_chat", "problem_in", "why_not_sent"]
