#!/usr/bin/env python3
"""Try a text conversation (backend/text_talk/): type invented lines, see her answers and how
long they took.

    text_talk_client.py --socket /run/user/1000/alice-text/text.sock --person <principal id>
    text_talk_client.py --socket … --person … --lines "hey" "what's for dinner?"
    text_talk_client.py --try <model>        # no Alice: the quick model alone, with invented pages

``--try`` starts a door of its own in a new folder, with a pretended daemon behind it that has an
invented page and says nothing. It costs one short request to the model per line, at most 20.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LINES = ["hey, you around?", "finally sat down. what a day", "did the fence dry in the end?", "haha told you",
         "what time is the plumber coming tomorrow?", "ok. tell me something nice"]
PAGE = """\
We painted the garden fence together this morning, you chose the green and I made fun of it. At noon it began to drizzle and we weren't sure it would dry; by four it was dry. You were tired after that and wanted to sit down with tea.
Open between us: I'm still looking for a lamp for the hall, the second shop answers tomorrow.
You'll probably ask about the fence or the lamp.
I said: Green suits you. The fence, I mean.
I said: Tea first, heroics later."""
HERS = [{"when": "today, 10:20", "them": "is this green too much?", "you": "Green suits you. The fence, I mean."},
        {"when": "today, 12:05", "them": "it's raining on my fence!!", "you": "Drizzling. Let's not write its obituary yet."},
        {"when": "today, 16:10", "them": "I'm done", "you": "Tea first, heroics later."}]


class Session:
    def __init__(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.r, self.w, self.n, self.sent, self.first = r, w, 0, {}, []
        self.answered = asyncio.Event()
        self.opened: asyncio.Future = asyncio.get_running_loop().create_future()

    def send(self, **m: object) -> None:
        self.w.write(json.dumps(m).encode() + b"\n")

    def say(self, text: str) -> None:
        self.n += 1
        self.answered.clear()
        self.sent[self.n] = time.monotonic()
        self.send(op="said", id=self.n, text=text)

    async def read(self) -> None:
        shown: set[int] = set()
        while line := await self.r.readline():
            m, now = json.loads(line), time.monotonic()
            last = now - self.sent[max(self.sent)] if self.sent else 0.0
            if m["op"] == "says":
                if (to := m.get("to")) is not None and to not in shown:
                    shown.add(to)
                    self.first.append(now - self.sent[to])
                print(f"  [{last:5.2f} s{', later' if m.get('later') else ''}] {m['text']}", flush=True)
            elif m["op"] == "looking":
                print(f"  [{last:5.2f} s] ({'looking into it' if m['on'] else 'done looking'})", flush=True)
            elif m["op"] == "done":
                self.answered.set()
            elif m["op"] == "opened":
                self.opened.set_result(True)
            else:                              # error, over
                print(f"  {m['op']}: {m.get('code') or m.get('why')}", flush=True)
                if not self.opened.done():
                    self.opened.set_result(False)
        self.answered.set()


async def pretended_daemon(folder: Path) -> asyncio.AbstractServer:
    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        def tell(**m: object) -> None:
            w.write(json.dumps(m).encode() + b"\n")

        with contextlib.suppress(ConnectionError):
            await r.readline()
            tell(ok=True, so_far=[], lines=HERS)
            while line := await r.readline():
                m = json.loads(line)
                if m["op"] == "turn":
                    if not m["page"]:
                        tell(n=m["n"], page=PAGE)
                    tell(done=m["n"], ok=True)
        w.close()

    return await asyncio.start_unix_server(serve, str(folder / "talk.sock"))


async def talk(args: argparse.Namespace, socket: str) -> None:
    r, w = await asyncio.open_unix_connection(socket)
    s = Session(r, w)
    reading = asyncio.create_task(s.read())
    t0 = time.monotonic()
    s.send(op="open", person=args.person, conversation=uuid.uuid4().hex, **({"place": args.place} if args.place else {}))
    if await s.opened:
        print(f"opened after {time.monotonic() - t0:.2f} s")
        await asyncio.sleep(args.wait)
        for text in args.lines or []:
            print(f"> {text}", flush=True)
            s.say(text)
            await s.answered.wait()
            await asyncio.sleep(args.pause)
        while not args.lines and (text := await asyncio.to_thread(sys.stdin.readline)):
            if text.strip():
                s.say(text.strip())
        s.send(op="end")
    await asyncio.wait({reading}, timeout=5)
    if s.first:
        print(f"first sentence: {len(s.first)} answers, median {statistics.median(s.first):.2f} s, "
              f"from {min(s.first):.2f} to {max(s.first):.2f} s")
    w.close()


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--socket")
    p.add_argument("--person", default="somebody")
    p.add_argument("--place", default="")
    p.add_argument("--lines", nargs="*", help="written one after the other; without it, type")
    p.add_argument("--pause", type=float, default=1.5, help="seconds between two lines")
    p.add_argument("--wait", type=float, default=1.0, help="seconds before the first one")
    p.add_argument("--try", dest="model", metavar="MODEL")
    args = p.parse_args()
    if not args.model:
        if not args.socket:
            p.error("--socket or --try")
        return await talk(args, args.socket)

    from backend.text_talk.door import Door
    from backend.text_talk.talk import Deps

    args.lines = (args.lines or LINES)[:20]
    with tempfile.TemporaryDirectory(prefix="text-talk-") as d:
        folder = Path(d)
        socket = folder / "app" / "text.sock"
        (folder / "policy.json").write_text(json.dumps({
            "socket": str(socket), "quick": args.model, "people": [{"id": args.person, "name": "Robin"}], "numbers": {}}))
        server = await pretended_daemon(folder)
        door = asyncio.create_task(Door(folder, Deps(core=lambda: "Warm, plain, a little dry. No flattery.")).run())
        while not socket.exists():
            await asyncio.sleep(0.05)
        try:
            await talk(args, str(socket))
        finally:
            door.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await door
            server.close()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
