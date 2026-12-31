"""Signal is one way to reach her, not a condition for starting (alice_speaking/infra/signal_link.py)."""

from __future__ import annotations

import asyncio
import time

import pytest

from alice_speaking.infra import signal_link
from alice_speaking.infra.signal_link import NOTE_FILE, SignalLink
from tests.test_daemon import FakeSignal

NUMBER, HERE = "+15555550100", "http://localhost:8080"


class Signal(FakeSignal):
    there = False

    async def wait_ready(self, timeout_seconds: float = 60.0) -> None:
        if not self.there:
            await asyncio.sleep(min(timeout_seconds, 0.05))
            raise TimeoutError("not reachable")


def link(tmp_path, client, *, linked: bool) -> SignalLink:
    data = tmp_path / "data"
    data.mkdir()
    if linked:
        (data / NUMBER).touch()
    return SignalLink(client, account=NUMBER, api=HERE, state_dir=tmp_path, alive=tmp_path / "alive", data=data)


@pytest.mark.parametrize("linked, why", [(False, "not-linked"), (True, "no-answer")])
def test_she_goes_on_without_it_says_so_and_connects_later(tmp_path, monkeypatch, linked, why) -> None:
    monkeypatch.setattr(signal_link, "RETRY_S", 0.02)
    client, came = Signal(), []

    async def run() -> None:
        it = link(tmp_path, client, linked=linked)
        assert await it.first_try() == why
        assert (tmp_path / NOTE_FILE).read_text().strip() == why and (tmp_path / "alive").exists()

        async def connected() -> None:
            came.append(1)
        it.keep_trying(connected)
        await asyncio.sleep(0.2)
        assert not came
        client.there = True
        await asyncio.wait_for(it._task, 5)
        assert came == [1] and not (tmp_path / NOTE_FILE).exists()
        await it.stop()
    asyncio.run(run())


def test_with_signal_there_nothing_is_said(tmp_path) -> None:
    client = Signal()
    client.there = True
    (tmp_path / NOTE_FILE).write_text("no-answer")                 # from the last time
    assert asyncio.run(link(tmp_path, client, linked=True).first_try()) is None
    assert not (tmp_path / NOTE_FILE).exists()


def test_a_number_that_was_never_linked_costs_no_minute(tmp_path) -> None:
    from alice_speaking.infra.signal_rpc import SignalRPC

    async def run() -> float:
        client = SignalRPC(api="http://127.0.0.1:9", account=NUMBER, log_path=tmp_path / "log", offset_path=tmp_path / "offset")
        began = time.monotonic()
        assert await link(tmp_path, client, linked=False).first_try() == "not-linked"
        await client.aclose()
        return time.monotonic() - began
    assert asyncio.run(run()) < 10


def test_the_whole_daemon_starts_without_signal_and_stops(cfg, monkeypatch) -> None:
    from alice_speaking import daemon as daemon_module
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **_k: Signal())
    monkeypatch.setattr(daemon_module, "ensure_auth_env", lambda **_k: None)
    monkeypatch.setattr(signal_link, "WAIT_S", 0.1)
    d = daemon_module.SpeakingDaemon(cfg)
    said = []
    monkeypatch.setattr(d.events, "emit", lambda event, **_f: said.append(event))

    async def run() -> None:
        running = asyncio.create_task(d.run())
        for _ in range(200):
            if "daemon_ready" in said or running.done():
                break
            await asyncio.sleep(0.05)
        d._drain.set()
        await asyncio.wait_for(running, 30)
    asyncio.run(run())
    assert said.index("signal_not_connected") < said.index("daemon_ready")
    assert (cfg.state_dir / NOTE_FILE).exists()
