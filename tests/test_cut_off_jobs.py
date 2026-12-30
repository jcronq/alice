"""A restart cuts background jobs off, and afterwards she hears of each of them, once.

The real daemon, started twice, with a worker that never gets to its end."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import stat

import pytest

from alice_speaking import _dispatch, session_fork, soul
from alice_speaking.internal import open_jobs
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent, job_from_json, job_to_json
from alice_speaking.other_people import OtherPerson
from alice_speaking.transports import ChannelRef
from tests.house import OWNER, House

ROBIN = ChannelRef("signal", OWNER, durable=True)
BRIEF = "Count the boats in the harbour.\nEach of them once. " + "Look twice. " * 60


class Endless:
    def __init__(self, *_a, **_k) -> None: ...

    async def run(self, *_a, **_k):
        await asyncio.Event().wait()


@pytest.fixture
def home(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr("alice_speaking.daemon.make_kernel", Endless)
    cfg.speaking["session_fork"] = True                # and yet no fork takes it: she has to know herself
    return House(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api", "model": "x"})


async def begin(d, *briefs: str, person: str = "robin") -> list[str]:
    d._current_reply_channel, d._current_principal_display_name = ROBIN, "Robin"
    d._turn_audience = soul.Audience("person", person, True)
    return [await d._dispatch_subagent(f"job {n}", brief) for n, brief in enumerate(briefs)]


async def cut(d) -> None:
    """What the end of the daemon does."""
    tasks = list(d._subagent_tasks.values())
    await asyncio.sleep(0.05)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def restarted(home: House):
    home.start()
    home.daemon._recover_cut_off_jobs()
    return home.daemon


async def hears(home: House, turn=None) -> list[str]:
    """The turns she gets of it, through the real handler."""
    d, prompts = home.daemon, []

    async def run_turn(prompt, **_kw):
        prompts.append(prompt)
        assert d._current_reply_channel == ROBIN
        if turn is not None:
            turn(d)
        return ""

    d._run_turn = run_turn
    while not d._queue.empty():
        await _dispatch.handle_background_task_complete(home.ctx, d._queue.get_nowait())
    return prompts


def rows(home: House) -> dict:
    doc = json.loads((home.cfg.mind_dir / "inner" / "state" / "workers.json").read_text())
    return {w["handle"]: w for w in doc["workers"]}


@pytest.mark.parametrize("how", ["stopped", "killed"])
def test_after_the_restart_she_hears_of_all_that_were_cut_off(home, how) -> None:
    async def before() -> list[str]:
        d = home.daemon
        handles = await begin(d, BRIEF, "Paint the fence.")
        await d._steer_worker(handles[0], "Also the rowing boats.")
        if how == "stopped":
            await cut(d)
        else:                                          # nothing of the daemon runs any more
            state = {p: p.read_text() for p in (home.cfg.state_dir / "open-jobs").iterdir()}
            workers = home.cfg.mind_dir / "inner" / "state" / "workers.json"
            was = workers.read_text()
            await cut(d)
            workers.write_text(was)
            for p, text in state.items():
                p.write_text(text)
        assert d._queue.empty()                        # not "finished", with an empty result
        return handles

    async def after() -> list[str]:
        restarted(home)
        return await hears(home)

    handles = asyncio.run(before())
    (prompt,) = asyncio.run(after())
    assert {rows(home)[h]["outcome"] for h in handles} == {"cut_off"}
    for words in (*handles, "job 0", "job 1", "Count the boats", "Paint the fence", "cut off", "did NOT finish", "1 later addition"):
        assert words in prompt
    brief = home.cfg.state_dir / "open-jobs" / f"{handles[0]}.md"
    assert str(brief) in prompt and BRIEF in brief.read_text() and "Also the rowing boats." in brief.read_text()
    assert stat.S_IMODE(brief.stat().st_mode) == 0o600
    assert home.events("background_jobs_cut_off")
    # Once: the next restart has nothing to say.
    assert restarted(home)._queue.empty()


@pytest.mark.parametrize("how", ["raises", "ends early"])
def test_a_turn_that_breaks_off_gets_it_again(home, monkeypatch, how) -> None:
    monkeypatch.setattr(open_jobs, "AGAIN_S", 0.01)

    def broken(d) -> None:
        if how == "raises":
            raise RuntimeError("the line is down")
        d.turn_runner.clean_end = False

    async def go() -> None:
        await begin(home.daemon, BRIEF)
        await cut(home.daemon)
        d = restarted(home)
        assert len(await hears(home, broken)) == 1
        await asyncio.sleep(0.05)
        d.turn_runner.clean_end = True
        assert len(await hears(home)) == 1
        await asyncio.sleep(0.05)
        assert d._queue.empty() and restarted(home)._queue.empty()

    asyncio.run(go())


def test_another_restart_during_that_turn_and_she_hears_of_it_after_it(home) -> None:
    def dies(_d) -> None:
        raise asyncio.CancelledError

    async def go() -> None:
        await begin(home.daemon, BRIEF)
        await cut(home.daemon)
        restarted(home)
        with pytest.raises(asyncio.CancelledError):
            await hears(home, dies)
        restarted(home)
        assert len(await hears(home)) == 1

    asyncio.run(go())


def test_jobs_of_different_people_are_told_apart(home) -> None:
    async def go() -> list[str]:
        await begin(home.daemon, "Count the boats.")
        await begin(home.daemon, "Buy a present for Robin.", person="sam")
        await cut(home.daemon)
        restarted(home)
        return await hears(home)

    one, other = asyncio.run(go())
    assert "boats" in one and "present" not in one and "present" in other and "boats" not in other


def test_a_job_of_somebody_else_stays_theirs() -> None:
    """The lock of ``speaking.other_people`` holds for the turn that hears of it after the restart, too."""
    for held in (True, False):
        theirs = OtherPerson("sam", frozenset({"/tmp/a.png"}), "t-1", held)
        event = BackgroundTaskCompleteEvent(handle="bg-1", description="Count the boats.", result_text="", is_error=True,
                                            channel=None, principal_name="Sam", other=theirs)
        assert job_from_json(json.loads(json.dumps(job_to_json(event)))).other == theirs


def test_of_a_private_job_no_word_is_kept(home, monkeypatch) -> None:
    async def go() -> list[str]:
        d = home.daemon
        monkeypatch.setattr("alice_speaking.private_notes.knows", lambda _d: True)
        (handle,) = await begin(d, "Something secret.")
        await d._steer_worker(handle, "Also secret.")
        await cut(d)
        texts = [p.read_text() for p in (home.cfg.state_dir / "open-jobs").iterdir()]
        assert texts and not any("ecret" in t for t in texts)
        restarted(home)
        return await hears(home)

    (prompt,) = asyncio.run(go())
    assert "private conversation" in prompt and "ecret" not in prompt


def test_a_command_too_and_one_that_ends_leaves_nothing(home) -> None:
    async def go() -> list[str]:
        d = home.daemon
        d._current_reply_channel, d._current_principal_display_name = ROBIN, "Robin"
        await d._take_over_background_bash({"command": "true"}, None)
        await asyncio.wait_for(asyncio.gather(*d._subagent_tasks.values()), 20)
        assert d._queue.qsize() == 1 and not list((home.cfg.state_dir / "open-jobs").glob("*.json"))
        await d._take_over_background_bash({"command": "echo so far; sleep 60", "description": "wait"}, None)
        await asyncio.sleep(0.3)
        await cut(d)
        restarted(home)
        return await hears(home)

    (prompt,) = asyncio.run(go())
    assert "command, begun" in prompt and "sleep 60" in prompt and "bg-commands" in prompt


def test_no_copy_of_her_deals_with_it() -> None:
    event = session_fork.BackgroundTaskCompleteEvent("bg-1", "x", "", True, ROBIN, "Robin")
    assert session_fork._may_fork(event)
    assert not session_fork._may_fork(dataclasses.replace(event, kind=open_jobs.CUT_OFF))


def test_a_folder_that_cannot_be_written_stops_no_job(home, tmp_path) -> None:
    (tmp_path / "file").write_text("")
    home.daemon._open_jobs = open_jobs.OpenJobs(tmp_path / "file")

    async def go() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            assert await begin(home.daemon, "x")
            await cut(home.daemon)

    asyncio.run(go())
