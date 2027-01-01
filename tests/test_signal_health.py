"""Does the app say what is wrong with Signal? The real daemon and the real judgement, with a made-up
signal-cli and a model whose turns end as the test wants. Nothing here reaches anybody."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import httpx
import pytest

from alice_speaking import session_fork, signal_health
from alice_speaking.infra.signal_rpc import SignalRPC
from alice_speaking.internal import open_jobs
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.signal_health import SignalHealth, problem_in
from alice_speaking.tools.messaging import SELF_RECIPIENT
from core import turn_failure
from core.turn_failure import ModelError
from tests.house import GROUP, GUEST, OWNER, House

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))
from backend import signal_health as console  # noqa: E402

FILTERED = (
    "refusal invalid_request API Error: Some Model's safeguards flagged this message (https://example.org/aup). "
    "This sometimes happens with safe, normal conversations."
)
SECRET = "the boat is called Marigold"


# -- why a turn failed ------------------------------------------------------------


@pytest.mark.parametrize("text, reason", [
    (FILTERED, "safety"), ("None rate_limit ", "limit"), ("claude rate_limit", "limit"),
    ("stop_sequence authentication_failed Not logged in · Please run /login", "login"),
    ("stop_sequence server_error API Error: Can't reach the API server (EAI_AGAIN)", "unreachable"),
    ("invalid_request Prompt is too long", "too_long"), ("claude error: invalid_request", "refused"),
    ("timeout", "timeout"), ("stalled", "timeout"), ("Stream closed", "restarting"), ("", "other"), (None, "other"),
])
def test_the_reason_is_read_from_the_error(text, reason) -> None:
    assert turn_failure.classify(text) == reason


def test_of_an_exception() -> None:
    assert turn_failure.reason_of(ModelError("claude error: invalid_request", "safety")) == "safety"
    assert turn_failure.reason_of(asyncio.TimeoutError()) == "timeout"
    assert turn_failure.reason_of(KeyError("x")) == "other"


def test_the_sender_reads_the_reason_and_nothing_internal() -> None:
    for reason, words in turn_failure.WORDS.items():
        text = turn_failure.to_sender(reason)
        assert words in text and "Error" not in text and "invalid" not in text
    assert turn_failure.to_sender("safety", began=True).startswith("I couldn't finish")


def test_the_app_uses_the_same_words() -> None:
    assert console.WHY == turn_failure.WORDS


# -- the judgement, state by state ---------------------------------------------------

NOW = 1_800_000_000.0


def doc(**changes) -> dict:
    base = {
        "version": 1, "enabled": True, "receives": True, "phase": "running", "started_at": NOW - 9000, "updated_at": NOW - 5,
        "receiving": {"linked": True, "refused": False, "unreachable_since": None, "line_down_since": None, "reader_at": NOW - 5,
                      "behind_since": None, "last_message_at": NOW - 600, "last_good_at": NOW - 5},
        "sending": {"last_good_at": NOW - 500, "failures": 0, "since": None, "why": None, "held": 0, "quiet": False},
        "answering": {"last_good_at": NOW - 500, "failures": 0, "since": None, "why": None, "told": False},
        "aside": {"count": 0, "last_at": None},
    }
    for part, new in changes.items():
        base[part] = {**base[part], **new} if isinstance(new, dict) else new
    return base


def failed(n: int, why: str) -> dict:
    return {"failures": n, "since": NOW - 1200, "why": why}


@pytest.mark.parametrize("changes, state, words", [
    ({}, "green", "I answer"),
    # Nobody writes for a week, or never has: not a fault.
    ({"receiving": {"last_message_at": NOW - 7 * 86400}, "answering": {"last_good_at": NOW - 7 * 86400}}, "green", "works"),
    ({"receiving": {"last_message_at": None}, "answering": {"last_good_at": None}, "sending": {"last_good_at": None}}, "green", "works"),
    ({"sending": {"held": 3, "quiet": True}}, "green", "works"),
    ({"sending": {"held": 3}}, "yellow", "3 messages wait"),
    ({"receiving": {"unreachable_since": NOW - 30}}, "yellow", "no messages arrive"),
    ({"receiving": {"unreachable_since": NOW - 300}}, "red", "no messages arrive"),
    ({"receiving": {"linked": False}}, "red", "isn't linked"),
    ({"receiving": {"refused": True}}, "red", "doesn't accept my number"),
    ({"receiving": {"line_down_since": NOW - 60}}, "yellow", "line to Signal"),
    ({"receiving": {"line_down_since": NOW - 3600}}, "red", "line to Signal"),
    ({"receiving": {"reader_at": NOW - 600}}, "red", "haven't looked at them"),
    ({"receiving": {"behind_since": NOW - 10}}, "green", "works"),
    ({"receiving": {"behind_since": NOW - 200}}, "yellow", "behind"),
    ({"receives": False, "receiving": {"reader_at": None}}, "green", "works"),
    ({"sending": failed(1, "no_line")}, "yellow", "couldn't be reached"),
    ({"sending": failed(2, "rate")}, "red", "too many"),
    ({"sending": failed(1, "captcha")}, "red", "captcha"),
    ({"sending": failed(5, "identity")}, "yellow", "safety number"),
    ({"answering": failed(1, "timeout")}, "yellow", "took too long"),
    ({"answering": failed(2, "limit")}, "red", "usage limit"),
    ({"answering": failed(2, "login")}, "red", "sign-in"),
    ({"answering": failed(9, "from a newer version")}, "red", "something went wrong"),
    ({"phase": "restarting", "updated_at": NOW - 200}, "yellow", "restarting"),
    ({"phase": "restarting", "updated_at": NOW - 900}, "red", "haven't been running"),
    ({"updated_at": NOW - 200}, "red", "haven't been running"),
    ({"enabled": False}, "unknown", "isn't set up"),
    ({"version": 2}, "unknown", "no word"),
])
def test_each_state_has_a_colour_and_one_plain_sentence(changes, state, words) -> None:
    got = console.judge(doc(**changes), NOW)
    assert got["state"] == state and words in got["line"], got
    assert ("{at}" in got["line"]) <= (got["at"] is not None)
    for part in got["parts"]:
        assert ("{at}" in part["line"]) <= (part["at"] is not None)


def test_without_a_file_or_a_sign_in(tmp_path) -> None:
    assert console.view(tmp_path)["state"] == "unknown"
    (tmp_path / console.FILE_NAME).write_text(json.dumps(doc()))
    assert console.view(tmp_path, no_sign_in=True, now=NOW)["state"] == "red"


def test_what_was_set_aside_is_said() -> None:
    assert "2 notes to myself" in console.judge(doc(aside={"count": 2, "last_at": NOW}), NOW)["aside"]["line"]
    assert console.judge(doc(), NOW)["aside"] is None


# -- what the daemon writes down --------------------------------------------------------


class Clock:
    at = NOW

    def __call__(self) -> float:
        return self.at


@pytest.fixture
def book(tmp_path):
    clock, told = Clock(), []
    kw: dict = dict(account=OWNER, tell=told.append, now=clock, aside=(tmp_path / "aside",))
    health = SignalHealth(tmp_path / signal_health.FILE_NAME, **kw)
    health.clock, health.told, health.kw = clock, told, kw  # type: ignore[attr-defined]
    health.reader(0, 0)
    return health


def judged(book) -> dict:
    return console.judge(json.loads(book._path.read_text()), book.clock())


def test_signal_cli_doesnt_answer_and_comes_back(book) -> None:
    async def down() -> None:
        raise httpx.ConnectError("no")

    async def up() -> None: ...

    async def look(how) -> str:
        book._ask = how
        book.reader(0, 0)
        await book.look()
        return judged(book)["state"]

    async def go() -> None:
        assert await look(up) == "green"
        assert await look(down) == "yellow"
        book.clock.at += 100
        assert await look(down) == "red"
        assert book.doc["receiving"]["last_good_at"] == NOW
        assert await look(up) == "green"

    asyncio.run(go())


def test_single_drops_of_the_line_are_everyday_life_and_a_row_of_them_is_not(book) -> None:
    say = "WARN  ReceiveHelper - Connection closed unexpectedly, reconnecting in {} ms".format
    r = book.doc["receiving"]
    book.line(say(100))
    assert r["line_down_since"] is None
    for ms in (100, 200, 400, 800, 1600, 3200):
        book.line(say(ms))
    assert r["line_down_since"] == NOW
    book.line('{"envelope":{}}')
    assert r["line_down_since"] is None
    book.line(say(51200))
    book.clock.at += 60
    book._look(True)
    assert r["line_down_since"] is not None                 # the next try isn't due yet
    book.clock.at += 100
    book._look(True)
    assert r["line_down_since"] is None                     # it has got through, or there were another line


def test_the_account_is_refused(book) -> None:
    book.line("User +15555550999 is not registered.")
    assert not book.doc["receiving"]["refused"]
    book.line(f"User {OWNER} is not registered.")
    assert book.doc["receiving"]["refused"]


def test_a_broken_disk_stops_nobody(book, tmp_path) -> None:
    book._path = tmp_path / "a-file" / "x.json"
    (tmp_path / "a-file").write_text("")
    book.sent("rate")
    book.not_answered("safety")
    book.answered()


@pytest.mark.parametrize("answer, problem", [
    ({"result": {"timestamp": 7, "results": [{"type": "SUCCESS"}]}}, ""), ({"result": {"timestamp": 7}}, ""),
    ({"result": {"timestamp": 7, "results": [{"type": "RATE_LIMIT_FAILURE"}]}}, "rate"),
    ({"result": {"timestamp": 7, "results": [{"type": "IDENTITY_FAILURE"}]}}, "identity"),
    ({"result": {"timestamp": 7, "results": [{"type": "UNREGISTERED_FAILURE"}]}}, "not_on_signal"),
    ({"error": {"code": -5, "message": "CAPTCHA proof required for +15555550101"}}, "captcha"),
    ({"error": {"code": -1, "message": "Untrusted Identity for +15555550101"}}, "identity"),
    ({"error": {"code": -5, "message": "Rate limit exceeded"}}, "rate"), ({"error": {"message": "?"}}, "other"), (None, None), ({}, None),
])
def test_what_became_of_a_message_that_went_out(answer, problem) -> None:
    assert problem_in(answer) == problem


def test_the_client_keeps_the_books(book, tmp_path) -> None:
    log = tmp_path / "signal.log"
    log.write_text(
        "INFO  DaemonCommand - Starting\n"
        + json.dumps({"envelope": {"source": GUEST, "sourceNumber": GUEST, "timestamp": int((NOW - 60) * 1000),
                                   "dataMessage": {"message": SECRET, "timestamp": int((NOW - 60) * 1000)}}}) + "\n")
    answers = [
        httpx.Response(200, json={"error": {"message": f"Rate limit exceeded for {GUEST}"}}), httpx.Response(502, text="gone"),
        httpx.Response(200, json={"result": {"timestamp": 7}}),
    ]

    async def go() -> None:
        rpc = SignalRPC("http://signal.invalid", OWNER, log, tmp_path / "offset")
        await rpc._http.aclose()
        rpc._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: answers.pop(0)))
        rpc.health = book
        await rpc.send(GUEST, SECRET)
        assert (book.unsent, book.doc["sending"]["why"]) == (1, "rate")
        with pytest.raises(httpx.HTTPError):
            await rpc.send(GUEST, SECRET)
        assert (book.unsent, book.doc["sending"]["why"]) == (2, "no_line")
        await rpc.send(GUEST, SECRET)
        assert book.unsent == 0 and book.doc["sending"]["last_good_at"] == NOW
        messages = rpc.receive()
        assert (await anext(messages)).body == SECRET
        await messages.aclose()
        await rpc.aclose()

    asyncio.run(go())
    assert book.doc["receiving"]["last_message_at"] == NOW - 60
    # Times, counts and fixed words. No text, no number.
    written = book._path.read_text()
    assert SECRET not in written and GUEST not in written and OWNER not in written


# -- 31 December 2026, played through ---------------------------------------------------


@pytest.fixture
def home(cfg, monkeypatch, tmp_path):
    cfg.speaking["session_fork"] = True
    h = House(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api", "model": "x"})
    h.prompts, h.fails = [], lambda _prompt: None
    chat = tmp_path / "chat"
    chat.mkdir()

    async def run_kernel(_runner, _kernel, prompt, _spec, _handlers):
        h.prompts.append(prompt)
        if error := h.fails(prompt):
            raise error
        await h.daemon._send_message(SELF_RECIPIENT, "Here you are")
        return types.SimpleNamespace(text="", is_error=False, error=None, session_id="session-1")

    monkeypatch.setattr("alice_speaking.turn_runner.TurnRunner._run_kernel", run_kernel)

    def settle() -> None:
        d = h.daemon
        d._calls._book, d._calls._owner_id = d.address_book, "robin"
        d.turn_runner._chat_status_dir = chat
        d.turn_runner.session_id = "session-1"

    h.settle = settle
    settle()
    h.chat = lambda: [json.loads(x) for x in (chat / ".chat.jsonl").read_text().splitlines()] if (chat / ".chat.jsonl").exists() else []
    return h


def status(home) -> dict:
    d = home.daemon.signal_health
    d._linked = lambda: True
    d.reader(0, 0)
    d._look(True)
    d.save()
    return console.judge(json.loads(d._path.read_text()), d._now())


def record(home, handle: str, words: str, **kw) -> session_fork.Fork:
    event = BackgroundTaskCompleteEvent(handle=handle, description="count the boats", result_text="", is_error=False,
                                        channel=None, principal_name="Robin", asked_by="robin", **kw)
    fork = session_fork.Fork(f"fork-{handle}", event, state=session_fork.DONE, words=words, ended=1.0)
    home.daemon.forks._save(fork)
    home.daemon.forks._records.append(fork)
    return fork


def test_messages_arrive_and_every_answer_is_stopped(home, caplog) -> None:
    """What stands in a waiting record trips the model's filter, so each message that carries it fails."""
    def fails(prompt):
        return ModelError("claude error: invalid_request", "safety") if "TRIPWIRE" in prompt else None

    async def go() -> None:
        home.fails = fails
        await home.message("good morning")
        assert status(home)["state"] == "green"
        record(home, "bg-1", "TRIPWIRE in a finished job")

        await home.message(SECRET)
        assert status(home)["state"] == "yellow" and not home.chat()
        assert "a safety filter of the AI model stopped my answer" in home.signal.sent[-1][1]
        await home.message(SECRET)
        now = status(home)
        assert now["state"] == "red"
        assert now["line"].startswith("Your messages arrive, but my replies have been stopped since {at}: a safety filter")
        assert [p["state"] for p in now["parts"]] == ["green", "green", "red"]
        # Told once in the app, and the record is out of the way.
        assert len(home.chat()) == 1 and "safety filter" in home.chat()[0]["text"]
        assert "1 note to myself" in now["aside"]["line"]
        assert not home.daemon.forks._records
        aside = list((home.cfg.state_dir / "session-forks" / session_fork.ASIDE).iterdir())
        assert [p.name for p in aside] == ["fork-bg-1.json"] and "TRIPWIRE" in aside[0].read_text()

        # A restart in between changes nothing about it: the same incident, and the record stays where it is.
        home.start()
        home.settle()
        home.daemon.forks.recover()
        assert status(home)["state"] == "red" and not home.daemon.forks._records
        home.fails = lambda _p: ModelError("claude error: invalid_request", "safety")
        await home.message(SECRET)
        assert len(home.chat()) == 1

        home.fails = fails
        await home.message(SECRET)
        assert "TRIPWIRE" not in home.prompts[-1] and home.signal.sent[-1][1] == "Here you are"
        assert status(home)["state"] == "green"
        assert len(home.chat()) == 2 and "again" in home.chat()[1]["text"]
        await home.message("thanks")
        assert len(home.chat()) == 2

    asyncio.run(go())
    ends = home.events("signal_turn_end")
    assert [e["failure"] for e in ends] == [None, "safety", "safety", "safety", None, None]
    written = home.daemon.signal_health._path.read_text() + json.dumps(home.chat()) + json.dumps(home.events("session_fork_set_aside"))
    assert SECRET not in written and OWNER not in written


def test_an_outage_sets_no_record_aside(home) -> None:
    async def go() -> None:
        record(home, "bg-1", "Twelve boats.")
        home.fails = lambda _p: ModelError("claude rate_limit", "limit")
        for _ in range(4):
            await home.message("hello")
        assert "usage limit" in status(home)["line"] and status(home)["aside"] is None
        home.fails = lambda _p: None
        await home.message("hello")
        assert "Twelve boats." in home.prompts[-1] and not home.daemon.forks._records

    asyncio.run(go())


def test_a_private_record_stays_wordless(home) -> None:
    async def go() -> None:
        fork = record(home, "bg-1", SECRET)
        fork.private = True
        home.fails = lambda _p: ModelError("claude error: invalid_request", "safety")
        fork.event.description = next(iter(session_fork.PRIVATE_JOBS))
        for _ in range(2):
            home.daemon.forks._taken, home.daemon.forks._records = [fork], []
            home.daemon.forks.turn_over(False, "safety")

    asyncio.run(go())
    (kept,) = (home.cfg.state_dir / "session-forks" / session_fork.ASIDE).iterdir()
    assert SECRET not in kept.read_text()


def test_broken_off_is_not_failed(home) -> None:
    async def go() -> None:
        fork = record(home, "bg-1", "Twelve boats.")
        for _ in range(3):
            home.daemon.forks._taken, home.daemon.forks._records = [fork], []
            home.daemon.forks.turn_over(False)
        assert home.daemon.forks._records == [fork] and not fork.failed

    asyncio.run(go())


def test_the_news_of_cut_off_jobs_is_set_aside_too(home, monkeypatch) -> None:
    monkeypatch.setattr(open_jobs, "AGAIN_S", 0.0)
    from alice_speaking import _dispatch

    async def go() -> None:
        d = home.daemon
        d._open_jobs.began(BackgroundTaskCompleteEvent(handle="bg-7", description="paint the fence", result_text="", is_error=False,
                                                       channel=None, principal_name="Robin", asked_by="robin"), "Paint it green.")
        d._recover_cut_off_jobs()

        async def turn(reason: str) -> None:
            home.fails = lambda _p: ModelError("claude error", reason)
            await _dispatch.handle_background_task_complete(home.ctx, d._queue.get_nowait())
            await asyncio.sleep(0.02)

        for _ in range(3):
            await turn("limit")                 # says nothing about the news
        await turn("safety")
        assert d._queue.qsize() == 1
        await turn("safety")
        assert d._queue.empty() and not d._open_jobs.left()
        folder = home.cfg.state_dir / "open-jobs" / open_jobs.ASIDE
        assert sorted(p.name for p in folder.iterdir()) == ["bg-7.json", "bg-7.md"]
        assert "1 note to myself" in status(home)["aside"]["line"]
        assert status(home)["state"] == "green"             # nobody on Signal was waiting for it

    asyncio.run(go())
    assert home.events("background_jobs_set_aside")


def test_a_restart_in_the_middle_of_a_turn_is_no_failed_answer(home) -> None:
    async def go() -> None:
        def cancelled(_p):
            raise asyncio.CancelledError
        home.fails = cancelled
        for _ in range(3):
            with pytest.raises(asyncio.CancelledError):
                await home.message("hello")
        assert status(home)["state"] == "green"

    asyncio.run(go())


def test_an_answer_that_signal_doesnt_take_is_none(home) -> None:
    async def go() -> None:
        async def refused(*_a, **_k) -> None:
            home.daemon.signal_health.sent("rate")

        home.signal.send = refused
        for _ in range(2):
            await home.message("hello")
        now = status(home)
        assert now["state"] == "red" and "too many" in now["line"]
        assert len(home.chat()) == 1 and "Signal didn't take my message" in home.chat()[0]["text"]

    asyncio.run(go())


def test_members_of_a_group_hear_nothing_of_errors(home) -> None:
    async def go() -> None:
        home.fails = lambda _p: ModelError("claude error: invalid_request", "safety")
        await home.message("hello all", sender=GUEST, name="Gail", group=True)

    asyncio.run(go())
    assert home.signal.sent == [] and GROUP


def test_without_signal_there_is_nothing_to_watch(tmp_path) -> None:
    health = SignalHealth(tmp_path / "x.json", enabled=False)
    health.start()
    assert health._task is None
    assert console.judge(json.loads((tmp_path / "x.json").read_text()), health._now())["line"] == "Signal isn't set up."


def test_a_restart_is_announced_in_the_file(book) -> None:
    async def go() -> None:
        book.start()
        await asyncio.sleep(0.01)
        await book.stop()

    asyncio.run(go())
    assert judged(book)["state"] == "yellow" and "restarting" in judged(book)["line"]
    again = SignalHealth(book._path, **book.kw)
    again.save()
    assert judged(book)["state"] != "red" and again.doc["phase"] == "running"
