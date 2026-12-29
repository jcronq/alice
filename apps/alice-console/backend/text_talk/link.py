"""The line to Alice's daemon for one conversation: JSON lines both ways on ``talk.sock``.

The daemon may restart in the middle. Then it is called again every second, says hello
again, and whatever she wasn't done with is told once more (:meth:`.talk.Talk.linked`).
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alice-console.text")

AGAIN_S = 1.0
HELLO_S = 5.0
LINE = 1 << 23               # all she wasn't done with is in one


class Link:
    def __init__(self, path: Path, hello: Callable[[], dict[str, Any]], linked: Callable[[dict[str, Any]], None],
                 heard: Callable[[dict[str, Any]], None], lost: Callable[[], None]) -> None:
        self._path, self._hello = path, hello
        self._linked, self._heard, self._lost = linked, heard, lost
        self._w: asyncio.StreamWriter | None = None
        self.first: asyncio.Future[str] = asyncio.get_running_loop().create_future()      # "": it is up; else why not
        self.refused = False

    @property
    def up(self) -> bool:
        return self._w is not None

    def send(self, **msg: Any) -> bool:
        if self._w is None:
            return False
        try:
            self._w.write(json.dumps(msg).encode() + b"\n")
            return True
        except (OSError, RuntimeError):
            return False

    async def run(self) -> None:
        """Until cancelled, or until she says that it isn't allowed."""
        while not self.refused:
            w = None
            try:
                r, w = await asyncio.open_unix_connection(str(self._path), limit=LINE)
                w.write(json.dumps({"op": "open", **self._hello()}).encode() + b"\n")
                got = json.loads(await asyncio.wait_for(r.readline(), HELLO_S))
                if got.get("ok") is not True:
                    self.refused = True
                    self._decide("not_allowed")
                    break
                self._w = w
                self._linked(got)
                self._decide("")
                while line := await r.readline():
                    self._heard(json.loads(line))
            except (OSError, ValueError, AttributeError, asyncio.TimeoutError) as e:
                if self._w is not None:
                    log.info("text: the line to her daemon broke (%s)", type(e).__name__)
            finally:
                if w is not None:
                    w.close()
                if self._w is not None:
                    self._w = None
                    self._lost()
            await asyncio.sleep(AGAIN_S)

    def _decide(self, why: str) -> None:
        if not self.first.done():
            self.first.set_result(why)
