#!/usr/bin/env python3
"""How long until a page of the console is heard on a call, with the real voice (4 threads, lowest priority).

Everything but the voice is made up and stays in a temporary folder. The time is from the wish until the first
sound that isn't silence can be sent; the call adds less than 0.1 s.

  python3 apps/alice-console/scripts/time_page_on_call.py --voice-dir ~/.cache/alice-console/voice
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

PAGE = "# The boat house\n\nThis page says what we know about the boat house, and what is to be done.\n\n" + "\n\n".join(
    f"## Part {n} about the {thing}\n\n" + " ".join(
        f"This is sentence {k} on the {thing}, and it says a little more about the work and what it costs." for k in range(1, 16))
    for n, thing in enumerate(("roof", "floor", "door", "jetty", "boats", "oars", "lights", "heating", "garden", "fence"), 1))


async def measure(rounds: int) -> None:
    import numpy as np
    from backend.calls.audio import RATE
    from backend.playing.pages import PageItem, Shelf
    from backend.reading.pages import Page
    from backend.reading.reader import Reader

    class Pages:
        async def get(self, name, _s):
            return Page(name, PAGE.replace("boat house", f"boat house {name}"))

        async def names(self, _s):
            return []

    folder = Path(tempfile.mkdtemp(prefix="page-times-"))
    reader = Reader(Pages(), lambda: folder)
    shelf = Shelf(reader, lambda: {"p": "x"}, "x")

    async def sound(tape, at: int = 0) -> None:
        while not len(x := tape.take(at, RATE // 5)) or np.abs(x).max() < 200:
            if tape.error:
                raise SystemExit(f"failed: {tape.error}")
            at += len(x)
            await asyncio.sleep(0.01)

    async def first(name: str):
        r = await shelf.read(PageItem(name, name))
        await sound(await r.open(), r.at)
        return r

    async def timed(what: str, job) -> object:
        t = time.monotonic()
        got = await job
        print(f"{time.monotonic() - t:5.2f} s  {what}", flush=True)
        return got

    async def go_to(r, where: str) -> None:
        r.go(section=where)
        await sound(await r.open())

    try:
        await timed("nothing prepared, and the voice's process isn't running", first("a"))
        for n in range(rounds):
            r = await timed("nothing prepared, the voice is running", first(f"b{n}"))
            await timed("…and at once to a heading 12 minutes further on", go_to(r, "heating"))
            await timed("…and from there back to the second heading", go_to(r, "roof"))
            r.shut()
        r = await shelf.read(PageItem("c", "c"))            # as when she calls: made while the phone rings
        tape = await r.open()
        await asyncio.sleep(8)
        await timed("prepared while the phone rang", sound(tape, r.at))
    finally:
        reader.close()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--voice-dir", type=Path, required=True, help="where the voice's files are")
    p.add_argument("--rounds", type=int, default=3)
    a = p.parse_args()
    os.environ["ALICE_CONSOLE_VOICE"] = "local"
    os.environ["ALICE_CONSOLE_VOICE_DIR"] = str(a.voice_dir.expanduser())
    asyncio.run(measure(a.rounds))


if __name__ == "__main__":
    main()
