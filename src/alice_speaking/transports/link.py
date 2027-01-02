"""LinkTransport: messages from and to another household's Alice (:mod:`..links`).

Always built, and does nothing until the owner switches it on in the app. A partner is a person in the address book
while both owners have confirmed the connection, so ``send_message`` finds them by name. Their turns are held to talking
(:mod:`..links.rules`).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

from ..infra.a2a_content_filter import DEFAULT_SENSITIVITY, ContentClassifier, evaluate
from ..links.identity import CodeError
from ..links.lines import MAX_HOPS, MAX_TEXT, LinkError, Links
from ..links.store import Partner, Store
from .base import Capabilities, ChannelRef, DaemonContext, InboundMessage, OutboundMessage, Principal

log = logging.getLogger(__name__)

NAME = "link"
LINK_CAPS = Capabilities(
    markdown="full", code_blocks=True, images_outbound=False, files_outbound=False, max_message_bytes=MAX_TEXT,
    long_message_strategy="split", typing_indicator=False, reactions=False, interactive=False,
)
MUTE = ("Your Alice can't write to them yet: a small model reads each message first, whether it gives away anything private, and that needs "
        "a Claude account or a model of your own. How to set it: docs/user/another-alice.md.")
#: So many of their messages may wait for a turn.
WAITING = 8


@dataclass
class LinkEvent:
    message: InboundMessage


class LinkTransport:
    name = NAME
    caps = LINK_CAPS
    event_type = LinkEvent

    def __init__(self, *, path: Path, port: Optional[int], host: str = "0.0.0.0", book: Callable[[], Any] = lambda: None,
                 emit: Callable[..., None] = lambda event, **kw: None, own_name: Callable[[], str] = lambda: "",
                 classifier: Optional[ContentClassifier] = None, unfit: str = "", mute: Callable[[], bool] = lambda: False) -> None:
        self.folder = str(path.parent)
        self._inbox: asyncio.Queue[InboundMessage] = asyncio.Queue(maxsize=WAITING)
        self._book, self._own_name, self._classifier = book, own_name, classifier
        #: Would the privacy check hold back all she writes?
        self._mute = mute
        #: Whose message the running turn answers, and how many went before it.
        self._answers: Optional[tuple[str, int]] = None
        try:
            store = Store.load(path)
        except (OSError, ValueError) as exc:
            log.error("link: %s can't be read (%s); connections with other households stay off", path.name, type(exc).__name__)
            store, unfit = Store(path), unfit or "The file with the connections can't be read, so nothing is switched on."
        self.links = Links(store, port=port, host=host, take=self._take, changed=self._people, emit=emit, unfit=unfit)

    # -- lifecycle

    async def start(self) -> None:
        await self.links.start()

    async def stop(self) -> None:
        await self.links.stop()

    def _people(self) -> None:
        """Who is in the address book: those the owner has said yes to. Whether anything goes to them now, and why not,
        is for :meth:`Links.send`; she would otherwise say that she doesn't know them."""
        book = self._book()
        if book is not None:
            book.set_partners(NAME, [(p.id, p.name) for p in self.links.store.partners if p.mine])

    # -- in

    async def _take(self, partner: Partner, text: str, hop: int) -> str:
        if self._classifier is not None and (await evaluate(self._classifier, text, DEFAULT_SENSITIVITY)).blocked:
            return "refused"
        try:
            self._inbox.put_nowait(InboundMessage(
                principal=Principal(NAME, partner.id, partner.name), origin=ChannelRef(NAME, partner.id, durable=True),
                text=text, timestamp=time.time(), metadata={"hop": hop}))
        except asyncio.QueueFull:
            return "busy"
        return ""

    async def messages(self) -> AsyncIterator[InboundMessage]:
        while True:
            yield await self._inbox.get()

    def producer(self, ctx: DaemonContext) -> Optional[asyncio.Task]:
        async def pump() -> None:
            async for msg in self.messages():
                await ctx._queue.put(LinkEvent(msg))
        return asyncio.create_task(pump(), name="link-produce")

    async def handle(self, ctx: DaemonContext, event: LinkEvent) -> None:
        from .._dispatch import handle_link

        partner = self.links.store.get(event.message.principal.native_id)
        if not self.links.on or partner is None or not partner.confirmed or partner.paused:
            log.info("link: a waiting message from %s is dropped: cut off meanwhile", event.message.principal.native_id)
            return
        self._answers = (partner.id, int(event.message.metadata.get("hop") or 0))
        try:
            await handle_link(ctx, event)
        finally:
            self._answers = None

    def build_prompt(self, *, principal_name: str, stamp: str, text: str, metadata: Optional[dict] = None) -> str:
        from prompts import load as load_prompt

        return load_prompt("speaking.turn.link", principal_name=principal_name, stamp=stamp, text=text,
                           last=int((metadata or {}).get("hop") or 0) >= MAX_HOPS)

    # -- out

    async def send(self, out: OutboundMessage) -> int:
        pid = out.destination.address
        hop = self._answers[1] + 1 if self._answers is not None and self._answers[0] == pid else 0
        await self.links.send(pid, out.text, hop)
        return 1

    async def typing(self, channel: ChannelRef, on: bool) -> None:
        return

    async def push_lifecycle_event(self, channel: ChannelRef, event: dict) -> None:
        return

    async def signal_done(self, channel: ChannelRef) -> None:
        return

    async def signal_error(self, channel: ChannelRef, message: str) -> None:
        """They aren't told what went wrong in here, only that there will be no answer."""
        with contextlib.suppress(LinkError):
            await self.send(OutboundMessage(channel, "(Automatic: something went wrong here, there will be no answer to that message.)"))

    # -- the owner, from the app

    async def owner_asks(self, asked: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        links, do = self.links, asked.get("do")
        try:
            if do == "switch" and isinstance(asked.get("on"), bool):
                await links.switch(asked["on"])
            elif do == "invite":
                await links.invite(asked.get("name"), asked.get("address"))
            elif do == "withdraw":
                await links.withdraw()
            elif do == "join":
                await links.join(asked.get("name"), asked.get("code"))
            elif do == "confirm":
                await links.confirm(asked.get("id"))
            elif do == "pause" and isinstance(asked.get("on"), bool):
                await links.pause(asked.get("id"), asked["on"])
            elif do == "move":
                await links.move(asked.get("id"), asked.get("address"))
            elif do == "remove":
                await links.remove(asked.get("id"))
            elif do != "view":
                return 400, {"error": "unknown request"}
        except (LinkError, CodeError) as exc:
            return 409, {"error": str(exc)}
        except OSError as exc:
            log.exception("link: couldn't do what the app asked")
            return 500, {"error": f"That couldn't be saved ({type(exc).__name__})."}
        view = links.view()
        view["name"] = view["name"] or self._own_name()
        view["warning"] = MUTE if view["on"] and self._mute() else ""
        return 200, view


__all__ = ["LINK_CAPS", "LinkEvent", "LinkTransport"]
