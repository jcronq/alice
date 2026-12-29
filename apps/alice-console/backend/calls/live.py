"""The same stream of words for the browser's conversation mode.

On the phone the words of an answer become sound here (:mod:`.answer`). The
browser does that itself: it gets them as a draft of her message on its live
stream, as from every backend that streams, and speaks it as it grows.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable


class Draft:
    def __init__(self, row_id: str, publish: Callable[[dict[str, Any]], None]) -> None:
        self.id, self._publish = row_id, publish
        self.text = ""
        self._from = 0                 # where the message being written begins
        self.result: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.noted = asyncio.Event()

    async def feed(self, text: str) -> None:
        if not self.result.done():
            self.text += text
            if not self.text.strip(" .…\n\t"):      # she may be staying silent
                return
            self._publish({"type": "chat.draft", "turn_id": self.id, "reply_index": 0, "text": self.text})

    async def pause(self) -> None:
        if self.text and not self.text[-1].isspace():
            self.text += " "

    async def message(self) -> None:
        await self.pause()
        self._from = len(self.text)

    async def again(self) -> None:
        self.text = self.text[:self._from]

    async def close(self) -> None:
        self.settle("said")

    def cut(self, heard: str) -> None:
        """He has said more. What he heard stays in the chat."""
        if not self.result.done():
            self.settle("cut", heard)
            if not heard:
                self._publish({"type": "chat.draft_cancel", "turn_id": self.id, "reply_index": 0})

    def settle(self, why: str, heard: str = "") -> None:
        if not self.result.done():
            self.result.set_result({"why": why, "heard": heard})
