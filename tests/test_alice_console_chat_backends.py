"""alice-console chat backends — one codebase, two per-host configs.

``ALICE_CONSOLE_CHAT_MODE`` picks the backend:
  * ``statussite`` (aimax1) — proxy to status-site; console stores nothing.
  * ``podman-exec`` (Bazzite) — run ``alice-client`` inside the container
    and keep a local JSONL log.

Both must store a sent message exactly once, carry the ``client_id``
echo identity (alice#968), and expose in-flight sends on /healthz.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    main = importlib.import_module("backend.main")
except ImportError as e:  # pragma: no cover
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


class _FakeStream:
    def __init__(self, lines: list[bytes], delay: float = 0.0, hang: bool = False):
        self._lines = list(lines)
        self._delay = delay
        self._hang = hang

    async def readline(self) -> bytes:
        if self._hang:
            await asyncio.sleep(3600)
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._lines.pop(0) if self._lines else b""

    async def read(self) -> bytes:
        return b""


class _FakeStdin:
    """Captures what the console writes to alice-client's stdin."""

    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, b: bytes) -> None:
        assert not self.closed, "write after close"
        self.data += b

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    """Stands in for ``podman exec … alice-client --json -p -``: takes the
    prompt on stdin, streams the configured wire events as JSON lines."""

    def __init__(self, events: list[dict], rc: int = 0, hang: bool = False, delay: float = 0.0):
        self.stdin = _FakeStdin()
        self.stdout = _FakeStream([(json.dumps(e) + "\n").encode() for e in events], delay, hang)
        self.stderr = _FakeStream([])
        self.returncode = None
        self._rc = rc
        self.killed = False

    async def wait(self):
        self.returncode = self._rc
        return self._rc

    def kill(self):
        self.killed = True
        self.returncode = -9


def _wire(text: str = "pong", turn_id: str = "t1") -> list[dict]:
    """A new-daemon turn: drafts that grow, then a final reply + chunk."""
    return [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": turn_id},
        {"type": "tool_call_start", "tool_use_id": "x", "name": "Read",
         "input": {"file_path": "/secret/path"}},
        {"type": "tool_call_end", "tool_use_id": "x", "is_error": False},
        {"type": "thinking_chunk", "text": "private reasoning"},
        {"type": "draft", "turn_id": turn_id, "reply_index": 0, "text": text[:2], "source": "send_message"},
        {"type": "draft", "turn_id": turn_id, "reply_index": 0, "text": text, "source": "send_message"},
        {"type": "reply", "turn_id": turn_id, "reply_index": 0, "text": text},
        {"type": "chunk", "text": text},
        {"type": "turn_end"},
        {"type": "done"},
    ]


@pytest.fixture
def podman(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    procs: list[_FakeProc] = []
    reply = {"events": _wire(), "hang": False, "rc": 0, "delay": 0.0}

    async def fake_exec(*cmd, **kw):
        assert kw.get("stdin") == asyncio.subprocess.PIPE, "prompt must go via stdin"
        calls.append(list(cmd))
        p = _FakeProc(reply["events"], rc=reply["rc"], hang=reply["hang"], delay=reply["delay"])
        procs.append(p)
        return p

    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "ALICE_CONTAINER", "experimental-alice")
    monkeypatch.setattr(main, "CONTAINER_CMD", ["podman"])
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", tmp_path / "chat-podman.jsonl")
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "att")
    monkeypatch.setattr(main, "CHAT_ATTACH_CONTAINER_DIR", "/state/att")
    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(main, "_CHAT_HUB", main._ChatHub())
    # Status-site must never be touched in podman mode.
    monkeypatch.setattr(main, "_chat_client", AsyncMock(side_effect=AssertionError("status-site used")))
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.calls, c.procs, c.reply = calls, procs, reply

            def settle(timeout: float = 5.0) -> None:
                """Wait until the background turn(s) finished."""
                import time

                end = time.time() + timeout
                while time.time() < end:
                    if not main._CHAT_TASKS and c.get("/healthz").json()["chat_inflight"] == 0:
                        return
                    time.sleep(0.02)
                raise AssertionError("background chat turn never finished")

            c.settle = settle
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_container_cmd_sudo_follows_runtime():
    assert main._container_cmd("docker") == ["sudo", "-n", "docker"]
    assert main._container_cmd("podman") == ["podman"]


def test_podman_send_returns_202_immediately_then_stores_reply(podman):
    podman.reply["delay"] = 0.05  # a slow turn must not hold the POST
    r = podman.post("/api/chat", json={"text": "ping", "client_id": "cid-1"})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["accepted"] is True and body["client_id"] == "cid-1"
    assert body["user"]["client_id"] == "cid-1"
    assert "reply" not in body
    podman.settle()

    assert len(podman.calls) == 1
    cmd = podman.calls[0]
    assert cmd[:2] == ["podman", "exec"]
    assert "experimental-alice" in cmd
    # Mid-turn steering (alice#966): every send shares one conversation.
    assert "ALICE_CLI_CONVERSATION=alice-console" in cmd
    assert "--json" in cmd
    # Privacy: message text never in argv — it goes on stdin, then EOF.
    assert cmd[-2:] == ["-p", "-"]
    assert not any("ping" in a for a in cmd)
    assert podman.procs[0].stdin.data == b"ping"
    assert podman.procs[0].stdin.closed

    msgs = podman.get("/api/chat").json()["messages"]
    assert [m["text"] for m in msgs] == ["ping", "pong"]  # reply stored once (chunk ignored)
    assert msgs[1]["turn_id"] == "t1" and msgs[1]["reply_index"] == 0
    assert [m.get("client_id") for m in msgs if m["from"] == "jason"] == ["cid-1"]
    # A second history read (≈ page reload) returns the same rows, no dupes.
    assert podman.get("/api/chat").json()["messages"] == msgs


def test_podman_retry_with_same_client_id_does_not_resend(podman):
    assert podman.post("/api/chat", json={"text": "ping", "client_id": "cid-r"}).status_code == 202
    podman.settle()
    r = podman.post("/api/chat", json={"text": "ping", "client_id": "cid-r"})
    assert r.status_code == 202 and r.json()["duplicate"] is True
    podman.settle()
    assert len(podman.calls) == 1
    assert [m["text"] for m in podman.get("/api/chat").json()["messages"]] == ["ping", "pong"]


def test_podman_two_replies_in_one_turn_are_two_rows(podman):
    podman.reply["events"] = [
        {"type": "turn_start", "turn_id": "t2"},
        {"type": "reply", "turn_id": "t2", "reply_index": 0, "text": "first"},
        {"type": "chunk", "text": "first"},
        {"type": "reply", "turn_id": "t2", "reply_index": 1, "text": "second"},
        {"type": "chunk", "text": "second"},
        {"type": "done"},
    ]
    podman.post("/api/chat", json={"text": "two please"})
    podman.settle()
    msgs = podman.get("/api/chat").json()["messages"]
    assert [(m["text"], m.get("reply_index")) for m in msgs[1:]] == [("first", 0), ("second", 1)]


def test_podman_old_daemon_chunks_become_one_row(podman):
    podman.reply["events"] = [{"type": "ack"}, {"type": "chunk", "text": "po"},
                              {"type": "chunk", "text": "ng"}, {"type": "done"}]
    podman.post("/api/chat", json={"text": "ping"})
    podman.settle()
    assert [m["text"] for m in podman.get("/api/chat").json()["messages"]] == ["ping", "pong"]


def test_podman_error_and_steered_rows(podman):
    podman.reply["events"] = [{"type": "ack"}, {"type": "error", "message": "boom"}, {"type": "done"}]
    podman.post("/api/chat", json={"text": "a"})
    podman.settle()
    podman.reply["events"] = [{"type": "ack"}, {"type": "steered"}, {"type": "done"}]
    podman.post("/api/chat", json={"text": "b"})
    podman.settle()
    texts = [m["text"] for m in podman.get("/api/chat").json()["messages"] if m["from"] == "alice"]
    # Steered into the running turn: no "Delivered" notice bubble.
    assert texts == ["[alice error: boom]"]


def _hub_rows(q) -> list[dict]:
    out = []
    while not q.empty():
        ev = q.get_nowait()
        if ev.get("type") == "chat.message":
            out.append(ev["row"])
    return out


@pytest.mark.parametrize("ingest", [
    [{"type": "steered"}, {"type": "done"}],               # steer at her next step
    [{"type": "turn_start", "turn_id": "t9"}] + _wire("ok", "t9")[2:],  # became next turn
])
def test_podman_queued_row_flips_in_place_on_ingest(podman, ingest):
    """``queued`` → Jason's own row is marked queued (no Alice notice);
    the daemon's ingest signal clears it on the same row (same client_id)."""
    q = main._CHAT_HUB.subscribe()
    podman.reply["events"] = [{"type": "ack"}, {"type": "queued"}] + ingest
    r = podman.post("/api/chat", json={"text": "also this", "client_id": "cid-q"})
    assert r.status_code == 202
    podman.settle()
    pushed = [x for x in _hub_rows(q) if x.get("client_id") == "cid-q"]
    assert [bool(x.get("queued")) for x in pushed] == [True, False]
    assert len({x["id"] for x in pushed}) == 1
    msgs = podman.get("/api/chat").json()["messages"]
    mine = [m for m in msgs if m.get("client_id") == "cid-q"]
    assert len(mine) == 1 and "queued" not in mine[0]
    assert not any(m.get("variant") == "notice" for m in msgs)
    stored = [json.loads(ln) for ln in main.CHAT_PODMAN_LOG.read_text().splitlines()]
    assert sum(1 for x in stored if x.get("client_id") == "cid-q") == 1
    assert not any(x.get("queued") for x in stored)


def test_podman_queued_survives_reload_until_ingest(podman):
    """While the send waits, GET /api/chat (a reload) still says queued;
    after ``steered`` it doesn't."""
    import time

    podman.reply["events"] = [{"type": "ack"}, {"type": "queued"},
                              {"type": "steered"}, {"type": "done"}]
    podman.reply["delay"] = 0.4  # per wire line: queued at ~0.8 s, steered at ~1.2 s
    podman.post("/api/chat", json={"text": "later", "client_id": "cid-r"})
    seen = False
    end = time.time() + 5
    while time.time() < end and not seen:
        mine = [m for m in podman.get("/api/chat").json()["messages"]
                if m.get("client_id") == "cid-r"]
        seen = bool(mine and mine[0].get("queued") is True)
        time.sleep(0.05)
    assert seen, "queued state never visible to a fresh history fetch"
    podman.settle()
    mine = [m for m in podman.get("/api/chat").json()["messages"] if m.get("client_id") == "cid-r"]
    assert len(mine) == 1 and "queued" not in mine[0]


def test_podman_stale_queued_flag_not_shown_after_restart(podman):
    """A row stored queued by a console that died mid-wait isn't stuck."""
    main.CHAT_PODMAN_LOG.write_text(json.dumps(
        {"id": "r1", "from": "jason", "text": "x", "at": "2026-12-20T00:00:00+00:00",
         "queued": True, "client_id": "c1"}) + "\n" + json.dumps(
        {"id": "r2", "from": "alice", "variant": "notice", "queued": True,
         "text": "↪ Delivered — queued for Alice's running turn. She'll read it after her current step.",
         "at": "2026-12-20T00:00:01+00:00"}) + "\n")
    msgs = podman.get("/api/chat").json()["messages"]
    assert [m["id"] for m in msgs] == ["r1"]
    assert "queued" not in msgs[0]


def test_podman_attachment_path_mapped_into_container(podman):
    r = podman.post(
        "/api/chat",
        data={"text": "see file", "client_id": "cid-2"},
        files=[("attachments", ("a.txt", b"hello", "text/plain"))],
    )
    assert r.status_code == 202, r.text
    podman.settle()
    prompt = podman.procs[0].stdin.data.decode()
    assert "/state/att/" in prompt and "a.txt" in prompt and prompt.startswith("see file")
    # Neither the text nor the attachment path/name leaks into argv.
    argv = " ".join(podman.calls[0])
    assert "see file" not in argv and "/state/att" not in argv and "a.txt" not in argv
    att = r.json()["user"]["attachments"][0]
    assert att["url"].startswith("/api/chat/attachments/")
    got = podman.get(att["url"])
    assert got.status_code == 200 and got.content == b"hello"


def test_podman_attachment_route_rejects_traversal(podman):
    assert podman.get("/api/chat/attachments/..%2Fetc%2Fpasswd").status_code == 404
    assert podman.get("/api/chat/attachments/2026-01-01/x.png").status_code == 404


def test_podman_turn_has_no_timeout():
    # Jason 2026-12-18: chat turns run as long as the daemon needs.
    assert not hasattr(main, "CHAT_PODMAN_TIMEOUT")


def test_podman_slow_turn_is_never_killed_and_reply_lands(podman):
    """A turn far slower than its old budget still lands its reply; the
    client is never killed and the hub reports working + start time."""
    podman.reply["delay"] = 0.05  # per wire line: ~0.5 s for the turn
    r = podman.post("/api/chat", json={"text": "slow"})
    assert r.status_code == 202
    import time as _t

    _t.sleep(0.15)
    snap = main._CHAT_HUB.snapshot()
    assert snap["working"] is True and isinstance(snap.get("since"), float)
    podman.settle()
    assert not podman.procs[0].killed
    last = podman.get("/api/chat").json()["messages"][-1]
    assert last["from"] == "alice" and last["text"] == "pong" and not last.get("error")
    assert last["kind"] == "reply"   # voice modes speak replies, never status posts
    assert main._CHAT_HUB.snapshot()["working"] is False


def test_podman_lost_connection_keeps_partial_and_says_so(podman):
    """alice-client exits without ``done`` (daemon/container died): the
    streamed draft is stored as a partial row and a clear notice follows."""
    hub = main._CHAT_HUB
    q = hub.subscribe()
    podman.reply["events"] = [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": "t9"},
        {"type": "draft", "turn_id": "t9", "reply_index": 0, "text": "Half a rep", "source": "send_message"},
        {"type": "draft", "turn_id": "t9", "reply_index": 0, "text": "Half a reply", "source": "send_message"},
    ]
    podman.reply["rc"] = 1
    podman.post("/api/chat", json={"text": "x"})
    podman.settle()
    rows = [m for m in podman.get("/api/chat").json()["messages"] if m["from"] == "alice"]
    assert rows[-2]["text"] == "Half a reply" and rows[-2]["partial"] is True
    assert (rows[-2]["turn_id"], rows[-2]["reply_index"]) == ("t9", 0)
    assert "connection to Alice lost" in rows[-1]["text"] and rows[-1]["error"] is True
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    # Nothing ever cancels the draft; the partial row supersedes it, then the turn ends "lost".
    assert not any(e["type"] == "chat.draft_cancel" for e in evs)
    end = evs[-1]
    assert end["type"] == "chat.turn" and end["phase"] == "end" and end["outcome"] == "lost"


def test_podman_error_keeps_partial_reply(podman):
    podman.reply["events"] = [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": "t8"},
        {"type": "draft", "turn_id": "t8", "reply_index": 0, "text": "Streamed so far", "source": "send_message"},
        {"type": "error", "message": "TimeoutError: kernel"},
        {"type": "done"},
    ]
    podman.post("/api/chat", json={"text": "x"})
    podman.settle()
    texts = [m["text"] for m in podman.get("/api/chat").json()["messages"] if m["from"] == "alice"]
    assert texts[-2:] == ["Streamed so far", "[alice error: TimeoutError: kernel]"]


def test_podman_activity_is_metadata_only(podman):
    hub = main._CHAT_HUB
    q = hub.subscribe()
    podman.reply["events"] = [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": "t7"},
        {"type": "activity", "turn_id": "t7", "state": "thinking"},
        {"type": "thinking_start"},
        {"type": "thinking_chunk", "text": "secret chain of thought"},
        {"type": "activity", "turn_id": "t7", "state": "bogus"},
        {"type": "activity", "turn_id": "t7", "state": "writing"},
        {"type": "reply", "turn_id": "t7", "reply_index": 0, "text": "ok"},
        {"type": "done"},
    ]
    podman.post("/api/chat", json={"text": "x"})
    podman.settle()
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    acts = [e for e in evs if e["type"] == "chat.activity"]
    assert [a["state"] for a in acts] == ["thinking", "writing"]
    assert all(set(a) == {"type", "turn_id", "state"} for a in acts)
    assert "secret chain of thought" not in json.dumps(evs)


def test_podman_inflight_counts_background_turn(podman):
    podman.reply["delay"] = 0.2
    podman.post("/api/chat", json={"text": "slow"})
    assert podman.get("/healthz").json()["chat_inflight"] == 1
    # rewind/edit is refused while the turn runs
    assert podman.post("/api/chat/mutate", json={"action": "delete", "target": {}}).status_code == 409
    podman.settle()


def test_hub_relays_metadata_only_events(podman):
    hub = main._CHAT_HUB
    q = hub.subscribe()
    podman.post("/api/chat", json={"text": "ping"})
    podman.settle()
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    types = [e["type"] for e in evs]
    assert types[0] == "chat.turn" and types[-1] == "chat.turn"
    assert "chat.step" in types and "chat.draft" in types and "chat.message" in types
    blob = json.dumps(evs)
    # Tool inputs and reasoning never leave the console.
    assert "/secret/path" not in blob and "private reasoning" not in blob
    step = next(e for e in evs if e["type"] == "chat.step")
    assert set(step) == {"type", "turn_id", "tool", "phase"} and step["tool"] == "Read"
    drafts = [e["text"] for e in evs if e["type"] == "chat.draft"]
    assert drafts == ["po", "pong"]
    # Drafts cleared once the turn ends.
    assert hub.snapshot()["drafts"] == [] and hub.snapshot()["working"] is False


def test_hub_snapshot_working_state_survives_reload():
    hub = main._ChatHub()
    hub.begin_run("r1", 100.0)
    snap = hub.snapshot()
    assert snap["working"] is True and snap["since"] == 100.0  # queued, no turn yet
    hub.publish({"type": "chat.turn", "turn_id": "t", "phase": "start", "since": 101.0})
    hub.publish({"type": "chat.activity", "turn_id": "t", "state": "thinking"})
    assert hub.snapshot()["activity"] == "thinking"
    hub.publish({"type": "chat.step", "turn_id": "t", "tool": "Read", "phase": "start"})
    snap = hub.snapshot()
    assert snap["step"] == "Read" and "activity" not in snap
    hub.publish({"type": "chat.turn", "turn_id": "t", "phase": "end", "outcome": "done"})
    hub.end_run("r1")
    assert hub.snapshot() == {"type": "snapshot", "drafts": [], "working": False}


def test_hub_snapshot_carries_open_drafts():
    hub = main._ChatHub()
    hub.publish({"type": "chat.turn", "turn_id": "t", "phase": "start"})
    hub.publish({"type": "chat.draft", "turn_id": "t", "reply_index": 0, "text": "Hel"})
    snap = hub.snapshot()
    assert snap["working"] is True and [d["text"] for d in snap["drafts"]] == ["Hel"]
    hub.publish({"type": "chat.message", "row": {"turn_id": "t", "reply_index": 0}})
    assert hub.snapshot()["drafts"] == []


def test_podman_stream_starts_with_snapshot(podman):
    # Speaks ASGI directly, and hangs up after the first frame like a browser
    # closing the page. The stream never ends by itself, and TestClient before
    # Starlette 1.0 (uv.lock has 0.52) returns a response only once it has ended.
    sent: list[dict] = []

    async def read_first_frame() -> None:
        got_frame = asyncio.Event()
        asked = False

        async def receive() -> dict:
            nonlocal asked
            if not asked:
                asked = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await got_frame.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            sent.append(message)
            if message.get("body"):
                got_frame.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
            "scheme": "http", "path": "/api/chat/stream", "raw_path": b"/api/chat/stream",
            "query_string": b"", "root_path": "", "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000), "server": ("testserver", 80),
        }
        await asyncio.wait_for(main.app(scope, receive, send), timeout=10)

    podman.portal.call(read_first_frame)
    assert sent[0]["status"] == 200
    first = next(m["body"] for m in sent if m.get("body")).decode()
    snap = json.loads(first.splitlines()[0].removeprefix("data: "))
    assert snap["type"] == "snapshot" and snap["drafts"] == []
    assert not main._CHAT_HUB._subs  # hanging up unsubscribes


def test_statussite_send_forwards_once_and_stores_nothing_locally(monkeypatch, tmp_path):
    posts: list[dict] = []

    class FakeClient:
        async def post(self, path, json=None, **kw):
            posts.append(json)
            r = MagicMock()
            r.content, r.status_code = b'{"ok":true}', 200
            return r

    log = tmp_path / "chat-podman.jsonl"
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", log)
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: b"k")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/chat", json={"text": "ping", "client_id": "cid-9"})
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert r.status_code == 200
    assert len(posts) == 1 and posts[0]["client_id"] == "cid-9"
    assert not log.exists()


def test_healthz_reports_inflight_only_config_behind_session():
    with TestClient(main.app) as c:
        h = c.get("/healthz").json()
        # Unauthenticated: liveness + the deploy idle-wait counter, no config.
        assert h == {"ok": True, "chat_inflight": 0}
        main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
        try:
            me = c.get("/api/me").json()
        finally:
            main.app.dependency_overrides.pop(main.require_session, None)
    assert me["chat_mode"] == main.CHAT_MODE and me["instance"] == main.ALICE_CONSOLE_INSTANCE


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("", [8033]),
        ('[{"name":"a","port":9001,"service":"x.service","host":"10.0.0.5"}]', [9001]),
        ("not json", [8033]),
        ('[{"name":"a","port":"9001","service":"x"}]', [8033]),
    ],
)
def test_llama_servers_config(raw, expect):
    servers = main._load_llama_servers(raw)
    assert [s["port"] for s in servers] == expect


def test_hostinfo_url_follows_llama_host():
    gpu, host = main._resolve_hostinfo_urls({"host": "10.0.0.5", "port": 1})
    assert gpu == "http://10.0.0.5:9621/api/v1/gpu"
    assert host == "http://10.0.0.5:9621/api/v1/host"
    assert main._resolve_hostinfo_urls({"port": 1})[0].startswith("http://127.0.0.1:9621/")


def test_podman_secret_message_never_in_argv(podman):
    """Regression for the Dec 18 privacy bug: ``ps -o args`` / /proc cmdline
    showed chat text for the whole turn. Multi-line + unicode text must
    arrive byte-exact on stdin and nowhere in argv."""
    secret = "SECRET-7f3a line one\nline two — ünïcode"
    assert podman.post("/api/chat", json={"text": secret}).status_code == 202
    podman.settle()
    argv = podman.calls[0]
    assert all("SECRET-7f3a" not in a and "line two" not in a for a in argv)
    assert podman.procs[0].stdin.data.decode("utf-8") == secret
    assert podman.procs[0].stdin.closed


def test_podman_client_cmd_has_no_prompt_param():
    import inspect

    assert not inspect.signature(main._podman_client_cmd).parameters
    assert main._podman_client_cmd()[-3:] == ["--json", "-p", "-"]


# ── Edit on a queued message: /api/chat/cancel-queued ──────────────────


def _wait_queued(c, cid: str, timeout: float = 5.0) -> dict:
    import time

    end = time.time() + timeout
    while time.time() < end:
        mine = [m for m in c.get("/api/chat").json()["messages"] if m.get("client_id") == cid]
        if mine and mine[0].get("queued") is True:
            return mine[0]
        time.sleep(0.03)
    raise AssertionError("send never showed as queued")


def test_podman_cancel_queued_retracts_and_drops_row(podman, monkeypatch):
    """Edit on a queued bubble: the daemon takes the exact prompt back, the
    row leaves the log, no reply / "empty response" row follows — and it
    works while a send is in flight (a queued message was never delivered)."""
    daemon_calls: list[dict] = []
    monkeypatch.setattr(main, "_daemon_context_call",
                        lambda p: (daemon_calls.append(p), (200, {"ok": True, "retracted": True}))[1])
    q = main._CHAT_HUB.subscribe()
    podman.reply["events"] = [{"type": "ack"}, {"type": "queued"},
                              {"type": "retracted"}, {"type": "done"}]
    podman.reply["delay"] = 0.5
    podman.post("/api/chat", json={"text": "typo here", "client_id": "cid-e"})
    row = _wait_queued(podman, "cid-e")
    assert podman.get("/healthz").json()["chat_inflight"] > 0
    r = podman.post("/api/chat/cancel-queued", json={"target": {"id": row["id"], "client_id": "cid-e"}})
    assert r.status_code == 200, r.text
    assert r.json()["cancelled"] and r.json()["row"]["text"] == "typo here"
    (call,) = daemon_calls
    assert call["action"] == "retract_queued"
    assert call["text"] == podman.procs[-1].stdin.data.decode()
    podman.settle()
    stored = [json.loads(ln) for ln in main.CHAT_PODMAN_LOG.read_text().splitlines()]
    assert not any(x.get("client_id") == "cid-e" for x in stored)
    assert not any(x.get("from") == "alice" for x in stored), stored
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    assert any(e.get("type") == "chat.removed" and e.get("client_id") == "cid-e" for e in evs)


def test_podman_cancel_queued_delivered_race_is_409(podman, monkeypatch):
    """The daemon delivered it just as Edit was tapped: clean 409, row kept."""
    monkeypatch.setattr(main, "_daemon_context_call",
                        lambda p: (409, {"error": "already delivered to Alice", "delivered": True}))
    podman.reply["events"] = [{"type": "ack"}, {"type": "queued"},
                              {"type": "steered"}, {"type": "done"}]
    podman.reply["delay"] = 0.5
    podman.post("/api/chat", json={"text": "hello", "client_id": "cid-d"})
    row = _wait_queued(podman, "cid-d")
    r = podman.post("/api/chat/cancel-queued", json={"target": {"id": row["id"]}})
    assert r.status_code == 409 and r.json()["delivered"] is True
    podman.settle()
    stored = [json.loads(ln) for ln in main.CHAT_PODMAN_LOG.read_text().splitlines()]
    assert sum(1 for x in stored if x.get("client_id") == "cid-d") == 1


def test_podman_cancel_not_queued_is_409_without_daemon_call(podman, monkeypatch):
    monkeypatch.setattr(main, "_daemon_context_call",
                        lambda p: (_ for _ in ()).throw(AssertionError("daemon called")))
    main.CHAT_PODMAN_LOG.write_text(json.dumps(
        {"id": "r1", "from": "jason", "text": "x", "at": "2026-12-21T00:00:00+00:00",
         "client_id": "c1"}) + "\n")
    r = podman.post("/api/chat/cancel-queued", json={"target": {"id": "r1"}})
    assert r.status_code == 409 and r.json()["delivered"]


def test_podman_cancel_only_own_rows(podman, monkeypatch):
    monkeypatch.setattr(main, "_daemon_context_call",
                        lambda p: (_ for _ in ()).throw(AssertionError("daemon called")))
    main.CHAT_PODMAN_LOG.write_text(json.dumps(
        {"id": "a1", "from": "alice", "text": "x", "at": "2026-12-21T00:00:00+00:00"}) + "\n")
    assert podman.post("/api/chat/cancel-queued", json={"target": {"id": "a1"}}).status_code == 403
    assert podman.post("/api/chat/cancel-queued", json={"target": {"id": "nope"}}).status_code == 404
    assert podman.post("/api/chat/cancel-queued", json={"target": "x"}).status_code == 400
    assert len(main.CHAT_PODMAN_LOG.read_text().splitlines()) == 1


def test_cancel_queued_requires_session():
    with TestClient(main.app) as c:
        r = c.post("/api/chat/cancel-queued", json={"target": {"id": "x"}})
    assert r.status_code in (401, 403, 307, 303)


@pytest.mark.parametrize("code,body,want", [
    (200, {"ok": True, "cancelled": True, "row": {"id": "j1"}}, 200),
    (409, {"error": "already delivered to Alice"}, 409),
    (403, {"error": "only your own messages can be taken back"}, 403),
])
def test_statussite_cancel_queued_forwards_with_key(monkeypatch, code, body, want):
    posts: list[tuple[str, dict]] = []

    class FakeClient:
        async def post(self, path, json=None, **kw):
            posts.append((path, json))
            r = MagicMock()
            r.status_code = code
            r.json = lambda: body
            return r

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/chat/cancel-queued",
                       json={"target": {"id": "j1", "client_id": "c1", "at": "2026"}})
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert r.status_code == want
    (path, sent), = posts
    assert path == "/api/chat/cancel-queued" and sent["key"] == "k"
    assert sent["target"] == {"id": "j1", "client_id": "c1", "at": "2026"}
    if want == 409:
        assert r.json()["delivered"] is True
    if want == 200:
        assert r.json()["row"] == {"id": "j1"}


# ── Reactions: /api/chat/react ─────────────────────────────────────────


@pytest.mark.parametrize("code,body", [
    (200, {"ok": True, "reactions": {"👍": [{"from": "jason", "at": "t"}]}}),
    (404, {"error": "no such message"}),
])
def test_statussite_react_forwards_with_key(monkeypatch, code, body):
    client = MagicMock()
    client.post = AsyncMock(return_value=MagicMock(status_code=code, json=lambda: body))
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=client))
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/chat/react", json={"at": "2026", "emoji": "👍", "action": "add", "key": "x", "thread": "y"})
            assert c.post("/api/chat/react", json=[]).status_code == 400
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    client.post.assert_awaited_once_with(
        "/api/chat/react", json={"key": "k", "at": "2026", "emoji": "👍", "action": "add"})
    assert r.status_code == code
    if code == 200:
        assert r.json() == body


def test_podman_has_no_reactions(podman):
    assert podman.post("/api/chat/react", json={"at": "2026", "emoji": "👍"}).status_code == 501


# ── Send now on a queued message: /api/chat/send-now ───────────────────


@pytest.mark.parametrize("code,body,want", [
    (200, {"ok": True, "requested": True}, 202),
    (409, {"error": "already delivered"}, 409),
    (403, {"error": "only your own messages can be sent now"}, 403),
])
def test_statussite_send_now_forwards_with_key(monkeypatch, code, body, want):
    posts: list[tuple[str, dict]] = []

    class FakeClient:
        async def post(self, path, json=None, **kw):
            posts.append((path, json))
            r = MagicMock()
            r.status_code = code
            r.json = lambda: body
            return r

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=FakeClient()))
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/chat/send-now",
                       json={"target": {"id": "j1", "client_id": "c1", "at": "2026"}})
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert r.status_code == want
    (path, sent), = posts
    assert path == "/api/chat/send-now" and sent["key"] == "k"
    assert sent["target"] == {"id": "j1", "client_id": "c1", "at": "2026"}
    if want == 409:
        assert r.json()["delivered"] is True


def test_podman_send_now_on_queued_row_is_already_mid_turn(podman, monkeypatch):
    """podman-exec: a queued row was already diverted into the running turn
    (mid-turn inbox) — Send now acknowledges without a daemon call."""
    monkeypatch.setattr(main, "_daemon_context_call",
                        lambda p: (_ for _ in ()).throw(AssertionError("daemon called")))
    podman.reply["events"] = [{"type": "ack"}, {"type": "queued"},
                              {"type": "steered"}, {"type": "done"}]
    podman.reply["delay"] = 0.5
    podman.post("/api/chat", json={"text": "bible", "client_id": "cid-n"})
    row = _wait_queued(podman, "cid-n")
    r = podman.post("/api/chat/send-now", json={"target": {"id": row["id"]}})
    assert r.status_code == 202 and r.json()["already"] == "mid-turn"
    podman.settle()


def test_podman_send_now_not_queued_is_409(podman):
    main.CHAT_PODMAN_LOG.write_text(json.dumps(
        {"id": "r1", "from": "jason", "text": "x", "at": "2026-12-21T00:00:00+00:00"}) + "\n")
    r = podman.post("/api/chat/send-now", json={"target": {"id": "r1"}})
    assert r.status_code == 409 and r.json()["delivered"]
    assert podman.post("/api/chat/send-now", json={"target": {"id": "nope"}}).status_code == 404


def test_send_now_requires_session():
    with TestClient(main.app) as c:
        r = c.post("/api/chat/send-now", json={"target": {"id": "x"}})
    assert r.status_code in (401, 403, 307, 303)
