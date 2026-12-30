"""``secret <name>`` by Signal: the value gets into a locked file and nowhere else.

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
import time
import traceback

import pytest

from alice_speaking import daemon as daemon_module
from alice_speaking import secret_gate, silent_ack
from alice_speaking.infra import signal_rpc
from alice_speaking.infra.signal_rpc import SignalRPC, _parse_envelope
from alice_speaking.secret_gate import MAX_BYTES, Receipt, Refused, SecretGate, SecretStore, parse
from alice_speaking.transports.signal import SignalTransport

from tests import claude_fake_anthropic
from tests.house import GROUP, GUEST, OWNER, House

VALUE = "made-up-Zq7vT4nK9wX2bL5cR8"
OLDER = "made-up-older-Hd3Jf6Ga1Ps0"
KEY = "-----BEGIN MADE UP KEY-----\nqW3eR5tY7u\niO9pA1sD3f\n-----END MADE UP KEY-----"
ACCOUNT = "+15555550100"


# -- the words --------------------------------------------------------------


@pytest.mark.parametrize(
    "text, name, value",
    [
        (f"secret github-token\n{VALUE}", "github-token", VALUE),
        (f"Secret github-token {VALUE}", "github-token", VALUE),
        (f"  SECRET  github-token  \r\n\r\n{VALUE}  \n", "github-token", VALUE),
        (f"secret: github-token: {VALUE}", "github-token", VALUE),
        (f"secret github-token = {VALUE}", "github-token", VALUE),
        (f"secret key.pem\n{KEY}", "key.pem", KEY),
        (f"secret key.pem {KEY}", "key.pem", KEY),
        ("secret wifi four made up words", "wifi", "four made up words"),
        ("secret github-token", "github-token", ""),
    ],
)
def test_name_and_value(text, name, value):
    assert secret_gate.is_command(text)
    assert parse(text) == (name, value)


@pytest.mark.parametrize(
    "text, why",
    [
        (f"secret\n{VALUE}", "no_name"),
        (f"secret ../x\n{VALUE}", "bad_name"),
        (f"secret .bashrc\n{VALUE}", "bad_name"),
        (f"secret a/b\n{VALUE}", "bad_name"),
        (f"secret {'n' * 60}\n{VALUE}", "bad_name"),
        # The value where the name should be.
        ("secret ghp_madeupmadeupmadeup1234 github-token", "bad_name"),
        ("secret 0123456789abcdef0123456789abcdef\nx", "bad_name"),
        (f"secret github token\n{VALUE}", "two_places"),
    ],
)
def test_refused(text, why):
    assert secret_gate.is_command(text)
    with pytest.raises(Refused) as e:
        parse(text)
    assert str(e.value) == why


@pytest.mark.parametrize(
    "text", ["secret", "secret?", "secrets are fun", "Secret-santa is on", "it's a secret foo", "secret's out", "", None]
)
def test_ordinary_talk(text):
    assert not secret_gate.is_command(text)


@pytest.mark.parametrize("outcome", ["new", "replaced", "same", *secret_gate._WHY])
@pytest.mark.parametrize("leftover", [False, True])
def test_the_receipt_asks_for_nothing(outcome, leftover):
    """Or a turn that ends without a word would count as a missed reply."""
    receipt = Receipt(outcome, "github-token", 26, leftover=leftover)
    assert not silent_ack.asks(receipt.for_alice(int(time.time() * 1000)))
    assert ("Saved as github-token" in receipt.for_owner()) == receipt.saved
    assert "elete the message on your phone" in receipt.for_owner()


# -- the folder -------------------------------------------------------------


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_new_replaced_and_previous(tmp_path):
    folder = tmp_path / "secrets"
    store = SecretStore(folder)
    old_mask = os.umask(0)
    try:
        assert store.put("a", b"one") == "new"
        assert store.put("a", b"one") == "same"
        assert not (folder / ".previous" / "a").exists()
        assert store.put("a", b"two") == "replaced"
        assert store.put("a", b"three") == "replaced"
    finally:
        os.umask(old_mask)
    assert (folder / "a").read_bytes() == b"three"
    assert (folder / ".previous" / "a").read_bytes() == b"two"
    assert mode(folder) == mode(folder / ".previous") == 0o700
    assert mode(folder / "a") == mode(folder / ".previous" / "a") == 0o600
    assert sorted(p.name for p in folder.rglob("*")) == [".previous", "a", "a"]


def test_the_old_value_stays_when_the_new_one_cannot_be_written(tmp_path, monkeypatch):
    store = SecretStore(tmp_path / "secrets")
    store.put("a", b"one")
    monkeypatch.setattr(secret_gate.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.put("a", b"two")
    assert (tmp_path / "secrets" / "a").read_bytes() == b"one"
    assert not list((tmp_path / "secrets").glob(".incoming-*"))


def test_a_folder_that_was_too_open_is_closed_and_links_are_not_followed(tmp_path):
    folder = tmp_path / "secrets"
    folder.mkdir(mode=0o755)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("x")
    (folder / "a").symlink_to(elsewhere)
    with pytest.raises(OSError):
        SecretStore(folder).put("a", b"one")
    assert elsewhere.read_text() == "x" and mode(folder) == 0o700


# -- signal-cli's log -------------------------------------------------------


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
        self.log, self.folder = tmp_path / "signal-daemon.log", tmp_path / "secrets"
        self.attachments = tmp_path / "attachments"
        self.attachments.mkdir(exist_ok=True)
        self.log.touch(mode=0o644)
        self.seen: set[int] = set()
        self.rpc = SignalRPC("http://127.0.0.1:1", account, self.log, tmp_path / "offset", note_to_self)
        self.rpc.secret_gate = SecretGate(
            SecretStore(self.folder), is_owner=lambda s: s == OWNER, seen=lambda ts: ts in self.seen
        )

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

    def saved(self, name="github-token") -> str:
        return (self.folder / name).read_text()


@pytest.fixture
def reader(tmp_path, monkeypatch):
    monkeypatch.setattr(signal_rpc, "DEFAULT_ATTACHMENTS_DIR", tmp_path / "attachments")
    return Reader(tmp_path)


LAST = {"message": "and now?"}


@pytest.mark.parametrize("edit", [False, True])
def test_the_line_in_the_log_is_overwritten_where_it_stands(reader, edit):
    before, after = line({"message": "hello"}), line(LAST)
    reader.write(before, line({"message": f"secret github-token\n{VALUE}"}, edit=edit), after)
    size = reader.log.stat().st_size
    first, secret, last = reader.read(3)
    assert (first.body, last.body) == ("hello", "and now?")
    assert secret.secret == Receipt("new", "github-token", len(VALUE))
    assert VALUE not in repr(secret) and reader.saved() == VALUE
    text = reader.log.read_text()
    assert VALUE not in text and text.startswith(before) and text.endswith(after)
    assert reader.log.stat().st_size == size and mode(reader.log) == 0o600
    # Read again from the start, the line says the same, and nothing is saved again.
    again = _parse_envelope(text.splitlines()[1])
    assert (again.body, again.timestamp, again.source) == (secret.body, secret.timestamp, OWNER)


def test_a_key_of_several_lines_ends_like_a_file(reader):
    reader.write(line({"message": f"secret key.pem\n{KEY}"}))
    (env,) = reader.read(1)
    assert reader.saved("key.pem") == KEY + "\n" and env.secret.chars == len(KEY)


def test_characters_that_only_look_like_the_end_of_a_line(reader):
    value = "made up\x85valüe"
    # signal-cli doesn't escape these.
    raw = line({"message": "secret odd XX"}).replace("XX", value)
    reader.write(raw)
    (env,) = reader.read(1)
    assert reader.saved("odd") == value and value not in reader.log.read_text()
    assert env.secret.chars == len(value)


def test_a_line_that_is_still_being_written(reader):
    raw = line({"message": f"secret github-token\n{VALUE}"}).encode()
    cut = raw.index(VALUE.encode()) + 5

    async def go():
        with reader.log.open("ab", buffering=0) as f:
            f.write(raw[:cut])
            task = asyncio.create_task(anext(aiter(reader.rpc.receive())))
            await asyncio.sleep(0.5)
            assert not task.done()
            f.write(raw[cut:])
            return await asyncio.wait_for(task, 5)

    assert asyncio.run(go()).secret.saved
    assert reader.saved() == VALUE and VALUE.encode() not in reader.log.read_bytes()


@pytest.mark.parametrize(
    "message, source",
    [
        ({"message": f"secret github-token\n{VALUE}"}, GUEST),
        ({"message": f"secret github-token\n{VALUE}", "groupInfo": {"groupId": GROUP, "type": "DELIVER"}}, OWNER),
        ({"message": f"a secret github-token\n{VALUE}"}, OWNER),
    ],
)
def test_never_from_others_or_a_group(reader, message, source):
    reader.write(line(message, source=source))
    (env,) = reader.read(1)
    assert env.secret is None and not reader.folder.exists()


def test_a_quoted_secret_is_cut_out_and_not_saved(reader):
    quote = {"id": 1, "authorNumber": OWNER, "text": f"secret github-token\n{VALUE}"}
    reader.write(line({"message": "did that work?", "quote": quote}))
    (env,) = reader.read(1)
    assert env.body == "did that work?" and env.quote_text == "" and env.secret is None
    assert VALUE not in reader.log.read_text() and not reader.folder.exists()


def attached(reader, content: bytes, name="1a2b.txt", kind="text/plain") -> dict:
    (reader.attachments / name).write_bytes(content)
    return {"contentType": kind, "filename": "made-up.txt", "id": name, "size": len(content)}


def test_a_text_file_with_the_name_as_caption(reader):
    content = f"{VALUE}\nand a second line\n".encode()
    reader.write(line({"message": "secret github-token", "attachments": [attached(reader, content)]}))
    (env,) = reader.read(1)
    assert reader.saved().encode() == content and env.secret.chars == len(content)
    assert env.attachments == [] and not list(reader.attachments.iterdir())
    assert "made-up.txt" not in reader.log.read_text()


def test_a_long_text_which_signal_sends_as_a_file(reader):
    value = VALUE * 120
    text = f"secret github-token\n{value}"
    part = attached(reader, text.encode(), kind=secret_gate.LONG_TEXT)
    reader.write(line({"message": text, "attachments": [part]}))
    reader.read(1)
    assert reader.saved() == value and not list(reader.attachments.iterdir())


@pytest.mark.parametrize(
    "message, contents, why",
    [
        ("secret github-token", [b"\xff\xfe\x00"], "file"),
        ("secret github-token", [VALUE.encode() + b"\0"], "file"),
        ("secret github-token", [b"x" * (MAX_BYTES + 1)], "file"),
        ("secret github-token", [VALUE.encode(), VALUE.encode()], "file"),
        (f"secret github-token {VALUE}", [VALUE.encode()], "file"),
        ("secret github-token", [b" \n"], "no_value"),
        ("secret github-token", [], "no_value"),
        (f"secret\n{VALUE}", [], "no_name"),
    ],
)
def test_what_is_refused_is_cut_out_all_the_same(reader, message, contents, why):
    files = [attached(reader, c, name=f"{i}.bin") for i, c in enumerate(contents)]
    reader.write(line({"message": message, "attachments": files}))
    (env,) = reader.read(1)
    assert env.secret == Receipt(why) and not reader.folder.exists()
    assert not list(reader.attachments.iterdir()) and VALUE not in reader.log.read_text()
    assert "github-token" not in env.body + env.secret.for_owner().replace('"secret github-token"', "")


def test_a_file_outside_the_folder_is_left_alone(reader, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    part = {"contentType": "text/plain", "id": "../outside.txt"}
    reader.write(line({"message": "secret github-token", "attachments": [part]}))
    assert reader.read(1)[0].secret.outcome == "file" and outside.read_text() == "x"


def test_when_saving_fails_it_is_cut_out_and_said(reader, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def fail(_name, value):
        raise OSError(f"can't write {value!r}")

    monkeypatch.setattr(reader.rpc.secret_gate._store, "put", fail)
    reader.write(line({"message": f"secret github-token\n{VALUE}"}))
    (env,) = reader.read(1)
    assert env.secret == Receipt("failed") and "haven't saved" in env.secret.for_owner()
    assert VALUE not in reader.log.read_text() + caplog.text


def test_when_nobody_can_tell_who_sent_it(reader):
    def fail(_source):
        raise RuntimeError("no address book")

    reader.rpc.secret_gate._is_owner = fail
    reader.write(line({"message": f"secret github-token\n{VALUE}"}))
    assert reader.read(1)[0].secret == Receipt("failed")
    assert VALUE not in reader.log.read_text() and not reader.folder.exists()


def test_a_copy_that_stays_is_owned_up_to(reader, monkeypatch):
    monkeypatch.setattr(secret_gate.os, "fsync", lambda _fd: None)
    monkeypatch.setattr(signal_rpc, "blank_line", lambda *_a: False)
    reader.write(line({"message": f"secret github-token\n{VALUE}"}))
    (env,) = reader.read(1)
    assert env.secret.leftover and "still on the server" in env.secret.for_owner()
    assert "signal-cli's log" in env.body


def test_the_log_was_rotated_away_in_between(tmp_path):
    log_file = tmp_path / "log"
    log_file.write_text("something else\n")
    assert not secret_gate.blank_line(log_file, 0, b"the old line", b"{}")
    assert log_file.read_text() == "something else\n"


def test_an_old_line_read_again_does_not_replace_the_new_value(reader):
    reader.write(line({"message": f"secret github-token\n{OLDER}"}, ts=1000))
    reader.seen.add(1000)
    SecretStore(reader.folder).put("github-token", VALUE.encode())
    reader.read(1)
    assert reader.saved() == VALUE and OLDER not in reader.log.read_text()


def test_a_crash_before_the_offset_is_saved(reader, monkeypatch):
    """Saved, and then the process dies: the next one finds the line again."""
    raw = line({"message": f"secret github-token\n{VALUE}"})
    reader.write(raw)
    with monkeypatch.context() as m:
        m.setattr(signal_rpc, "blank_line", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            reader.read(1)
    assert reader.saved() == VALUE and VALUE in reader.log.read_text()
    (env,) = reader.read(1)
    assert env.secret.outcome == "same" and VALUE not in reader.log.read_text()
    assert not (reader.folder / ".previous" / "github-token").exists()


@pytest.mark.parametrize("edit", [False, True])
def test_a_note_to_self_on_an_account_he_shares_with_alice(tmp_path, monkeypatch, edit):
    monkeypatch.setattr(signal_rpc, "DEFAULT_ATTACHMENTS_DIR", tmp_path / "attachments")
    r = Reader(tmp_path, account=OWNER, note_to_self=True)
    r.rpc._sent_texts.append((time.monotonic(), "secret of mine"))
    r.write(line({"message": "secret of mine"}, sync=True, ts=1), line({"message": f"secret github-token {VALUE}"}, sync=True, edit=edit))
    (env,) = r.read(1)
    assert env.from_self_sync and env.secret.saved and VALUE not in r.log.read_text()
    assert [p.name for p in r.folder.iterdir() if p.is_file()] == ["github-token"]


def test_what_he_sends_to_somebody_else_is_none_of_our_business(tmp_path):
    r = Reader(tmp_path, account=OWNER, note_to_self=True)
    raw = line({"message": f"secret github-token {VALUE}"}, sync=True).replace(f'"destinationNumber":"{OWNER}"', f'"destinationNumber":"{GUEST}"')
    r.write(raw, line(LAST))
    assert r.read(1)[0].body == "and now?" and not r.folder.exists()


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


def check_clean(home, api, tmp_path, caplog, capfd, value=VALUE, kept=("secrets/github-token",)):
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
    (tmp_path / "signal-attachments" / "f.txt").write_text(OLDER)
    home.write(
        line({"message": "secret github-token", "attachments": [{"contentType": "text/plain", "id": "f.txt"}]}),
        line({"message": f"secret github-token\n{VALUE}"}, edit=True),
        line(LAST),
    )
    asyncio.run(home.listen(lambda: len(turns(home)) == 3))

    check_clean(home, api, tmp_path, caplog, capfd)
    check_clean(home, api, tmp_path, caplog, capfd, OLDER, ("secrets/.previous/github-token",))
    # He is told by code; she learns that they came, and when.
    assert [s for s in home.signal.said if s.startswith("Saved as github-token")] == [
        f"Saved as github-token ({len(OLDER)} characters). Now delete the message on your phone.",
        f"Saved as github-token ({len(VALUE)} characters). The one before it is kept as the previous version. "
        "Now delete the message on your phone.",
    ]
    asked = json.dumps(api.all_requests)
    assert f"{len(OLDER)} characters, new.]" in asked and f"{len(VALUE)} characters, replaced.]" in asked
    assert [t["inbound"][:29] for t in turns(home)] == ["[Secret github-token received"] * 2 + ["and now?"]
    # The places that could have kept it were really there.
    for place in (home.cfg.event_log_path, home.cfg.turn_log_path, home.cfg.signal_log_path, home.cfg.offset_path):
        assert place.stat().st_size, place
    assert [e["outcome"] for e in home.events("signal_secret")] == ["new", "replaced"]


def test_nor_when_it_comes_in_the_middle_of_a_turn(world, tmp_path, caplog, capfd):
    home, api = world
    from alice_speaking.transports.base import ChannelRef

    home.daemon._current_reply_channel = ChannelRef(transport="signal", address=OWNER, durable=True)
    home.write(line({"message": f"secret github-token {VALUE}"}))
    asyncio.run(home.listen(lambda: home.events("signal_secret") if home.cfg.event_log_path.exists() else False))
    assert home.events("mid_turn_inbound_diverted")
    assert places_with("Secret github-token received", home.cfg.state_dir)  # waiting on disk, without the value
    check_clean(home, api, tmp_path, caplog, capfd)


def test_nor_when_the_turn_crashes(world, tmp_path, caplog, capfd, monkeypatch):
    home, api = world
    seen = []

    async def crash(*args, **kwargs):
        error = RuntimeError("made-up crash")
        try:
            raise error
        except RuntimeError as exc:
            # A trace that shows what every local variable held.
            seen.append("".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format()))
            seen.extend(repr(f.f_locals) for f, _ in traceback.walk_stack(None))
            raise

    monkeypatch.setattr(home.daemon, "_run_turn", crash)
    home.write(line({"message": f"secret github-token\n{VALUE}"}))
    asyncio.run(home.listen(lambda: bool(turns(home))))
    assert seen and turns(home)[0]["error"]
    assert not any(VALUE in s for s in seen if "test_nor_when" not in s)
    check_clean(home, api, tmp_path, caplog, capfd)


def test_nor_when_the_daemon_dies_and_starts_again(world, tmp_path, caplog, capfd, monkeypatch):
    home, api = world
    home.write(line({"message": f"secret github-token\n{VALUE}"}))

    async def never(*_a, **_k):
        await asyncio.Event().wait()

    async def die() -> None:
        monkeypatch.setattr(home.daemon, "_run_turn", never)
        task = home.daemon.signal_transport.producer(home.ctx)
        journal = home.cfg.state_dir / "inbound-journal"
        async with asyncio.timeout(30):
            while not (journal.is_dir() and any(journal.iterdir())):
                await asyncio.sleep(0.05)
        task.cancel()  # no drain
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(die())
    assert places_with("Secret github-token received", home.cfg.state_dir / "inbound-journal")
    check_clean(home, api, tmp_path, caplog, capfd)
    home.start()
    home.daemon._recover_inbound_journal()
    assert "Secret github-token received" in turns(home)[-1]["inbound"]
    check_clean(home, api, tmp_path, caplog, capfd)
