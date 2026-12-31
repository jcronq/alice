"""Signal is one way to reach her, not a condition for starting.

A number that was filled in but never linked, or a signal-cli that doesn't answer, used to end the
whole start after a minute, again and again: no chat, no app, an unhealthy container. Now she goes on
without it, and tries again in the background. A file beside the logs says so; the app shows it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from ..internal.surfaces import SPEAKING_LIVENESS_PATH, _touch_liveness

log = logging.getLogger(__name__)

NOTE_FILE = "signal-not-connected"
NOT_LINKED, NO_ANSWER = "not-linked", "no-answer"
WAIT_S = 60.0           # a linked number: signal-cli may still be starting
RETRY_S = 15.0


def never_linked(account: str, api: str, data: Optional[pathlib.Path] = None) -> bool:
    """signal-cli runs here and has no such account. False if that can't be told."""
    if urlsplit(api).hostname not in ("localhost", "127.0.0.1", "::1"):
        return False
    data = data or pathlib.Path.home() / ".local/share/signal-cli/data"
    try:
        if (data / account).exists():               # as older versions kept it
            return False
        accounts = json.loads((data / "accounts.json").read_text(encoding="utf-8"))["accounts"]
        return all(a.get("number") != account for a in accounts)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


class SignalLink:
    def __init__(self, client: Any, *, account: str, api: str, state_dir: pathlib.Path,
                 alive: pathlib.Path = SPEAKING_LIVENESS_PATH, data: Optional[pathlib.Path] = None) -> None:
        self._client, self._account, self._api, self._alive, self._data = client, account, api, alive, data
        self._note = state_dir / NOTE_FILE
        self._task: Optional[asyncio.Task[None]] = None

    async def _answers(self, seconds: float) -> bool:
        """Within ``seconds``? She counts as alive meanwhile."""
        asking = asyncio.ensure_future(self._client.wait_ready(seconds))
        try:
            while not asking.done():
                _touch_liveness(self._alive)
                await asyncio.wait({asking}, timeout=5)
            asking.result()
            return True
        except Exception as exc:  # noqa: BLE001 — whatever it is, it is only Signal
            log.debug("signal-cli: %s", exc)
            return False
        finally:
            asking.cancel()

    def _say(self, why: Optional[str]) -> None:
        try:
            if why is None:
                self._note.unlink(missing_ok=True)
            else:
                self._note.write_text(why + "\n", encoding="utf-8")
        except OSError as exc:
            log.warning("couldn't write %s: %s", self._note, exc)

    def _why(self) -> str:
        return NOT_LINKED if never_linked(self._account, self._api, self._data) else NO_ANSWER

    async def first_try(self) -> Optional[str]:
        """None if Signal is there, else why not."""
        why = self._why()
        if await self._answers(1.0 if why == NOT_LINKED else WAIT_S):
            self._say(None)
            return None
        if why == NOT_LINKED:
            log.warning("SIGNAL_ACCOUNT is set, but the number was never linked: going on without Signal "
                        "(docs/QUICKSTART.md, \"Add Signal\"). Looking again every %d s", RETRY_S)
        else:
            log.warning("signal-cli at %s doesn't answer: going on without Signal. Trying again every %d s", self._api, RETRY_S)
        self._say(why)
        return why

    def keep_trying(self, connected: Callable[[], Awaitable[None]]) -> None:
        """In the background, until it is there; then ``connected`` once."""
        self._task = asyncio.create_task(self._keep_trying(connected), name="signal-link")

    async def _keep_trying(self, connected: Callable[[], Awaitable[None]]) -> None:
        while True:
            await asyncio.sleep(RETRY_S)
            if await self._answers(1.0):
                break
            self._say(self._why())
        self._say(None)
        log.info("Signal is connected now")
        try:
            await connected()
        except Exception:  # noqa: BLE001
            log.exception("after connecting Signal")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})


__all__ = ["NOTE_FILE", "NOT_LINKED", "NO_ANSWER", "SignalLink", "never_linked"]
