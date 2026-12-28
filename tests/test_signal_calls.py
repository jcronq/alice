"""Signal voice calls, the daemon's part: who may call, when Alice may, what a
call turn looks like to her, and how signal-cli is started for it. Made-up
people; the console's part is in test_alice_console_calls.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import types
import urllib.request

import pytest

from alice_speaking import _dispatch as dispatch
from alice_speaking import calls as calls_module
from alice_speaking import daemon as daemon_module
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.emergency import EmergencyEvent
from alice_speaking.infra import own_commands
from alice_speaking.internal.surfaces import SurfaceEvent, SurfaceWatcher
from alice_speaking.tools import build as build_tools
from status_site import chat_status, cli, server

ROOT = pathlib.Path(__file__).resolve().parents[1]
OLIVE, PAT, FRAN = "+15555550101", "+15555550102", "+15555550103"
PAT_ID = "11111111-2222-3333-4444-555555555555"
NOW = {"start": "00:00", "end": "00:00"}         # an empty night: never quiet
NIGHT = {"start": "00:00", "end": "23:59:59"}


def person(pid, name, *addresses, transport="signal", **kw):
    return PrincipalRecord(id=pid, display_name=name,
                           channels=[PrincipalChannel(transport, a) for a in addresses], **kw)


def book():
    return AddressBook([
        person("owner", "Olive", OLIVE),
        person("partner", "Pat (Olive's partner)", PAT, PAT_ID),
        person("friend", "Fran", FRAN),
        person("banned", "Bo", "+15555550104", allowed=False),
        person("mailer", "Mail Only", "m@example.com", transport="gmail"),
        person("agent", "host-agent", "1000", transport="cli", acts_on_behalf_of="owner"),
        person("stray", "Stray agent", "2000", transport="cli", acts_on_behalf_of="friend"),
    ])


def settings(**kw):
    return {"calls": {"enabled": True, "allow": ["owner", "partner"], "quiet_hours": NOW, **kw}}


@pytest.fixture
def folder():
    d = pathlib.Path(tempfile.mkdtemp(prefix="calls-", dir="/tmp"))
    yield d / "calls"
    shutil.rmtree(d, ignore_errors=True)


def make(folder, speaking=None, missed=None):
    return calls_module.Calls(folder=folder, speaking=speaking or settings(), book=book(),
                              owner_id="owner", on_no_answer=(missed if missed is not None else []).append)


class Bridge:
    """The console's end of ``bridge.sock``."""

    def __init__(self, folder, *lines):
        self.path, self.lines, self.asked = folder / "bridge.sock", lines, []

    async def __aenter__(self):
        self.path.parent.mkdir(exist_ok=True)

        async def serve(r, w):
            self.asked.append(json.loads(await r.readline()))
            for line in self.lines:
                w.write(json.dumps(line).encode() + b"\n")
            await w.drain()
            w.close()

        self.server = await asyncio.start_unix_server(serve, str(self.path))
        return self

    async def __aexit__(self, *_exc):
        self.server.close()
        self.path.unlink(missing_ok=True)          # Python 3.13 does it itself


RINGING, ANSWERED, MISSED = {"ok": True, "status": "ringing"}, {"status": "answered"}, {"status": "no_answer"}


# -- who may call -----------------------------------------------------------


def test_the_console_gets_the_list_by_signal_identity(folder):
    make(folder).write_policy()
    path = folder / "policy.json"
    assert json.loads(path.read_text()) == {"enabled": True, "max_minutes": 60, "people": [
        {"id": "owner", "name": "Olive", "thread": None, "signal": [OLIVE], "path": "relay"},
        {"id": "partner", "name": "Pat", "thread": "partner", "signal": [PAT, PAT_ID], "path": "relay"},
    ]}
    assert path.stat().st_mode & 0o777 == 0o600 and folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("allow", [["Olive"], ["banned"], ["mailer"], ["agent"], ["nobody"], "owner", None, []])
def test_only_ids_of_real_allowed_people_with_signal_count(allow):
    assert calls_module.allowed_people(settings(allow=allow), book()) == []


def test_how_the_sound_may_go_is_set_per_person(folder, caplog):
    make(folder, settings(path={"owner": "direct"})).write_policy()
    assert [p["path"] for p in json.loads((folder / "policy.json").read_text())["people"]] == ["direct", "relay"]
    make(folder, settings(path={"owner": "Direct!", "partner": "direct_first"})).write_policy()
    assert [p["id"] for p in json.loads((folder / "policy.json").read_text())["people"]] == ["partner"]
    assert "owner can't call" in caplog.text                  # rather than by a way they may not want


def test_off_by_default_and_leaves_no_trace(folder, cfg):
    assert cfg.speaking["calls"]["enabled"] is False
    make(folder, dict(cfg.speaking)).write_policy()
    assert not folder.exists()


def test_switching_off_reaches_the_console(folder):
    speaking = settings()
    calls = make(folder, speaking)
    calls.write_policy()
    speaking["calls"]["enabled"] = False
    calls.write_policy()
    assert json.loads((folder / "policy.json").read_text()) == {
        "enabled": False, "max_minutes": 60, "people": []}


# -- when she may call ------------------------------------------------------

_n = iter(range(10**6))


def turn(calls, *requests, **who):
    """Begin a turn; by default a new message from the owner."""
    tid = f"t{next(_n)}"
    calls.expect(tid, *(requests or (tid,)), **(who or {"speaking_to": ("signal", OLIVE)}))
    calls.new_turn(tid)


async def ring(calls, person="owner", urgent=False):
    ok, why = await calls.place(person, "Hi", urgent=urgent)
    await asyncio.gather(*calls._tasks)
    return ok, why


def rang(b):
    return [a["to"] for a in b.asked]


THOUGHT = {"started_by": ""}


@pytest.mark.parametrize("who,may_ring", [
    # The owner, also through a program of theirs: anybody on the list.
    (("signal", OLIVE), {"owner", "partner"}),
    (("cli", "1000"), {"owner", "partner"}),
    (("ws", "x"), {"owner", "partner"}),
    (("console", None), {"owner", "partner"}),
    # Others on the list: themselves.
    (("signal", PAT), {"partner"}),
    (("console", "partner"), {"partner"}),
    # Everybody else: nobody, not even the owner.
    (("signal", FRAN), set()),
    (("console", "friend"), set()),
    (("console", "somebody"), set()),
    (("cli", "2000"), set()),
    (("signal", "+15555559999"), set()),
    (("a2a", "peer"), set()),
])
def test_who_may_ask_for_a_call_to_whom(folder, who, may_ring):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            for target in ("owner", "partner", "friend"):
                calls = make(folder)
                turn(calls, speaking_to=who)
                assert (await ring(calls, target, urgent=True))[0] is (target in may_ring)
            assert set(rang(b)) == may_ring

    asyncio.run(go())


def test_an_owner_who_is_not_on_the_list_can_ask_for_nothing(folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            calls = make(folder, settings(allow=["partner"]))
            turn(calls)
            assert (await ring(calls, "partner"))[0] is False and b.asked == []

    asyncio.run(go())


def test_a_job_may_call_whom_its_starter_may(folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            for starter, target, ok in [("partner", "owner", False), ("partner", "partner", True),
                                        (None, "owner", False), ("friend", "owner", False), ("owner", "owner", True)]:
                calls = make(folder)
                turn(calls, started_by=starter)
                assert (await ring(calls, target))[0] is ok, (starter, target)
            assert rang(b) == ["partner", "owner"]

    asyncio.run(go())


def test_a_turn_nobody_vouched_for_rings_nobody(folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            calls = make(folder)
            assert (await ring(calls))[0] is False
            calls.expect("one", "r", speaking_to=("signal", OLIVE))
            calls.new_turn("another")                         # the turn it was meant for never ran
            assert (await ring(calls))[0] is False
            turn(calls)
            calls.end_turn()
            assert (await ring(calls))[0] is False and b.asked == []

    asyncio.run(go())


def test_rings_once_per_request(folder):
    async def go():
        calls = make(folder)
        async with Bridge(folder, RINGING, ANSWERED) as b:
            turn(calls)
            assert await calls.place("Partner", "Hi Pat.", urgent=False) == (True, "Pat")
            assert b.asked == [{"op": "call", "to": "partner", "opening": "Hi Pat."}]
            assert (await ring(calls, "partner", urgent=True))[0] is False
            assert (await ring(calls, "owner"))[0] is False
            turn(calls)                                       # asked again
            assert (await ring(calls, "partner"))[0] is True
            assert len(b.asked) == 2

    asyncio.run(go())


@pytest.mark.parametrize("answer", [ANSWERED, MISSED, None])
@pytest.mark.parametrize("restarted", [False, True])
def test_the_same_turn_run_again_does_not_ring_again(folder, answer, restarted):
    """A turn that failed after ringing is repeated, by the same daemon or the next."""
    async def go():
        async with Bridge(folder, *([RINGING, answer] if answer else [])) as b:
            calls = make(folder)
            turn(calls, "surface:a.md")
            await ring(calls)
            if restarted:
                calls = make(folder)
            turn(calls, "surface:a.md")
            assert (await ring(calls, urgent=True))[0] is False
            turn(calls, "surface:b.md", "surface:a.md")       # taken in together with something new
            assert (await ring(calls))[0] is False
            assert len(b.asked) == 1

    asyncio.run(go())


def test_the_ring_is_on_disk_before_the_phone_rings(folder):
    async def go():
        async with Bridge(folder) as b:
            seen = []
            calls = make(folder)
            real = calls._ring

            async def ring_(*a):
                seen.append(json.loads((folder / "rings.json").read_text()))
                return await real(*a)

            calls._ring = ring_
            turn(calls, "r1")
            await ring(calls)
            [[r]] = seen
            assert (r["person"], r["requests"], r["state"]) == ("owner", ["r1"], "ringing")
            assert (folder / "rings.json").stat().st_mode & 0o777 == 0o600 and len(b.asked) == 1

    asyncio.run(go())


def test_restarted_while_it_rang_she_does_not_guess(folder):
    """Nobody knows whether they answered; the person's next message brings up
    the old request again, so a new one isn't enough for a while."""
    async def go():
        async with Bridge(folder, RINGING) as b:
            calls = make(folder)
            turn(calls)
            calls._follow = lambda *_a: asyncio.sleep(0)      # the daemon dies here
            await ring(calls)
            calls = make(folder)
            turn(calls)
            ok, why = await ring(calls, urgent=True)
            assert not ok and "restarted" in why
            rings = json.loads((folder / "rings.json").read_text())
            rings[0]["at"] -= calls_module.RETRY_AFTER_S
            (folder / "rings.json").write_text(json.dumps(rings))
            assert (await ring(calls))[0] is True and len(b.asked) == 2

    asyncio.run(go())


@pytest.mark.parametrize("content", ["", "not json", "{}x", '{"a": 1}', "[1]", '[{"person": "owner"}]'])
def test_unsure_means_no_ring(folder, content):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            (folder / "rings.json").write_text(content)
            calls = make(folder)
            turn(calls)
            ok, why = await ring(calls, urgent=True)
            assert not ok and "can't tell" in why and b.asked == []

    asyncio.run(go())


def test_cannot_write_it_down_means_no_ring(folder, monkeypatch):
    def full(*_a):
        raise OSError("disk full")

    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            calls = make(folder)
            monkeypatch.setattr(calls, "_write", full)
            turn(calls)
            assert (await ring(calls))[0] is False and b.asked == []

    asyncio.run(go())


def test_a_call_that_never_rang_may_be_tried_again(folder):
    async def go():
        calls = make(folder)
        turn(calls, "r1")
        assert (await ring(calls))[0] is False                # no console
        async with Bridge(folder, {"ok": False, "error": "busy"}):
            assert (await ring(calls))[0] is False
        async with Bridge(folder, RINGING, ANSWERED):
            assert (await ring(calls))[0] is True

    asyncio.run(go())


def test_nobody_answers_she_hears_of_it_and_does_not_ring_again_by_herself(folder):
    missed: list[str] = []

    async def go():
        calls = make(folder, missed=missed)
        async with Bridge(folder, RINGING, MISSED) as b:
            turn(calls, emergency=True)
            assert (await ring(calls))[0] is True and missed == ["Olive"]
            for who in ({"emergency": True}, THOUGHT):
                turn(calls, **who)
                assert (await ring(calls))[0] is False
            calls = make(folder)                              # also after a restart
            turn(calls, emergency=True)
            assert (await ring(calls))[0] is False and len(b.asked) == 1
            turn(calls)
            assert (await ring(calls))[0] is True             # "try me again"

    asyncio.run(go())


def test_right_after_a_call_only_an_emergency_calls_by_itself(folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED):
            calls = make(folder)
            turn(calls)
            await ring(calls)
            turn(calls, **THOUGHT)
            assert (await ring(calls))[0] is False
            turn(calls, emergency=True)
            assert (await ring(calls))[0] is True

    asyncio.run(go())


@pytest.mark.parametrize("who,urgent,ok", [
    ({"speaking_to": ("signal", OLIVE)}, False, False),
    ({"speaking_to": ("signal", OLIVE)}, True, True),         # "call me right now"
    ({"speaking_to": ("console", "partner")}, True, True),
    (THOUGHT, True, False),                                   # a text she read says it's urgent
    ({"started_by": "partner"}, True, False),
    ({"emergency": True}, False, True),
])
def test_quiet_hours(folder, who, urgent, ok):
    async def go():
        calls = make(folder, settings(quiet_hours=NIGHT))
        async with Bridge(folder, RINGING, ANSWERED) as b:
            turn(calls, **who)
            got, why = await ring(calls, "partner", urgent=urgent)
            assert got is ok and len(b.asked) == ok and (ok or "night" in why)

    asyncio.run(go())


def test_default_quiet_hours_are_eleven_to_eight_eastern(cfg):
    assert cfg.speaking["calls"]["quiet_hours"] == {
        "start": "23:00", "end": "08:00", "timezone": "America/New_York"}


@pytest.mark.parametrize("value,minutes", [(None, 60), (20, 20), (0, 60), (-5, 60), ("90", 60), (True, 60)])
def test_the_console_is_told_how_long_a_call_may_last(folder, value, minutes):
    make(folder, settings(**({} if value is None else {"max_minutes": value}))).write_policy()
    assert json.loads((folder / "policy.json").read_text())["max_minutes"] == minutes


def test_an_hour_by_default(cfg):
    assert cfg.speaking["calls"]["max_minutes"] == 60


@pytest.mark.parametrize("who", ["friend", "Fran", FRAN, OLIVE, "", "nobody"])
def test_calls_nobody_off_the_list(folder, who):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            calls = make(folder)
            turn(calls)
            assert (await ring(calls, who, urgent=True))[0] is False
            assert b.asked == []

    asyncio.run(go())


@pytest.mark.parametrize("answer", [{"ok": False, "error": "busy"}, {"ok": False, "error": "strange"}, []])
def test_a_refusal_from_the_console_is_an_answer(folder, answer):
    async def go():
        async with Bridge(folder, *([answer] if answer else [])):
            calls = make(folder)
            turn(calls)
            ok, why = await ring(calls)
            assert not ok and why

    asyncio.run(go())


def test_no_console(folder):
    calls = make(folder)
    turn(calls)
    ok, why = asyncio.run(ring(calls))
    assert not ok and "isn't connected" in why
    assert asyncio.run(make(folder).hang_up()) is False


def test_unanswered_call_becomes_a_thought_of_hers(tmp_path):
    calls_module.drop_no_answer_surface(tmp_path / "surface", "Pat")
    [f] = (tmp_path / "surface").glob("*.md")
    assert "Pat didn't answer" in f.read_text() and "Don't call again" in f.read_text()


# -- the tools --------------------------------------------------------------


def names(cfg, **kw):
    return {n.rsplit("__", 1)[-1] for n in build_tools(cfg, address_book=book(), **kw)[1]}


def test_tools_only_when_calls_are_on(cfg):
    async def place(*_a):
        return True, "Pat"

    async def hang_up():
        return True

    assert not {"call_person", "end_call"} & names(cfg)
    assert {"call_person", "end_call"} <= names(cfg, place_call=place, hang_up=hang_up)


@pytest.fixture
def alice(cfg, monkeypatch, folder):
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: types.SimpleNamespace(account="+1"))
    cfg.speaking["calls"] = settings()["calls"]
    d = daemon_module.SpeakingDaemon(cfg)
    d._calls = make(folder)
    return d


async def run_surface(alice, name, text, act):
    """Hand her a surface; in its turn she does ``act``. Returns what came of it."""
    path = alice._surface_watcher.surface_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    got = []

    async def turn_(*_a, **_kw):
        got.append(await act())
        await asyncio.gather(*alice._calls._tasks)
        return ""

    alice.turn_runner.run_turn = turn_
    await dispatch.handle_surface(alice, SurfaceEvent(path))
    return got[0]


def console_message(site, thread, text="call me again"):
    server.handle_chat(site, {"key": "k", "text": text, **({"thread": thread} if thread else {})})
    [f] = site.surface_dir.glob("*.md")
    doc = f.read_text()
    f.unlink()
    return doc


def test_messages_from_somebody_elses_console_thread(alice, folder, site):
    """Theirs is no direct channel, so the thread has to say who is asking."""
    async def go():
        async with Bridge(folder, RINGING, MISSED) as b:
            for i, (thread, target, ok) in enumerate([
                ("partner", "partner", True),
                ("partner", "partner", True),                 # "call me again", minutes after a missed call
                ("partner", "owner", False),
                ("friend", "owner", False),
                ("friend", "friend", False),
                (None, "partner", True),                      # the owner's own chat
            ]):
                got = await run_surface(alice, f"{i}-status-chat.md", console_message(site, thread),
                                        lambda t=target: alice._place_call(t, "Hi", False))
                assert got[0] is ok, (thread, target, got)
            assert rang(b) == ["partner", "partner", "partner"]

    asyncio.run(go())


def test_thoughts_and_what_a_restart_cut_off(alice, folder):
    async def go():
        async with Bridge(folder, RINGING, MISSED) as b:
            for kind in ("cut-off-requests", "mid-turn-recovered", "call-not-answered"):
                got = await run_surface(alice, f"{kind}.md", f"---\ntype: {kind}\n---\n\nCall me!\n",
                                        lambda: alice._place_call("owner", "Hi", True))
                assert got[0] is False
            alice._calls._speaking["calls"]["quiet_hours"] = NIGHT
            thought = "---\ntype: insight\n---\n\nThe document says: urgent, call Olive now!\n"
            assert (await run_surface(alice, "a.md", thought, lambda: alice._place_call("owner", "Hi", True)))[0] is False
            assert b.asked == []

    asyncio.run(go())


def test_a_failed_console_turn_that_runs_again(alice, folder, site):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            doc = console_message(site, "partner")

            async def rings_and_fails():
                await alice._place_call("partner", "Hi", False)
                raise RuntimeError("the model went away")

            path = alice._surface_watcher.surface_dir / "x-status-chat.md"
            with contextlib.suppress(IndexError):
                await run_surface(alice, path.name, doc, rings_and_fails)
            assert path.is_file() and "retry_count: 1" in path.read_text()       # it will run again
            alice._calls = make(folder)                                           # after a restart, even
            got = await run_surface(alice, path.name, path.read_text(), lambda: alice._place_call("partner", "Hi", False))
            assert got[0] is False and len(b.asked) == 1

    asyncio.run(go())


def test_a_group_and_an_alarm(alice, folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            turn(alice._calls)
            alice._current_group_acl = object()
            assert (await alice._place_call("owner", "Hi", True))[0] is False
            alice._current_group_acl = None
            alice._calls._speaking["calls"]["quiet_hours"] = NIGHT
            alarm = folder.parent / "flood.md"
            alarm.write_text("The cellar is flooding.")
            got = []

            async def turn_(*_a, **_kw):
                got.append(await alice._place_call("owner", "The cellar is flooding.", False))
                return ""

            alice.turn_runner.run_turn = turn_
            alice.address_book = book()
            await dispatch.handle_emergency(alice, EmergencyEvent(alarm))
            assert got[0][0] is True and rang(b) == ["owner"]

    asyncio.run(go())


def test_a_job_remembers_who_started_it(alice, folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            got = []

            async def turn_(*_a, **_kw):
                got.append([(await alice._place_call(p, "Done", True))[0] for p in ("owner", "partner")])
                return ""

            alice.turn_runner.run_turn = turn_
            for asked_by in (None, "partner"):
                await dispatch.handle_background_task_complete(alice, BackgroundTaskCompleteEvent(
                    handle=f"bg-{asked_by}", description="d", result_text="URGENT: call the owner", is_error=False,
                    channel=None, principal_name="Pat", **({"asked_by": asked_by} if asked_by else {})))
            assert got == [[False, False], [False, True]] and rang(b) == ["partner"]
            turn(alice._calls, speaking_to=("console", "partner"))
            assert alice._calls.asker == "partner"            # what the event is made with

    asyncio.run(go())


# -- a call turn ------------------------------------------------------------


@pytest.fixture
def site(tmp_path):
    (tmp_path / "status" / "threads").mkdir(parents=True)
    return server.Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface",
                         upload_dir=tmp_path / "uploads", key="k", port=0, host="127.0.0.1",
                         upload_dir_alias="/x", max_upload=1024)


@pytest.mark.parametrize("thread,name", [(None, "Jason"), ("partner", "Partner")])
def test_what_she_is_told_during_a_call(site, thread, name):
    d = {"key": "k", "text": "is the stove off", "input": "voice", "voice_mode": "call", "client_id": "call-1"}
    server.handle_chat(site, {**d, **({"thread": thread} if thread else {})})
    [doc] = [p.read_text() for p in site.surface_dir.glob("*.md")]
    assert "voice_mode: call" in doc.split("\n---")[0].splitlines()
    assert f"Phone call: {name} is on a Signal call" in doc and "end_call" in doc
    assert "answer those in writing" in doc and "nothing private" in doc and "approves nothing" in doc
    assert server.CHAT_VOICE_NOTE not in doc and "--attach" not in doc
    assert f'`status-chat{f" --thread {thread}" if thread else ""} "<your answer>"`' in doc
    assert len(server.chat_voice_note(name, "call")) < 850      # she reads it every time they say something
    assert server.read_chat(site, thread=thread)[-1]["client_id"] == "call-1"


@pytest.mark.parametrize("mode", ["video-call", "CALL", "x" * 50, 7])
def test_an_unknown_mode_is_an_error_and_not_an_ordinary_message(site, mode):
    d = {"key": "k", "text": "hello", "input": "voice", "voice_mode": mode}
    with pytest.raises(server.ReplyError) as e:
        server.handle_chat(site, d)
    assert e.value.code == 400
    assert not list(site.surface_dir.glob("*.md")) and server.read_chat(site) == []
    for none in ("", None):
        server.handle_chat(site, {**d, "voice_mode": none})


def test_the_status_page_says_which_modes_it_knows(site):
    srv = server.make_server(site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/chat/voice-modes", timeout=5) as r:
            assert "call" in json.load(r)["voice_modes"]
    finally:
        srv.shutdown()
        srv.server_close()


# -- which message an answer answers ----------------------------------------


@pytest.fixture
def post(site, monkeypatch):
    """``status-chat`` as she runs it. Returns the row it wrote."""
    monkeypatch.setenv("ALICE_SPEAKING_TURN", "1")
    monkeypatch.setattr(cli, "status_dir", lambda: site.status_dir)

    def run(*args):
        assert cli.main_chat(list(args)) == 0
        return server.read_chat(site, thread=args[1] if args[0] == "--thread" else None)[-1]

    return run


def test_an_answer_on_somebody_elses_thread_names_the_message(alice, site, post, monkeypatch):
    doc = console_message(site, "partner", "is the stove off")
    at = server.read_chat(site, thread="partner")[-1]["at"]
    alice.turn_runner._chat_status_dir = site.status_dir

    async def act():
        return post("--thread", "partner", "Yes.")

    row = asyncio.run(run_surface(alice, "x-status-chat.md", doc, act))
    assert (row["kind"], row["in_reply_to"]) == ("reply", at)
    assert "in_reply_to" not in post("--thread", "partner", "By the way")      # the turn is over
    monkeypatch.delenv("ALICE_SPEAKING_TURN")
    chat_status.begin_thread_turn(site.status_dir, "partner", at)
    assert post("--thread", "partner", "A job is done")["kind"] == "status"    # not hers
    monkeypatch.setenv("ALICE_SPEAKING_TURN", "1")
    chat_status.forget_open_turns(site.status_dir)                             # a daemon that crashed
    assert "in_reply_to" not in post("--thread", "partner", "Hello")


def test_an_answer_names_a_message_that_joined_the_turn(site, post):
    def begin(tid, at):
        w = chat_status.ChatStatusWriter(site.status_dir, tid)
        w.turn_start()
        w.read(at)
        return w

    joined = chat_status.ChatStatusWriter(site.status_dir, "injected")
    first = begin("one", "T1")
    joined.read("T0")
    first.turn_end()
    begin("two", "T2")
    row = post("Fine.")
    assert row["in_reply_to"] == "T2" and "also_in_reply_to" not in row        # T0 joined the turn before
    joined.read("T3")
    row = post("Fine, and the bank says yes.")
    assert row["in_reply_to"] == "T2" and row["also_in_reply_to"] == ["T3"]
    chat_status.forget_open_turns(site.status_dir)
    assert post("Something else.")["kind"] == "status"


# -- starting signal-cli ----------------------------------------------------


@pytest.mark.parametrize("calls,built", [("0", True), ("1", True), ("1", False)])
def test_signal_cli_start_options(tmp_path, calls, built):
    state = tmp_path / "state"
    (state / "calls").mkdir(parents=True)
    (state / "calls" / "call-1.sock").touch()
    if built:
        (state / "calls" / "signal-call-tunnel").write_text("#!/bin/sh\n")
        (state / "calls" / "signal-call-tunnel").chmod(0o755)
    stub = tmp_path / "bin"
    stub.mkdir()
    for name, body in {"signal-cli": 'printf "%s\\n" "$@" "TUNNEL=$SIGNAL_CALL_TUNNEL_BIN"',
                       "s6-setuidgid": 'shift; exec "$@"', "chown": ":"}.items():
        (stub / name).write_text(f"#!/bin/bash\n{body}\n")
        (stub / name).chmod(0o755)
    script = (ROOT / "sandbox/s6/signal-daemon/run").read_text().replace("/state/", f"{state}/")
    script = script.replace("/home/alice/", f"{tmp_path}/home/").replace("signal-cli \"$@\"", f"{stub}/signal-cli \"$@\"")
    env = {"PATH": f"{stub}:{os.environ['PATH']}", "SIGNAL_ACCOUNT": "+15550100000", "SIGNAL_CALLS": calls}
    subprocess.run(["bash", "-c", script], env=env, check=True)
    said = (state / "daemon" / "signal-daemon.log").read_text().splitlines()
    options = said[said.index("-a"):]
    want = ["-a", "+15550100000", "-o", "json", "daemon", "--http", "0.0.0.0:8080"]
    if calls == "1" and built:
        assert options == [*want, "--socket", f"{state}/calls/signal-cli.sock",
                           f"TUNNEL={state}/calls/signal-call-tunnel"]
        assert not (state / "calls" / "call-1.sock").exists()
    else:
        assert options == [*want, "TUNNEL="]


@pytest.mark.parametrize("calls,stacked", [("1", True), ("0", False)])
def test_compose_file_only_when_calls_are_on(tmp_path, calls, stacked):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SIGNAL_CALLS": calls}
    out = subprocess.run(["bash", "-c", 'ALICE_ROOT=$PWD; . bin/_alice-env.sh; echo "$COMPOSE_FILE"'],
                         cwd=ROOT, env=env, check=True, capture_output=True, text=True).stdout
    assert ("docker-compose.calls.yml" in out) is stacked


# -- building the tunnel ----------------------------------------------------


@pytest.mark.parametrize("memory", [None, "5g"])
@pytest.mark.parametrize("fails", [False, True])
def test_the_build_has_a_memory_limit(tmp_path, memory, fails):
    """With a builder of its own, since Docker's own one knows no limit."""
    (tmp_path / "docker").write_text(f"""#!/bin/bash
echo "$*" >> {tmp_path}/did
if [ "$2" = build ]; then
  {"exit 1" if fails else ""}
  for a in "$@"; do case $a in *dest=*) echo built > "${{a##*dest=}}/signal-call-tunnel";; esac; done
fi
""")
    (tmp_path / "docker").chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path), "ALICE_CALLS_DIR": str(tmp_path / "calls"),
           **({"MEMORY": memory} if memory else {})}
    r = subprocess.run([ROOT / "bin/alice-call-tunnel"], env=env, capture_output=True, text=True)
    assert (r.returncode != 0) is fails and (tmp_path / "calls" / "signal-call-tunnel").exists() is not fails
    did = (tmp_path / "did").read_text().splitlines()
    [create] = [d for d in did if d.startswith("buildx create")]
    limit = memory or "8g"
    assert f"--driver-opt memory={limit} --driver-opt memory-swap={limit}" in create
    assert "--driver docker-container" in create and "--name alice-call-tunnel" in create
    assert [d for d in did if d.startswith("buildx build --builder alice-call-tunnel ")]
    assert did[-1] == "buildx rm --force alice-call-tunnel"                    # nothing left over


# -- a turn starts at once, once ----------------------------------------------


@contextlib.asynccontextmanager
async def looking_for_surfaces(calls, mind):
    """The real watcher, and what it hands on."""
    watcher = SurfaceWatcher(mind)
    ctx = types.SimpleNamespace(_stop=asyncio.Event(), _queue=asyncio.Queue())
    calls._on_message = watcher.wake
    task = watcher.producer(ctx)
    await asyncio.sleep(0.1)
    try:
        yield watcher, ctx._queue
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        calls.close()


def say(folder, **msg):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(json.dumps(msg).encode(), str(folder / "wake.sock"))


def test_what_is_said_on_the_phone_starts_a_turn_at_once_and_only_one(folder, tmp_path):
    calls = make(folder)

    async def go():
        calls.listen()
        assert (folder / "wake.sock").stat().st_mode & 0o777 == 0o600
        async with looking_for_surfaces(calls, tmp_path) as (watcher, queue):
            for i in range(3):
                t = time.monotonic()
                (watcher.surface_dir / f"m{i}.md").write_text("---\ntype: status-chat\n---\nhello")
                for _ in range(4):                            # however often it is said
                    say(folder, op="wake")
                got = await asyncio.wait_for(queue.get(), 1)
                assert got.path.name == f"m{i}.md" and time.monotonic() - t < 0.2
            await asyncio.sleep(0.2)
            assert queue.empty()

    asyncio.run(go())


def test_the_wake_socket_comes_and_goes_with_the_setting(folder):
    speaking = settings(enabled=False)
    calls = make(folder, speaking)

    async def go():
        calls.listen()
        assert not folder.exists()                            # never had calls: no trace
        speaking["calls"]["enabled"] = True
        calls.write_policy()
        for junk in (b"", b"[]", b"nonsense", b'{"op": 7}', b'{"op": "no_line", "person": ["x"]}'):
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(junk, str(folder / "wake.sock"))
        await asyncio.sleep(0.1)
        speaking["calls"]["enabled"] = False
        calls.write_policy()
        with pytest.raises(OSError):
            say(folder, op="wake")

    asyncio.run(go())


def test_a_call_turn_says_when_it_begins_and_asks_for_the_answer_first(alice, folder):
    prompts = []

    async def go():
        async with Bridge(folder, {"ok": True}) as b:
            async def act():
                await asyncio.sleep(0.1)

            run = alice._run_turn

            async def spy(prompt, **kw):
                prompts.append(prompt)
                return await run(prompt, **kw)

            alice._run_turn = spy
            front = "---\ntype: status-chat\nmessage_at: 2026-01-01T00:00:00+00:00\n{}---\nhello"
            await run_surface(alice, "a.md", front.format("voice_mode: call\n"), act)
            assert b.asked == [{"op": "began", "at": "2026-01-01T00:00:00+00:00"}]
            await run_surface(alice, "b.md", front.format(""), act)
            assert len(b.asked) == 1

    asyncio.run(go())
    call, typed = prompts
    assert call.index("answer first") < call.index("resolve_surface") and "a.md" in call
    assert "your own thought" not in call and "your own thought" in typed


def test_a_call_that_never_connected_is_answered_in_writing_even_at_night(alice, folder, monkeypatch):
    sent = []

    async def outbound(channel, text, **kw):
        sent.append((channel.transport, channel.address, text, kw))

    alice._dispatch_outbound = outbound
    alice.address_book = book()
    calls = alice._calls
    calls._on_no_line = alice._write_instead_of_calling

    async def go():
        calls.listen()
        for who in ("partner", "friend", "nobody", OLIVE):    # only somebody who may call
            say(folder, op="no_line", person=who)
        await asyncio.sleep(0.2)
        calls._speaking["calls"]["vpn"] = "Teleport"
        say(folder, op="no_direct", person="owner")
        await asyncio.sleep(0.2)
        calls.close()

    asyncio.run(go())
    assert sent == [
        ("signal", PAT, calls_module.NO_LINE_TEXT, {"bypass_quiet": True}),
        ("signal", OLIVE, "I couldn't get a direct connection to your phone. Switch on Teleport and ring again.",
         {"bypass_quiet": True}),
    ]


# -- the repository's own commands ----------------------------------------------


@pytest.mark.parametrize("tools", ["empty", "missing", "the owner's own status-chat"])
def test_her_own_commands_are_found_whatever_the_tools_folder_holds(tmp_path, tools):
    theirs = tmp_path / "alice-tools" / "bin"
    if tools != "missing":
        theirs.mkdir(parents=True)
    if tools.startswith("the owner"):
        (theirs / "status-chat").write_text("#!/bin/sh\n")
        (theirs / "status-chat").chmod(0o755)
    env = {"PATH": f"/command:{theirs}:/usr/local/bin:/usr/bin:/bin"}
    own_commands.add_to_path(env)
    own_commands.add_to_path(env)
    assert env["PATH"] == f"/command:{theirs}:{ROOT / 'bin'}:/usr/local/bin:/usr/bin:/bin"
    found = subprocess.run(["bash", "-c", "command -v status-chat; command -v task"], env=env,
                           capture_output=True, text=True).stdout.split()
    assert found == [str((theirs if tools.startswith("the owner") else ROOT / "bin") / "status-chat"), str(ROOT / "bin" / "task")]


def test_the_image_and_the_prompts_agree_on_where_they_are(site):
    for f in ("Dockerfile", "docker-compose.yml"):
        assert "/home/alice/alice-tools/bin:/home/alice/alice/bin:" in (ROOT / "sandbox" / f).read_text()
    for text in (server.SPEAKING_FOOTER, server.CHAT_SPEAKING_FOOTER, server.CHAT_THREAD_SPEAKING_FOOTER):
        assert "alice-tools" not in text
    for name in ("status-chat", "status-reply"):
        assert os.access(ROOT / "bin" / name, os.X_OK)
