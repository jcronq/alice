"""The clock of the simulated calls."""

from __future__ import annotations

import asyncio
import datetime
import threading
import time

import pytest

pytest.importorskip("numpy")

from tests import simulated_time  # noqa: E402

pytest.importorskip("fastapi")
from tests.test_alice_console_calls import vad  # noqa: E402,F401  (puts the console on the path)

REAL = time.perf_counter


def test_waiting_takes_no_time_and_passes_all_the_same():
    async def go():
        t, wall, stamp = time.monotonic(), time.time(), time.strftime("%s")
        await asyncio.sleep(3600)
        assert time.monotonic() - t == pytest.approx(3600, abs=0.1) == pytest.approx(time.time() - wall, abs=0.1)
        assert int(time.strftime("%s")) - int(stamp) in (3600, 3601)
        time.sleep(5)
        assert time.monotonic() - t == pytest.approx(3605, abs=0.1)

    before, began = (time.monotonic, time.time, time.sleep, time.strftime), REAL()
    simulated_time.run(go(), 9999)
    assert REAL() - began < 30
    assert (time.monotonic, time.time, time.sleep, time.strftime) == before


def test_the_clock_stands_still_while_something_is_at_work():
    def work():
        end = REAL() + 0.3
        while REAL() < end:
            pass
        return time.monotonic()

    async def go():
        t = time.monotonic()
        ticks = []

        async def tick():
            while True:
                await asyncio.sleep(0.01)
                ticks.append(time.monotonic())
        ticking = asyncio.create_task(tick())
        assert await asyncio.to_thread(work) == t and not ticks
        await asyncio.to_thread(time.sleep, 1.0)            # a slow engine: others go on meanwhile
        assert time.monotonic() - t == pytest.approx(1.0, abs=0.05) and len(ticks) > 90
        ticking.cancel()

    simulated_time.run(go())


def test_a_limit_still_ends_what_never_comes():
    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 5)
        await asyncio.Event().wait()

    with pytest.raises(asyncio.TimeoutError):
        simulated_time.run(go(), 60)


def test_the_clock_never_goes_back_from_one_run_to_the_next():
    seen = []

    async def go():
        await asyncio.sleep(100)
        seen.append((time.monotonic(), datetime.datetime.now()))

    simulated_time.run(go(), 999)
    simulated_time.run(go(), 999)
    assert seen[1][0] - seen[0][0] >= 100


def test_a_thread_of_somebody_else_sleeps_in_real_time_and_stops_nothing():
    """Left behind by another test; one like it once stopped the clock for good."""
    stop = threading.Event()

    def other():
        while not stop.is_set():
            time.sleep(0.01)

    async def go():
        await asyncio.sleep(0)
        t = threading.Thread(target=other, daemon=True)
        t.start()
        before = REAL()
        while REAL() - before < 0.1:
            await asyncio.sleep(1)
        stop.set()

    simulated_time.run(go(), 1e6)


def test_nobody_waits_for_a_slow_thread_any_more():
    async def go():
        slow = asyncio.create_task(asyncio.to_thread(time.sleep, 30))
        await asyncio.sleep(1)
        slow.cancel()
        t = time.monotonic()
        await asyncio.sleep(50)
        assert time.monotonic() - t == pytest.approx(50, abs=0.1)

    simulated_time.run(go())
