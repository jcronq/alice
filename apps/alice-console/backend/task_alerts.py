"""One notification for every new task: what waits for a person, told to that person's devices.

The tasks are the ones the Tasks view shows (the status site's snapshot, see nav.py): review pages, asks
and waiting-on-you tasks. Who is told what, and when, is decided here and nowhere else; the devices only show it:

* **Web Push** (push.py): sent from here to every browser and home-screen app that has notifications on.
* **The iPhone app** (jcronq/alice-ios): by Apple's push (apns.py), once the owner's key is there. The console on the
  same phone's home screen is then not told of tasks as well, unless Apple doesn't take it for five minutes. When something
  is opened or settled, a push without a sound sets the number and lets the app take the notification away.
* **The same app without the key**: asks ``GET /api/tasks/alerts`` whenever iOS lets it run, and raises notifications of its own.
  ``show`` is false for what the phone is told by one of the two ways above: the app then only tidies up.

Rules. A task is told once. An update tells again only when he has seen the page and there is something new on
it (``news``, counted by ``status_site.review_items.save``). A notification is due a minute after the task appeared
(``SETTLE_S``): Alice often writes in the chat about the page she has just made, and where that message, with the page as
its target, has reached a device, that was the notification. Between 23:00 and 8:00 in the house it waits for the
morning, unless the item is urgent. A task that is gone (answered, done, closed) or opened leaves the answer, and the
devices take its notification away. A locked screen shows the title and a fixed line.

Memory: ``task-alerts.json`` next to the auth file, ``{user: {task id: record}}``. What waits when a person is met for the
first time is known and not told.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException

from . import apns, nav, push

log = logging.getLogger("alice-console.task-alerts")

HOME = ZoneInfo("America/New_York")      # the machine's own clock may run on UTC
QUIET_FROM, QUIET_TO = 23, 8
POLL_S = 20.0
SETTLE_S = 60.0
TRY_S = 3600.0           # a push service that doesn't answer is asked again for this long
APP_FIRST_S = 300.0      # so long the app has it to itself, before the console on the home screen does it
GONE_KEEP_S = 3600.0     # a task that is missing for less was only away for a moment
TITLE_CHARS = 90
YES = "yes-"              # + the request's id: something that needs his yes (approvals.py), in a book of its own
DOES = {"review": "Have a look and answer.", "ask": "Alice needs an answer from you.", "task": "Something for you to do."}


#: The iPhone app knows these: Approve and Decline on the notification, or only Decline because he has to look first.
CATEGORY = {True: "ALICE_YES", False: "ALICE_LOOK"}


@dataclass(frozen=True)
class Task:
    id: str              # review-<slug>, ask-<id>, task-<n>
    title: str
    path: str            # the console's page of it
    news: int = 1
    urgent: bool = False
    says: str = ""       # instead of the fixed line
    ask: dict[str, Any] | None = None      # what an answer on the notification itself needs: digest, buttons

    @property
    def body(self) -> str:
        return self.says or DOES[self.id.split("-", 1)[0]]


def tasks_of(snap: dict, person: str, primary: bool) -> list[Task] | None:
    """What waits for this person alone. The owner's list also has what is for somebody else in the house
    (``for``); that is not his to be told. None: the snapshot doesn't say."""
    todo = (snap.get("sections") or {}).get("your_todo") or {}
    if not isinstance(todo.get("your_todo_cards"), list) or not isinstance(todo.get("reviews"), list):
        return None

    def title(raw: Any) -> str:
        return push.preview({"text": raw}, TITLE_CHARS) if str(raw or "").strip() else "Something for you"

    out = []
    for r in todo["reviews"] if primary else []:
        if isinstance(r, dict) and nav.SLUG_RE.match(str(r.get("slug") or "")):
            out.append(Task(f"review-{r['slug']}", title(r.get("title")), f"/review/{r['slug']}", int(r.get("news") or 1), r.get("urgent") is True))
    for c in todo["your_todo_cards"]:
        if not isinstance(c, dict) or not nav._actionable(c):
            continue
        whose = str(c.get("for") or "").strip().lower()
        if whose == person or (primary and not whose):
            tid = f"ask-{c['id']}" if c["kind"] == "ask" else str(c["id"])
            out.append(Task(tid, title(c.get("title")), f"/review/{tid}"))
    return out


def due_at(at: float, urgent: bool) -> float:
    """``at``, or the end of the quiet hours it falls into."""
    t = datetime.fromtimestamp(at, HOME)
    if urgent or QUIET_TO <= t.hour < QUIET_FROM:
        return at
    morning = t.replace(hour=QUIET_TO, minute=0, second=0, microsecond=0, fold=0)
    return (morning if t.hour < QUIET_TO else morning + timedelta(days=1)).timestamp()


def _is_phone(sub: dict[str, Any]) -> bool:
    return "iPhone" in str(sub.get("label") or "")


def _since(sub: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(sub.get("created"))).timestamp()
    except ValueError:
        return 0.0


class Alerts:
    """A record: ``title, body, path, news``; ``due`` (0: known from the start, never told); ``seen``: he has opened it;
    ``done``: devices that need nothing more; ``phone``: his iPhone was told by push; ``app``: by the app's; ``tried``: first attempt;
    ``gone``: missing since then."""

    def __init__(self, notifier: push.Notifier, apps: apns.Apns, path: Callable[[], Path], clock: Callable[[], float] = time.time) -> None:
        self.notifier, self.apps, self._path, self.clock = notifier, apps, path, clock
        self._read: tuple[Path, dict[str, dict[str, dict]]] | None = None
        self._one = asyncio.Lock()

    # ─── memory ───

    def _all(self) -> dict[str, dict[str, dict]]:
        p = self._path()
        if self._read is None or self._read[0] != p:
            try:
                doc = json.loads(p.read_text())
            except FileNotFoundError:
                doc = {}
            except ValueError:
                log.warning("task alerts: unreadable %s, starting empty", p)
                doc = {}
            self._read = (p, doc)
        return self._read[1]

    def _save(self) -> None:
        push._write_private_json(self._path(), self._all())

    # ─── what there is ───

    def update(self, user: str, tasks: list[Task], *, book: str = "", settle: float = SETTLE_S) -> None:
        """``book``: a part of what waits that is looked at by itself (:data:`YES`). Nothing in it is ever known from the start."""
        now, everybody = self.clock(), self._all()
        user = book + user
        first = not book and user not in everybody
        mine = everybody.setdefault(user, {})
        before = json.dumps(mine, sort_keys=True)
        for t in tasks:
            r = mine.get(t.id)
            due = due_at(now + settle, t.urgent)
            shown = {"title": t.title, "body": t.body, "path": t.path, **({"ask": t.ask} if t.ask else {})}
            if r is None:
                mine[t.id] = {**shown, "news": t.news, "since": now, "due": 0 if first else due, "seen": first, "done": []}
                continue
            again = t.news > r["news"] and (r["seen"] or "gone" in r)
            r.pop("gone", None)
            r.update(shown, news=max(t.news, r["news"]))
            if again:
                r.update(since=now, due=due, seen=False, done=[])
                [r.pop(k, None) for k in ("phone", "app", "tried")]
            elif t.urgent and r["due"] > due:     # it was waiting for the morning
                r["due"] = due
        there = {t.id for t in tasks}
        for tid in [k for k in mine if k not in there]:
            if now - mine[tid].setdefault("gone", now) > GONE_KEEP_S:
                del mine[tid]
        if first or json.dumps(mine, sort_keys=True) != before:
            self._save()

    def seen(self, user: str, tid: str, news: int) -> None:
        """He has it open, with this much on it."""
        r = self._all().get((YES if tid.startswith(YES) else "") + user, {}).get(tid)
        if r and not r["seen"] and news >= r["news"]:
            r.update(seen=True, news=news)
            self._save()

    # ─── telling ───

    def _open(self, user: str) -> dict[str, dict]:
        everybody = self._all()
        return {k: r for book in (user, YES + user) for k, r in everybody.get(book, {}).items() if "gone" not in r}

    def reached(self, user: str, tid: str) -> bool:
        """A phone of his has it, or he has opened it."""
        r = self._open(user).get(tid) or {}
        return bool(r.get("seen") or r.get("app") or r.get("phone") or r.get("hand"))

    async def send(self, user: str) -> None:
        async with self._one:       # two loops tell (approvals.py has its own), and nobody hears a thing twice
            await self._send(user)

    async def _send(self, user: str) -> None:
        now, subs = self.clock(), self.notifier.store.for_user(user)
        for tid, r in self._open(user).items():
            if r["seen"] or r["due"] > now or now - r.get("tried", now) > TRY_S:
                continue

            def by_chat(sub: dict, r: dict = r) -> bool:
                return self.notifier.told.get((sub["endpoint"], r["path"]), 0.0) >= r["since"] - SETTLE_S

            for dev in self.apps.of(user):
                if dev["id"] in r["done"] or r.get("phone") or _since(dev) > r["due"] or any(by_chat(s) for s in subs if _is_phone(s)):
                    continue
                r.setdefault("tried", now)
                ask = r.get("ask")
                if await self.apps.send(dev, {"aps": {"alert": {"title": r["title"], "body": r["body"]}, "sound": "default", "badge": len(self._open(user)),
                                                      **({"category": CATEGORY[bool(ask["buttons"])]} if ask else {})},
                                              "id": tid, "path": r["path"], **({"digest": ask["digest"]} if ask else {})}, collapse=push.TASK_TAG + tid):
                    r["done"].append(dev["id"])
                    r["app"] = True
                self._save()
            waits = any(_since(d) <= r["due"] for d in self.apps.of(user)) and now - r.get("tried", now) < APP_FIRST_S
            for sub in subs:
                if sub["id"] in r["done"] or _since(sub) > r["due"]:
                    continue
                told = by_chat(sub)
                if not told and _is_phone(sub) and (r.get("app") or waits):
                    continue
                if not told:
                    r.setdefault("tried", now)
                    status = await self.notifier.deliver(sub, {
                        "title": r["title"], "body": r["body"], "tag": push.TASK_TAG + tid, "msg_id": "",
                        "url": r["path"], "badge": len(self._open(user)), **({"digest": r["ask"]["digest"]} if r.get("ask") else {})})
                    told = status is not None and 200 <= status < 300
                if told:
                    r["done"].append(sub["id"])
                    if _is_phone(sub):
                        r["phone"] = True
                    elif any(x in str(sub.get("label") or "") for x in ("Android", "iPad")):
                        r["hand"] = True
                self._save()
        await self._tidy(user)

    async def _tidy(self, user: str) -> None:
        """Something the app showed is opened or settled, or its number is too high: a push without words or sound."""
        mine = self._open(user)
        for dev in self.apps.of(user):
            shows = {"badge": len(mine), "ids": sorted(k for k, r in mine.items() if not r["seen"] and dev["id"] in r["done"])}
            before = dev.get("shows") or shows
            if before["badge"] > shows["badge"] or set(before["ids"]) - set(shows["ids"]):
                await self.apps.send(dev, {"aps": {"badge": shows["badge"], "content-available": 1}}, collapse="alice-tidy", urgent=False)
            self.apps.remember(dev["id"], shows)

    def view(self, user: str) -> dict[str, Any]:
        """For the devices. ``at``: not before then (epoch seconds), and with ``id`` the name of this one notification."""
        now, mine = self.clock(), self._open(user)
        phones = [s for s in self.notifier.store.for_user(user) if _is_phone(s)] + self.apps.of(user)

        def show(r: dict) -> bool:
            given_up = now - r.get("tried", now) > TRY_S
            return not (r.get("phone") or r.get("app")) and (given_up or not any(_since(s) <= r["due"] for s in phones))

        return {"known": user in self._all() or YES + user in self._all(), "badge": len(mine), "alerts": [
            {"id": k, "title": r["title"], "body": r["body"], "path": r["path"], "at": r["due"], "show": show(r), **({"digest": r["ask"]["digest"], "buttons": r["ask"]["buttons"]} if r.get("ask") else {})}
            for k, r in mine.items() if not r["seen"]]}


async def watch_loop(alerts: Alerts, snapshot: Callable[[], Awaitable[dict]], people: Callable[[], dict[str, tuple[str, bool]]],
                     interval: float = POLL_S) -> None:
    """``people()``: ``{user name: (id in the house, primary)}`` of those who have a console of their own."""
    while True:
        await asyncio.sleep(interval)      # first of all: a console that a test starts for a moment asks no live status site
        try:
            snap = await snapshot()
            for user, (person, primary) in people().items():
                tasks = tasks_of(snap, person, primary)
                if tasks is not None:
                    alerts.update(user, tasks)
                    await alerts.send(user)
        except nav.SnapshotUnavailable as e:
            log.debug("task alerts: %s", e)       # not known just now: nothing is new and nothing is gone
        except Exception:  # noqa: BLE001 — one bad round must not end the next ones
            log.warning("task alerts: a round failed", exc_info=True)


def build_router(require_session: Callable, alerts: Alerts) -> APIRouter:
    """Owners only: household accounts are refused by ``principals.HOUSEHOLD_ROUTES``."""
    r = APIRouter(prefix="/api/tasks/alerts")

    @r.get("")
    async def view(s: dict = Depends(require_session)) -> dict:
        return alerts.view(str(s.get("u") or ""))

    @r.post("/device")
    async def device(body: dict = Body(...), s: dict = Depends(require_session)) -> dict:
        """The iPhone app says where Apple reaches it. ``push``: whether that is used."""
        user = str(s.get("u") or "")
        try:
            alerts.apps.register(user, body)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"push": bool(alerts.apps.of(user))}

    @r.post("/seen")
    async def seen(body: dict = Body(...), s: dict = Depends(require_session)) -> dict:
        tid, news = body.get("id"), body.get("news", 1)
        if not isinstance(tid, str) or not isinstance(news, int):
            raise HTTPException(400, "bad id or news")
        alerts.seen(str(s.get("u") or ""), tid, news)
        return {"ok": True}

    return r
