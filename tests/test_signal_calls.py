"""Signal voice calls, the daemon's part: who may call, when Alice may, what a
call turn looks like to her, and how signal-cli is started for it. Made-up
people; the console's part is in test_alice_console_calls.py."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import types

import pytest

from alice_speaking import calls as calls_module
from alice_speaking import daemon as daemon_module
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.tools import build as build_tools
from alice_speaking.transports.base import ChannelRef
from status_site import server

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
        self.path.unlink()


RINGING, ANSWERED, MISSED = {"ok": True, "status": "ringing"}, {"status": "answered"}, {"status": "no_answer"}


# -- who may call -----------------------------------------------------------


def test_the_console_gets_the_list_by_signal_identity(folder):
    make(folder).write_policy()
    path = folder / "policy.json"
    assert json.loads(path.read_text()) == {"enabled": True, "people": [
        {"id": "owner", "name": "Olive", "thread": None, "signal": [OLIVE]},
        {"id": "partner", "name": "Pat", "thread": "partner", "signal": [PAT, PAT_ID]},
    ]}
    assert path.stat().st_mode & 0o777 == 0o600 and folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("allow", [["Olive"], ["banned"], ["mailer"], ["agent"], ["nobody"], "owner", None, []])
def test_only_ids_of_real_allowed_people_with_signal_count(allow):
    assert calls_module.allowed_people(settings(allow=allow), book()) == []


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
    assert json.loads((folder / "policy.json").read_text()) == {"enabled": False, "people": []}


# -- when she may call ------------------------------------------------------


@pytest.mark.parametrize("transport,address,ok", [
    ("signal", OLIVE, True), ("signal", PAT, True), ("cli", "1000", True), ("ws", "x", True),
    ("signal", FRAN, False), ("signal", "+15555559999", False), ("cli", "2000", False), ("a2a", "peer", False),
])
def test_who_may_have_her_call(folder, transport, address, ok):
    here = ChannelRef(transport=transport, address=address, durable=True)
    assert (make(folder).refusal(in_group=False, channel=here) is None) is ok
    assert make(folder).refusal(in_group=True, channel=here)


def test_rings_once_per_request(folder):
    async def go():
        calls = make(folder)
        async with Bridge(folder, RINGING, ANSWERED) as b:
            assert await calls.place("Partner", "Hi Pat.", urgent=False, asked=True) == (True, "Pat")
            assert b.asked == [{"op": "call", "to": "partner", "opening": "Hi Pat."}]
            assert (await calls.place("partner", "Hi", urgent=True, asked=True))[0] is False
            assert len(b.asked) == 1
            calls.new_turn()
            assert (await calls.place("partner", "Hi", urgent=False, asked=True))[0] is True

    asyncio.run(go())


def test_nobody_answers_she_hears_of_it_and_does_not_ring_again_by_herself(folder):
    missed: list[str] = []

    async def go():
        calls = make(folder, missed=missed)
        async with Bridge(folder, RINGING, MISSED) as b:
            await calls.place("owner", "Hi", urgent=True, asked=False)
            await asyncio.gather(*calls._tasks)
            assert missed == ["Olive"]
            calls.new_turn()
            assert (await calls.place("owner", "Hi", urgent=True, asked=False))[0] is False
            assert len(b.asked) == 1
            assert (await calls.place("owner", "Hi", urgent=False, asked=True))[0] is True   # "try me again"

    asyncio.run(go())


def test_quiet_hours(folder):
    async def go():
        calls = make(folder, settings(quiet_hours=NIGHT))
        async with Bridge(folder, RINGING, ANSWERED) as b:
            ok, why = await calls.place("owner", "Hi", urgent=False, asked=True)
            assert not ok and "night" in why and b.asked == []
            assert (await calls.place("owner", "Hi", urgent=True, asked=False))[0] is True

    asyncio.run(go())


def test_default_quiet_hours_are_eleven_to_eight_eastern(cfg):
    assert cfg.speaking["calls"]["quiet_hours"] == {
        "start": "23:00", "end": "08:00", "timezone": "America/New_York"}


@pytest.mark.parametrize("who", ["friend", "Fran", FRAN, OLIVE, "", "nobody"])
def test_calls_nobody_off_the_list(folder, who):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            assert (await make(folder).place(who, "Hi", urgent=True, asked=True))[0] is False
            assert b.asked == []

    asyncio.run(go())


@pytest.mark.parametrize("answer", [{"ok": False, "error": "busy"}, {"ok": False, "error": "strange"}, []])
def test_a_refusal_from_the_console_is_an_answer(folder, answer):
    async def go():
        async with Bridge(folder, *([answer] if answer else [])):
            ok, why = await make(folder).place("owner", "Hi", urgent=False, asked=True)
            assert not ok and why

    asyncio.run(go())


def test_no_console(folder):
    ok, why = asyncio.run(make(folder).place("owner", "Hi", urgent=False, asked=True))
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


def test_the_daemon_asks_who_is_talking(alice, folder):
    async def go():
        async with Bridge(folder, RINGING, ANSWERED) as b:
            alice._current_reply_channel = ChannelRef(transport="signal", address=FRAN, durable=True)
            assert (await alice._place_call("owner", "Hi", True))[0] is False
            alice._current_turn_kind = "emergency"           # an alarm, whoever it goes to
            alice._calls._speaking["calls"]["quiet_hours"] = NIGHT
            assert (await alice._place_call("owner", "The cellar is flooding.", False))[0] is True
            assert [a["to"] for a in b.asked] == ["owner"]
            alice._current_turn_kind, alice._current_group_acl = "signal", object()
            alice._current_reply_channel = ChannelRef(transport="signal", address=OLIVE, durable=True)
            alice._calls.new_turn()
            assert (await alice._place_call("owner", "Hi", True))[0] is False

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
    assert server.CHAT_VOICE_NOTE not in doc
    assert server.read_chat(site, thread=thread)[-1]["client_id"] == "call-1"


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
