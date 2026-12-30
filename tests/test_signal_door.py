"""The Signal door: what passes to signal-cli, whichever program asks. signal-cli is a stand-in on a socket."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
from typing import Any

import httpx
import pytest

from alice_speaking.infra import signal_door
from alice_speaking.infra.signal_outbound_proxy import build_app
from alice_speaking.infra.signal_rpc import SignalRPC
from core import people

OWNER, FRIEND = "+15550000001", "+15550000003"
KEY = b"k" * 32


class Cli:
    """signal-cli's socket: answers everything, and tells of a message that came in first."""

    def __init__(self, path: str) -> None:
        self.path, self.got = path, []

    async def __aenter__(self) -> "Cli":
        async def client(reader: Any, writer: Any) -> None:
            writer.write(b'{"jsonrpc":"2.0","method":"receive","params":{}}\n')
            while line := await reader.readline():
                call = json.loads(line)
                self.got.append(call)
                writer.write(json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": {"timestamp": 7}}).encode() + b"\n")
            writer.close()
        self._server = await asyncio.start_unix_server(client, self.path)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._server.close()


@pytest.fixture
def place(tmp_path: pathlib.Path) -> Any:
    mind = tmp_path / "mind"
    (mind / "config" / "people").mkdir(parents=True)

    def make(mode: str = "on", record: str = "on") -> tuple[signal_door.Door, list[dict]]:
        (mind / "config" / "alice.config.json").write_text(json.dumps({"speaking": {"public_alice": mode}}))
        people.file_in(mind).write_text(json.dumps({"mode": record, "owner": "owner", "people": {
            "owner": {"name": "Olive", "ring": "home admins", "home_admin": True, "ways_in": {"signal": OWNER}},
            "friend": {"name": "Fran", "ring": "friends", "ways_in": {"signal": FRIEND}}}}))
        told: list[dict] = []
        return signal_door.Door(mind, KEY, lambda **kw: told.append(kw)), told
    make.mind = mind  # type: ignore[attr-defined]
    return make


def send(to: Any = FRIEND, **more: Any) -> dict:
    return {"jsonrpc": "2.0", "id": "x", "method": "send", "params": {"account": "+1", "message": "psst", "recipients": [to] if isinstance(to, str) else to, **more}}


def through(door: Any, *bodies: Any, headers: Any = None, method: str = "POST", path: str = "/api/v1/rpc") -> tuple[list[Any], list[dict]]:
    async def go() -> Any:
        with tempfile.TemporaryDirectory() as folder:
            async with Cli(f"{folder}/s") as cli:
                app = build_app(f"unix:{folder}/s", pathlib.Path(folder) / "log.jsonl", door=door)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://door") as http:
                    out = []
                    for body in bodies:
                        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                        out.append(await http.request(method, path, content=raw, headers=headers(raw) if headers else {}))
                return out, cli.got
    return asyncio.run(go())


def test_a_program_writes_to_home_admins_only(place):
    door, told = place()
    sly = [
        send(FRIEND), send([OWNER, FRIEND]), send([]), send("+15559999999"), send(OWNER, groupId="R3JvdXA="), send(OWNER, recipient=FRIEND),
        send(OWNER, username="fran.01"), send(OWNER, noteToSelf=True), send(OWNER, **{"group-id": "x"}), send([[FRIEND]]), {**send(OWNER), "method": "SEND"},
        {**send(OWNER), "method": "updateGroup"}, {**send(OWNER), "method": "startCall"}, {**send(OWNER), "method": "sendReceipt"}, {"method": "send"}, "send", [], None,
        [send(OWNER), send(FRIEND)],
        json.dumps(send(OWNER)).replace('"recipients"', f'"recipients": ["{FRIEND}"], "recipients"').encode(), b"not json",
    ]
    answers, got = through(door, *sly)
    assert got == [] and not any("result" in a.text for a in answers)
    assert told and "psst" not in str(told) and FRIEND not in str(told)
    answers, got = through(door, send(OWNER), {"jsonrpc": "2.0", "id": 1, "method": "version"}, [send(OWNER), send(OWNER)])
    assert [c["method"] for c in got] == ["send", "version", "send", "send"] and answers[0].json()["id"] == "x" and len(answers[2].json()) == 2


def test_what_the_daemon_has_signed_passes_once(place):
    door, _ = place()

    def signed(raw: bytes) -> dict:
        return {signal_door.HEADER: signal_door.sign(KEY, raw)}
    _, got = through(door, send(FRIEND), {**send(FRIEND), "method": "startCall"}, headers=signed)
    assert len(got) == 2
    raw = json.dumps(send(FRIEND)).encode()
    head = signal_door.sign(KEY, raw)
    assert door.signed(head, raw) and not door.signed(head, raw)                     # once
    for bad, body in ((signal_door.sign(b"x" * 32, raw), raw), (signal_door.sign(KEY, raw), raw + b" "), (signal_door.sign(KEY, raw, now=1.0), raw), ("", raw), ("a.b.c", raw)):
        assert not door.signed(bad, body)
    assert not signal_door.Door(place.mind, None).signed(signal_door.sign(KEY, raw), raw)


def test_the_real_client_signs(place, tmp_path):
    door, _ = place()

    async def go() -> list[dict]:
        with tempfile.TemporaryDirectory() as folder:
            async with Cli(f"{folder}/s") as cli:
                rpc = SignalRPC("http://door", "+1", tmp_path / "l", tmp_path / "o")
                await rpc._http.aclose()
                rpc._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(f"unix:{folder}/s", tmp_path / "log", door=door)))
                rpc.door_key = KEY
                assert await rpc.send(FRIEND, "hällo") == [7]
                await rpc.aclose()
                return cli.got
    assert asyncio.run(go())[0]["params"]["message"] == "hällo"
    assert json.loads((tmp_path / "log").read_text())["ok"] is True


def test_the_switch_and_the_record(place):
    for mode, record, passes, noted in (("off", "on", True, 0), ("compare", "on", True, 1), ("on", "off", False, 1), ("on", "compare", False, 1)):
        door, told = place(mode, record)
        _, got = through(door, send(FRIEND))
        assert bool(got) is passes and len(told) == noted, mode
    door, _ = place("on", "off")
    assert not through(door, send(OWNER))[1]                                         # nobody is known: the daemon signs, others don't pass
    door, _ = place("off")
    (place.mind / "config" / "alice.config.json").write_text("{")
    assert door.mode == "on"


def test_no_other_way_in(place):
    door, _ = place()
    for path in ("/api/v1/events", "/", "/api/v1/rpc/../rpc2"):
        answers, got = through(door, send(OWNER), path=path)
        assert answers[0].status_code == 404 and not got
    assert through(door, b"", method="GET", path="/api/v1/check")[0][0].status_code == 200


def test_the_consoles_socket_is_for_calls(place):
    door, _ = place()

    async def go() -> tuple[list[dict], list[dict]]:
        with tempfile.TemporaryDirectory() as folder:
            async with Cli(f"{folder}/s") as cli:
                server = await signal_door.CallsSocket(door, f"{folder}/calls", f"{folder}/s").serve()
                assert os.stat(f"{folder}/calls").st_mode & 0o777 == 0o600
                reader, writer = await asyncio.open_unix_connection(f"{folder}/calls")
                calls = [send(OWNER), {"id": 1, "method": "startCall", "params": {"recipient": [FRIEND]}}, {"id": 2, "method": "startCall", "params": {"recipient": [OWNER]}},
                         {"id": 3, "method": "subscribeCallEvents"}, {"id": 4, "method": "startCall", "params": {"recipient": [OWNER], "groupId": "x"}}]
                for c in calls:
                    writer.write(json.dumps(c).encode() + b"\n")
                answers = [json.loads(await reader.readline()) for _ in range(len(calls) + 1)]
                writer.close()
                await asyncio.sleep(0.01)
                server.close()
                return cli.got, answers
    got, answers = asyncio.run(go())
    assert [c["id"] for c in got] == [2, 3]
    assert {a.get("id") for a in answers if "error" in a} == {"x", 1, 4} and any(a.get("method") == "receive" for a in answers)


def test_the_key_is_taken_once_and_leaves_no_trace(tmp_path, monkeypatch):
    (tmp_path / "key").write_bytes(KEY)
    for _ in range(2):                                                             # also after a hot restart: the same open file
        fd = os.open(tmp_path / "key", os.O_RDONLY)
        os.lseek(fd, 32, os.SEEK_SET)
        monkeypatch.setenv(signal_door.KEY_FD, str(fd))
        assert signal_door.take_key() == KEY and signal_door.KEY_FD not in os.environ
        with pytest.raises(OSError):
            os.fstat(fd)
    assert signal_door.take_key() is None
