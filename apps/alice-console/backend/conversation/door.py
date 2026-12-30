"""``WS /api/voice/conversation``: where a client's microphone and her voice meet.

The frames are described in docs/components/conversation.md. This only moves them; what
happens in a conversation is decided in :mod:`.talk` and, for calls as well, in :mod:`..calls`.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from .. import kept_audio, voice
from ..playing.library import TYPES
from ..playing.player import from_disk
from .talk import Conversation

log = logging.getLogger("alice-console.conversation")

HELLO_S = 10.0
LAST_S = 1.0                 # after "over": so long for what is still to be sent
MOST = 1 << 16               # bytes in one frame


def switched_on(person: str) -> bool:
    """Is it on for them? Not if anything is unclear."""
    try:
        want = json.loads(voice.SETTINGS_FILE.read_text())["conversation"]["for"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return bool(person) and isinstance(want, list) and person in want


def build_router(session: Callable[..., dict[str, Any]], thread_of: Callable[[dict[str, Any]], "str | None"],
                 bridge: Callable[[], Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/voice/conversation")
    async def available(who: dict[str, Any] = Depends(session)) -> dict[str, bool]:
        """Should a client use this, or its own way as before?"""
        b = bridge()
        return {"on": switched_on(str(who.get("p") or "")) and b is not None and b.person_of(thread_of(who)) is not None}

    @router.get("/api/voice/conversation/audio/{tape}")
    async def audio(tape: str, who: dict[str, Any] = Depends(session)) -> FileResponse:
        """The file that is being played to them, and no other. Parts of it, too (Range)."""
        b = bridge()
        caller = b.person_of(thread_of(who)) if b is not None else None
        talk = b.talks.get(caller.id) if caller is not None else None
        try:
            path = await from_disk(talk.player.file_of, tape) if talk is not None else None
        except (OSError, asyncio.TimeoutError):
            path = None
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, media_type=TYPES[path.suffix.lower()], headers={"Cache-Control": "private, no-store"})

    @router.websocket("/api/voice/conversation")
    async def conversation(ws: WebSocket, who: dict[str, Any] = Depends(session)) -> None:
        await ws.accept()

        async def no(why: str) -> None:
            await ws.send_text(json.dumps({"type": "over", "why": why}))
            await ws.close()

        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), HELLO_S))
            if not isinstance(hello, dict) or hello.get("type") != "hello":
                raise ValueError
        except (ValueError, KeyError, asyncio.TimeoutError, WebSocketDisconnect):
            await ws.close(code=1002)
            return
        b = bridge()
        if not switched_on(str(who.get("p") or "")):
            return await no("not_allowed")
        caller = b.person_of(thread_of(who)) if b is not None else None
        if caller is None or voice.engines() is None:
            return await no("off")
        talk = b.talks.get(caller.id)
        if isinstance(talk, Conversation):     # this may be another client, that plays files in another way
            talk.player.pause()
        if resume := hello.get("resume"):
            if not isinstance(talk, Conversation) or talk.ended or talk.id != resume:
                return await no("unavailable")
            line = talk.sound.attach()
            talk.again()
        else:
            talk = await b.converse(caller, functools.partial(
                Conversation, person=str(who.get("p") or ""), client=kept_audio.client_of(ws),
                again=hello.get("again") is True))
            if talk is None:
                return await no("unavailable")
            line = talk.sound.attach()
        talk.sound.plays_files = hello.get("player") is True
        talk.sound.echoes, talk.sound.muted, talk.sound.interrupted = hello.get("echo") == "none", False, False
        await _carry(ws, talk, line)

    return router


async def _carry(ws: WebSocket, talk: Conversation, line: int) -> None:
    sound = talk.sound

    async def write() -> None:
        while sound.line == line:
            if not sound.out:
                sound.more.clear()
                await sound.more.wait()
                continue
            x = sound.out.popleft()
            if isinstance(x, bytes):
                await ws.send_bytes(x)
                continue
            await ws.send_text(json.dumps(x))
            if x["type"] == "over":
                return
        # Another connection has taken over.
        await ws.send_text(json.dumps({"type": "over", "why": "elsewhere"}))

    async def read() -> None:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if sound.line != line:
                continue
            if (pcm := msg.get("bytes")) is not None:
                if len(pcm) <= MOST:
                    sound.feed(pcm)
                continue
            try:
                kind = (d := json.loads(msg.get("text") or "{}")).get("type")
            except (ValueError, AttributeError):
                continue
            if kind == "bye":
                talk.over("bye")
            elif kind == "stop":
                talk.stop_talking()
            elif kind == "wake":
                talk.wake()
            elif kind == "mute":
                sound.muted = d.get("on") is True
            elif kind == "still":
                sound.still(d.get("ms"))
            elif kind == "interrupted":
                talk.player.pause()            # and it stays so until he says "go on"
                sound.interrupt(d.get("on") is True)
            elif kind == "player":
                talk.player.reported(d.get("id"), d.get("state"), d.get("at_ms"))
            elif kind == "echo":
                sound.echoes = d.get("on") is False
                if sound.echoes:               # he couldn't be heard over it
                    talk.player.pause()

    jobs = [asyncio.create_task(write()), asyncio.create_task(read())]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if sound.line == line:
            talk.player.pause()
        sound.detach(line)
        try:
            await ws.close()
        except RuntimeError:                   # it has closed already
            pass
