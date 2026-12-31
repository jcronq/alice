"""A password or key sent by Signal gets into no log, file or prompt.

All values here are made up. The tests at the end run the real daemon, the real
reader of signal-cli's log and the real Claude Code CLI against a scripted model,
then look for the value in every file, log record and request there is.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import pathlib
import stat
import subprocess
import time

import pytest

from alice_speaking import daemon as daemon_module
from alice_speaking.infra import signal_net, signal_rpc
from alice_speaking.infra.signal_rpc import SignalRPC
from alice_speaking.transports.signal import SignalTransport
from core import secret_net
from core.secret_net import MARK

from tests import claude_fake_anthropic
from tests.house import GROUP, GUEST, OWNER, House

VALUE = "made-up-Zq7vT4nK9wX2bL5cR8"
ACCOUNT = "+15555550100"
ROOT = pathlib.Path(__file__).resolve().parents[1]
LAST = {"message": "and now?"}
SAID = {"message": f"the nas password is {VALUE} thanks"}
LEFT = f"the nas password is {MARK} thanks"


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


_later = itertools.count(1)


def line(message: dict | None, *, source=OWNER, ts=None, edit=False, sync=False) -> str:
    """A line as signal-cli writes it (its ``JsonMessageEnvelope``)."""
    ts = ts or int(time.time() * 1000) + next(_later)
    data = {"timestamp": ts, "expiresInSeconds": 0, "viewOnce": False, **(message or {})}
    envelope = {
        "source": source, "sourceNumber": source, "sourceUuid": "00000000-0000-0000-0000-000000000001",
        "sourceName": "Robin", "sourceDevice": 1, "timestamp": ts, "serverReceivedTimestamp": ts,
        "serverDeliveredTimestamp": ts, "isUnidentifiedSender": False,
    }
    body = {"editMessage": {"targetSentTimestamp": ts - 9, "dataMessage": data}} if edit else {"dataMessage": data}
    if sync:
        to = {"destination": source, "destinationNumber": source, "destinationUuid": envelope["sourceUuid"]}
        body = {"syncMessage": {"sentMessage": to | (body if edit else data)}}
    return json.dumps({"envelope": envelope | body, "account": ACCOUNT}, separators=(",", ":")) + "\n"


class Reader:
    """The real reader of the log, on a log of its own."""

    def __init__(self, tmp_path, *, account=ACCOUNT, note_to_self=False) -> None:
        self.log, self.attachments = tmp_path / "signal-daemon.log", tmp_path / "attachments"
        self.attachments.mkdir(exist_ok=True)
        self.log.touch(mode=0o644)
        self.rpc = SignalRPC("http://127.0.0.1:1", account, self.log, tmp_path / "offset", note_to_self)
        self.rpc.net_folder = tmp_path

    def write(self, *lines: str) -> None:
        with self.log.open("a") as f:
            f.write("".join(lines))

    def read(self, count: int):
        async def go():
            got = []
            async for env in self.rpc.receive():
                got.append(env)
                if len(got) == count:
                    return got

        return asyncio.run(asyncio.wait_for(go(), 5))

    def attached(self, content: bytes, name="1a2b.txt", kind="text/plain") -> dict:
        (self.attachments / name).write_bytes(content)
        return {"contentType": kind, "filename": "made-up.txt", "id": name, "size": len(content)}


@pytest.fixture
def reader(tmp_path, monkeypatch):
    monkeypatch.setattr(signal_rpc, "DEFAULT_ATTACHMENTS_DIR", tmp_path / "attachments")
    return Reader(tmp_path)


@pytest.mark.parametrize("source, group", [(OWNER, None), (GUEST, None), (GUEST, {"groupId": GROUP, "type": "DELIVER"})])
def test_cut_out_of_the_log_where_it_stands(reader, source, group):
    before, after = line({"message": "hello"}), line(LAST)
    reader.write(before, line({**SAID, "groupInfo": group}, source=source), after)
    size = reader.log.stat().st_size
    first, said, last = reader.read(3)
    assert (first.body, said.body, last.body) == ("hello", LEFT, "and now?")
    assert said.secret_removed and not first.secret_removed and said.source == source
    text = reader.log.read_text()
    assert VALUE not in text and text.startswith(before) and text.endswith(after)
    assert reader.log.stat().st_size == size and mode(reader.log) == 0o600
    # Read again from the start after a restart, it is the same message.
    reader.rpc._save_offset(0)
    assert [e.body for e in reader.read(3)] == ["hello", LEFT, "and now?"]


def test_a_message_that_was_edited(reader):
    """The reader has never handed these on, but signal-cli writes them down."""
    reader.write(line(SAID, edit=True), line(LAST))
    assert reader.read(1)[0].body == "and now?"
    assert VALUE not in reader.log.read_text() and LEFT in reader.log.read_text()


def test_a_value_shorter_than_the_mark_still_leaves_a_whole_line(reader):
    reader.write(line({"message": "pin is 4821, the other pin is 5932"}), line(LAST))
    env, _ = reader.read(2)
    reader.rpc._save_offset(0)
    assert env.body == reader.read(2)[0].body == f"pin is {MARK}, the other pin is {MARK}"
    assert "4821" not in reader.log.read_text().replace(str(env.timestamp), "")


def test_ordinary_lines_stay_byte_for_byte(reader):
    lines = [line({"message": t}) for t in ("the password is wrong", "caf\u00e9 \u2028 \x85 ok")]
    raw = "".join(lines) + "INFO  not json: password: hunter2\n"
    reader.write(raw, line(LAST))
    assert len(reader.read(3)) == 3
    assert reader.log.read_text().startswith(raw)


def test_a_quote_of_an_earlier_message(reader):
    quote = {"id": 1, "authorNumber": OWNER, "text": SAID["message"]}
    reader.write(line({"message": "did that work?", "quote": quote}))
    (env,) = reader.read(1)
    assert (env.body, env.quote_text) == ("did that work?", LEFT)
    # It was dealt with when it came.
    assert not env.secret_removed and VALUE not in reader.log.read_text()


def test_mentions_stay_where_they_were(reader):
    text = f"\U0001f511 pw: {VALUE} \ufffc ask \ufffc"
    at = [len(text[: text.index("\ufffc")].encode("utf-16-le")) // 2]
    at.append(at[0] + 6)
    reader.write(line({"message": text, "mentions": [{"start": a, "length": 1, "number": GUEST} for a in at]}))
    (env,) = reader.read(1)
    units = env.body.encode("utf-16-le")
    assert [units[2 * m["start"]:][:2].decode("utf-16-le") for m in env.mention_spans] == ["\ufffc"] * 2


def test_an_attached_file(reader):
    entry = reader.attached(f"HOST=nas\nDB_PASSWORD={VALUE}\n".encode())
    picture = reader.attached(b"\xff\xd8\0" + VALUE.encode(), "p.jpg", "image/jpeg")
    reader.write(line({"message": "here", "attachments": [entry, picture]}))
    (env,) = reader.read(1)
    assert env.secret_removed and [a.secret_removed for a in env.attachments] == [True, False]
    assert env.attachments[0].path.read_text() == f"HOST=nas\nDB_PASSWORD={MARK}\n"
    assert env.attachments[0].size == env.attachments[0].path.stat().st_size
    assert env.attachments[1].path.read_bytes().endswith(VALUE.encode())  # nobody can read a picture here


def test_the_file_of_a_long_text_that_nobody_lists(reader):
    text = "bla " * 600 + f"password: {VALUE}\nbye"
    for name in ("whole", "old", "other"):
        reader.attached(text.encode() if name != "other" else VALUE.encode(), name)
    os.utime(reader.attachments / "old", (1, 1))
    reader.write(line({"message": text}))
    (env,) = reader.read(1)
    assert env.body.endswith(f"password: {MARK}\nbye")
    assert VALUE not in (reader.attachments / "whole").read_text()
    # Not this message's: left as they are.
    assert VALUE in (reader.attachments / "old").read_text() and VALUE in (reader.attachments / "other").read_text()


def test_a_file_outside_the_folder_is_left_alone(reader, tmp_path):
    (tmp_path / "outside.txt").write_text(f"password: {VALUE}")
    reader.write(line({"message": "here", "attachments": [{"contentType": "text/plain", "id": "../outside.txt"}]}))
    assert not reader.read(1)[0].secret_removed and VALUE in (tmp_path / "outside.txt").read_text()


def test_a_line_that_is_still_being_written(reader):
    raw = line(SAID).encode()
    cut = raw.index(VALUE.encode()) + 5

    async def go():
        with reader.log.open("ab", buffering=0) as f:
            f.write(raw[:cut])
            task = asyncio.create_task(anext(aiter(reader.rpc.receive())))
            await asyncio.sleep(0.5)
            assert not task.done()
            f.write(raw[cut:])
            return await asyncio.wait_for(task, 5)

    assert asyncio.run(go()).body == LEFT and VALUE.encode() not in reader.log.read_bytes()


@pytest.mark.parametrize("broken", ["screen", "rewrite"])
def test_when_the_net_fails_the_message_still_arrives(reader, monkeypatch, caplog, broken):
    def fail(*args):
        raise RuntimeError(f"can't do {args!r}")

    monkeypatch.setattr(signal_net, broken, fail)
    reader.write(line(SAID))
    with caplog.at_level(logging.DEBUG):
        (env,) = reader.read(1)
    assert env.body == SAID["message"] and "RuntimeError" in caplog.text and VALUE not in caplog.text


def test_when_the_log_has_moved_on_the_message_is_cut_all_the_same(tmp_path, caplog):
    log_file = tmp_path / "log"
    log_file.write_text("something else\n")
    assert signal_net.rewrite(log_file, 0, b"the old line", {"a": 1}) == '{"a":1}'
    assert log_file.read_text() == "something else\n" and "a secret is left" in caplog.text


def test_switched_off(reader, tmp_path):
    (tmp_path / "secret-net").write_text("off")
    raw = line(SAID)
    reader.write(raw)
    assert reader.read(1)[0].body == SAID["message"] and reader.log.read_text() == raw


def test_an_echo_of_her_own_text_is_still_known_as_one(tmp_path, monkeypatch):
    """On an account he shares with her: or she would answer herself."""
    monkeypatch.setattr(signal_rpc, "DEFAULT_ATTACHMENTS_DIR", tmp_path / "attachments")
    r = Reader(tmp_path, account=OWNER, note_to_self=True)
    r.rpc._sent_texts.append((time.monotonic(), SAID["message"]))
    r.write(line(SAID, sync=True), line({"message": f"password: {VALUE}"}, sync=True))
    (env,) = r.read(1)
    assert env.body == f"password: {MARK}" and VALUE not in r.log.read_text()


@pytest.mark.parametrize("script", ["sandbox/s6/signal-daemon/run", "sandbox/daemon/s6/signal-daemon/run"])
@pytest.mark.parametrize("there", [False, True])
def test_the_log_is_only_for_alice(tmp_path, script, there):
    log_file = tmp_path / "state" / "daemon" / "signal-daemon.log"
    if there:
        log_file.parent.mkdir(parents=True)
        log_file.touch(mode=0o644)
    stub = tmp_path / "bin"
    stub.mkdir()
    for name, does in {"signal-cli": "echo {}", "s6-setuidgid": 'shift; exec "$@"', "chown": ":"}.items():
        (stub / name).write_text(f"#!/bin/bash\n{does}\n")
        (stub / name).chmod(0o755)
    linked = tmp_path / "home/.local/share/signal-cli/data"
    linked.mkdir(parents=True)
    (linked / ACCOUNT).touch()
    text = (ROOT / script).read_text().replace("/state/", f"{tmp_path}/state/").replace("/home/alice/", f"{tmp_path}/home/")
    env = {"PATH": f"{stub}:{os.environ['PATH']}", "SIGNAL_ACCOUNT": ACCOUNT}
    subprocess.run(["bash", "-c", f"umask 022\n{text}"], env=env, check=True)
    assert log_file.read_text() == "{}\n" and mode(log_file) == 0o600


# -- the whole way ----------------------------------------------------------


class SimulatedSignal(SignalRPC):
    """The real client; only the network is missing."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.calls: list[tuple[str, dict]] = []

    async def _rpc(self, method, params, *, request_id="rpc"):
        self.calls.append((method, params))
        return {"result": {"timestamp": int(time.time() * 1000)}}

    @property
    def said(self) -> list[str]:
        return [p["message"] for m, p in self.calls if m == "send"]


class Home(House):
    def __init__(self, cfg, monkeypatch, tmp_path) -> None:
        self._patch = monkeypatch
        super().__init__(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api", "model": "claude-sonnet-4-5"})

    def start(self) -> None:
        self._patch.setattr(daemon_module, "SignalClient", SimulatedSignal)
        super().start()
        self.signal = self.daemon.signal
        self.cfg.signal_log_path.touch()

    def write(self, *lines: str) -> None:
        with self.cfg.signal_log_path.open("a") as f:
            f.write("".join(lines))

    async def listen(self, done) -> None:
        """The transport's own loops, until ``done``."""
        transport: SignalTransport = self.daemon.signal_transport
        task = transport.producer(self.ctx)
        try:
            async with asyncio.timeout(60):
                while not done():
                    await asyncio.sleep(0.05)
        finally:
            await transport.drain()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def world(cfg, monkeypatch, tmp_path, caplog):
    if claude_fake_anthropic.real_claude() is None:
        pytest.skip("needs the CLI bundled with the Agent SDK")
    caplog.set_level(logging.DEBUG)
    with claude_fake_anthropic.FakeAnthropic([{"text": "done"}] * 9) as api:
        claude_fake_anthropic.install(monkeypatch, tmp_path, api.url)
        yield Home(cfg, monkeypatch, tmp_path), api


def places_with(value: str, root: pathlib.Path) -> list[str]:
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and not p.is_symlink() and value.encode() in p.read_bytes()
    )


def check_clean(home, api, tmp_path, caplog, capfd, value=VALUE, kept=()):
    assert places_with(value, tmp_path) == list(kept)
    out, err = capfd.readouterr()
    for where, text in {
        "model": json.dumps(api.all_requests, ensure_ascii=False), "signal": repr(home.signal.calls),
        "log": caplog.text + "".join(map(repr, (r.__dict__ for r in caplog.records))), "stdout": out, "stderr": err,
    }.items():
        assert value not in text, where


def turns(home) -> list[dict]:
    path = home.cfg.turn_log_path
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_nothing_keeps_a_copy(world, tmp_path, caplog, capfd):
    home, api = world
    (tmp_path / "signal-attachments" / "f.env").write_text(f"DB_PASSWORD={VALUE}")
    home.write(
        line(SAID),
        line({"message": "and this", "attachments": [{"contentType": "text/plain", "id": "f.env"}]}),
        line(LAST),
    )
    asyncio.run(home.listen(lambda: len(turns(home)) == 3))
    check_clean(home, api, tmp_path, caplog, capfd)
    asked = json.dumps(api.all_requests, ensure_ascii=False)
    assert LEFT in asked and "then Secrets (/#secrets)" in asked
    assert [t["inbound"] for t in turns(home)] == [LEFT, "and this", "and now?"]
    # The places that could have kept it were really there.
    for place in (home.cfg.event_log_path, home.cfg.turn_log_path, home.cfg.signal_log_path, home.cfg.offset_path):
        assert place.stat().st_size, place


def test_nor_when_it_comes_in_the_middle_of_a_turn(world, tmp_path, caplog, capfd):
    home, api = world
    from alice_speaking.transports.base import ChannelRef

    home.daemon._current_reply_channel = ChannelRef(transport="signal", address=OWNER, durable=True)
    home.write(line(SAID))
    asyncio.run(home.listen(lambda: home.events("mid_turn_inbound_diverted") if home.cfg.event_log_path.exists() else False))
    # Waiting on disk, with what she is to say.
    assert places_with(LEFT, home.cfg.state_dir) and places_with("then Secrets (/#secrets)", home.cfg.state_dir)
    check_clean(home, api, tmp_path, caplog, capfd)


def test_the_switch_reaches_the_daemon(world):
    home, _ = world
    folder = home.cfg.mind_dir / "inner" / "status-server"
    folder.mkdir(parents=True)
    (folder / secret_net.SWITCH).write_text("off")
    home.write(line(SAID))
    asyncio.run(home.listen(lambda: bool(turns(home))))
    assert turns(home)[0]["inbound"] == SAID["message"]
