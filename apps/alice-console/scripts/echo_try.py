#!/usr/bin/env python3
"""Try the Echo part of the console by itself: nothing of Alice's is touched.

It runs backend/echo with the console's own speech engines, in a folder of its own, against
an Echo or a simulated one. In Alice's place answers a line of text, so no message goes to
her, nothing lands in a chat, and the console that is running notices nothing.

    # a simulated Echo is told these WAVs, one after the other
    python3 scripts/echo_try.py --say question.wav --say follow-up.wav

    # the real one, before the console is told about it. Say the wake word and talk.
    python3 scripts/echo_try.py --echo 192.168.1.50 --people sam --speakers ~/.config/alice-console/speakers.json

``--speakers`` copies the voiceprints, so that nothing is learned into them. Words are printed
here, on this terminal, and kept nowhere. Ctrl-C ends it.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]


def arguments() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--echo", help="address or address:port of an Echo; without it, a simulated one")
    p.add_argument("--say", action="append", default=[], help="a WAV the simulated Echo is told")
    p.add_argument("--fake", action="store_true", help="the console's fake speech engines: no model is loaded")
    p.add_argument("--people", default="", help="names in the voiceprints that count as known, with commas")
    p.add_argument("--speakers", help="a speakers.json with voiceprints")
    p.add_argument("--answer", default="Got it. I heard you say: {text}", help="what is answered in Alice's place")
    p.add_argument("--follow", type=float, default=4.0, help="seconds of listening after an answer")
    p.add_argument("--verbose", action="store_true")
    return p.parse_args()


async def main(a: argparse.Namespace, folder: Path) -> None:
    import echo_sim
    from backend import voice
    from backend.calls.session import Deps
    from backend.echo.house import House

    people = [x.strip() for x in a.people.split(",") if x.strip()]
    chat, config = folder / "chat.jsonl", folder / "echo.yaml"
    t0 = time.monotonic()

    def tell(*what: object) -> None:
        print(f"{time.monotonic() - t0:7.2f}", *what, flush=True)

    async def post(text, thread, client_id, room, about, speaker) -> None:
        at = str(time.time())
        tell(f"to Alice, from {speaker}, in the {room}: {text!r}")
        rows = [{"from": "somebody", "at": at, "text": text, "client_id": client_id}]
        rows.append({"id": uuid.uuid4().hex, "from": "alice", "at": f"{at}+", "kind": "reply", "in_reply_to": at,
                     "text": a.answer.format(text=text)})
        with chat.open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)

    house = House(config, Deps(post=post, chat_log=lambda _t: chat, server_ready=None),
                  post=post, thread_of=lambda _p: None)
    if voice.engines() is None:
        raise SystemExit("no speech engines")
    await asyncio.to_thread(voice.engines()[1].synth, "Ready.")        # loaded before anybody waits for it
    sim = None
    if a.echo:
        address, _, port = a.echo.partition(":")
    else:
        sim = await echo_sim.SimEcho("Simulated Echo").open()
        address, port = "127.0.0.1", str(sim.port)
        await asyncio.to_thread(voice.engines()[0].words_of, echo_sim.tone(1.0).astype("float32") / 32768)
    config.write_text(json.dumps({"enabled": True, "people": people, "follow_up_seconds": a.follow,
                                  "echos": [{"room": "test room", "address": address, "port": int(port or 16700)}]}))
    running = asyncio.create_task(house.run())
    try:
        if sim is None:
            tell("waiting for the Echo; say the wake word")
            await running
            return
        while not sim.running or not house._preparing or not house._preparing.done():
            await asyncio.sleep(0.05)
        for path in a.say:
            if sim.state == echo_sim.IDLE:
                sim.wake()
            sim.say(echo_sim.read_wav(path))
            while sim.talking:
                await asyncio.sleep(0.01)
            end = sim.said_until
            while (first := sim.first_sound_after(end)) is None and sim.state != echo_sim.IDLE:
                await asyncio.sleep(0.01)
            tell(f"{Path(path).name}: first sound {first:.2f} s after the last one of theirs" if first else
                 f"{Path(path).name}: no answer")
            while sim.state == echo_sim.SPEAKING:
                await asyncio.sleep(0.02)
        while sim.state != echo_sim.IDLE:
            await asyncio.sleep(0.05)
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        if sim is not None:
            await sim.close()


if __name__ == "__main__":
    args = arguments()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    with tempfile.TemporaryDirectory(prefix="echo-try-") as d:
        # Before the console's modules are imported: they read these once. The voiceprints,
        # the scores and the settings are this folder's; only the models are the console's.
        os.environ["ALICE_CONSOLE_AUTH"] = str(Path(d) / "auth.json")
        os.environ["ALICE_CONSOLE_VOICE"] = "fake" if args.fake else "local"
        if args.speakers:
            shutil.copy(Path(args.speakers).expanduser(), Path(d) / "speakers.json")
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(main(args, Path(d)))
