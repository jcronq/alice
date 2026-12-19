"""alice-console: owner-only thinking + tool-call trace relay (podman-exec).

ALICE_CONSOLE_CHAT_TRACE gates everything: off (the default), the console
neither asks the daemon for a trace nor relays/stores one — the #976
"thinking and tool inputs never leave the console" rule holds. On, the
daemon's redacted ``trace`` steps are relayed live as ``chat.trace``,
the turn's trace is stored in a sidecar (never the chat log) and merged
into history before the turn's first reply. Fakes only.
"""
from __future__ import annotations

import json

import pytest

from tests.test_alice_console_chat_backends import main, podman  # noqa: F401  (fixture)


def _trace_wire(turn_id: str = "t1") -> list[dict]:
    return [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": turn_id},
        {"type": "thinking_chunk", "text": "lifecycle reasoning"},
        {"type": "trace", "turn_id": turn_id,
         "step": {"id": "s1", "kind": "thinking", "state": "running", "started": 100.0, "text": "Let me"}},
        {"type": "trace", "turn_id": turn_id,
         "step": {"id": "s1", "kind": "thinking", "state": "done", "started": 100.0, "ended": 104.0,
                  "text": "Let me look."}},
        {"type": "trace", "turn_id": turn_id,
         "step": {"id": "tc:x", "kind": "tool", "state": "running", "started": 104.0, "name": "Read",
                  "input": '{"file_path": "/etc/hosts"}', "evil": "<script>"}},
        {"type": "trace", "turn_id": turn_id,
         "step": {"id": "tc:x", "kind": "tool", "state": "done", "started": 104.0, "ended": 105.0,
                  "name": "Read", "input": '{"file_path": "/etc/hosts"}', "result": "y" * 9000}},
        {"type": "trace", "turn_id": turn_id, "step": {"id": "bad", "kind": "nope"}},
        {"type": "reply", "turn_id": turn_id, "reply_index": 0, "text": "done"},
        {"type": "done"},
    ]


def _drain(q) -> list[dict]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


@pytest.fixture
def traced(podman, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(main, "CHAT_TRACE", True)
    monkeypatch.setattr(main, "CHAT_TRACE_LOG", tmp_path / "chat-podman.trace.jsonl")
    podman.reply["events"] = _trace_wire()
    return podman


def test_trace_off_by_default_drops_everything(podman, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(main, "CHAT_TRACE_LOG", tmp_path / "chat-podman.trace.jsonl")
    assert main.CHAT_TRACE is False  # default: no env var in tests
    podman.reply["events"] = _trace_wire()
    q = main._CHAT_HUB.subscribe()
    podman.post("/api/chat", json={"text": "x"})
    podman.settle()
    evs = _drain(q)
    assert "ALICE_CLI_TRACE=1" not in podman.calls[0]
    assert not [e for e in evs if e["type"] == "chat.trace"]
    blob = json.dumps(evs) + json.dumps(podman.get("/api/chat").json())
    assert "Let me" not in blob and "/etc/hosts" not in blob and "lifecycle reasoning" not in blob
    assert not (tmp_path / "chat-podman.trace.jsonl").exists()


def test_trace_on_asks_daemon_and_relays_clean_steps(traced):
    q = main._CHAT_HUB.subscribe()
    traced.post("/api/chat", json={"text": "x"})
    traced.settle()
    cmd = traced.calls[0]
    i = cmd.index("ALICE_CLI_TRACE=1")
    assert cmd[i - 1] == "-e" and cmd.index("experimental-alice") > i
    evs = _drain(q)
    steps = [e["step"] for e in evs if e["type"] == "chat.trace"]
    assert [s["id"] for s in steps] == ["s1", "s1", "tc:x", "tc:x"]
    assert all("evil" not in s for s in steps)
    assert len(steps[-1]["result"]) < 2100 and steps[-1]["result"].endswith("[truncated]")
    # Lifecycle thinking_chunk is still never relayed.
    assert "lifecycle reasoning" not in json.dumps(evs)
    # The final trace row replaces the live block, before the turn ends.
    types = [e["type"] for e in evs]
    final = [e for e in evs if e["type"] == "chat.message" and e["row"].get("variant") == "trace"]
    assert len(final) == 1 and types.index("chat.message") < len(types) - 1
    row = final[0]["row"]
    assert row["id"] == "trace:t1" and row["turn_id"] == "t1" and row["outcome"] == "done"
    assert [s["id"] for s in row["steps"]] == ["s1", "tc:x"]
    assert row["steps"][0]["text"] == "Let me look."
    assert main._CHAT_HUB.snapshot().get("traces") is None


def test_trace_persists_in_sidecar_and_merges_into_history(traced, tmp_path):
    traced.post("/api/chat", json={"text": "x"})
    traced.settle()
    log_rows = [json.loads(line) for line in (tmp_path / "chat-podman.jsonl").read_text().splitlines()]
    assert not [r for r in log_rows if r.get("variant") == "trace"], "trace must not enter the chat log"
    msgs = traced.get("/api/chat").json()["messages"]
    kinds = [(m.get("from"), m.get("variant")) for m in msgs]
    assert kinds == [("jason", None), ("alice", "trace"), ("alice", None)]
    assert msgs[1]["steps"][1]["name"] == "Read"


def test_trace_of_rewound_turn_is_not_shown(traced, tmp_path):
    traced.post("/api/chat", json={"text": "x"})
    traced.settle()
    log = tmp_path / "chat-podman.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    log.write_text(json.dumps(rows[0]) + "\n")  # reply row gone (rewind)
    msgs = traced.get("/api/chat").json()["messages"]
    assert [m.get("variant") for m in msgs] == [None]


def test_live_trace_survives_reload_via_snapshot():
    hub = main._ChatHub()
    hub.publish({"type": "chat.turn", "turn_id": "t9", "phase": "start", "since": 1.0})
    hub.publish({"type": "chat.trace", "turn_id": "t9",
                 "step": {"id": "s1", "kind": "thinking", "state": "running", "text": "hm"}})
    hub.publish({"type": "chat.trace", "turn_id": "t9",
                 "step": {"id": "s1", "kind": "thinking", "state": "running", "text": "hmm"}})
    snap = hub.snapshot()
    (tr,) = snap["traces"]
    assert tr["id"] == "trace:t9" and tr["variant"] == "trace"
    assert [s["text"] for s in tr["steps"]] == ["hmm"]
    hub.publish({"type": "chat.turn", "turn_id": "t9", "phase": "end", "outcome": "done"})
    assert "traces" not in hub.snapshot()


def test_trace_steps_capped_per_turn(monkeypatch):
    monkeypatch.setattr(main, "CHAT_TRACE_MAX_STEPS", 3)
    hub = main._ChatHub()
    for i in range(10):
        hub.publish({"type": "chat.trace", "turn_id": "t", "step": {"id": f"s{i}", "kind": "tool"}})
    steps = hub.snapshot()["traces"][0]["steps"]
    assert [s["id"] for s in steps] == ["s7", "s8", "s9"]  # newest kept
    hub.publish({"type": "chat.trace", "turn_id": "t", "step": {"id": "s8", "kind": "tool", "state": "done"}})
    assert [s["id"] for s in hub.snapshot()["traces"][0]["steps"]] == ["s7", "s8", "s9"]


def test_trace_sidecar_is_pruned(traced, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "CHAT_TRACE_KEEP", 5)
    for i in range(12):
        main._trace_append({"turn_id": f"t{i}", "steps": []})
    lines = (tmp_path / "chat-podman.trace.jsonl").read_text().splitlines()
    assert len(lines) <= 6 and json.loads(lines[-1])["turn_id"] == "t11"


def test_lost_turn_marks_running_tools_interrupted(traced):
    traced.reply["events"] = [
        {"type": "ack"},
        {"type": "turn_start", "turn_id": "t2"},
        {"type": "trace", "turn_id": "t2",
         "step": {"id": "tc:y", "kind": "tool", "state": "running", "started": 1.0, "name": "Bash",
                  "input": "sleep 999"}},
    ]
    traced.post("/api/chat", json={"text": "x"})
    traced.settle()
    msgs = traced.get("/api/chat").json()["messages"]
    tr = next(m for m in msgs if m.get("variant") == "trace")
    assert tr["outcome"] == "lost" and tr["steps"][0]["state"] == "interrupted"
    assert msgs.index(tr) < next(i for i, m in enumerate(msgs) if m.get("lost"))


def test_healthz_reports_trace_flag(traced):
    assert traced.get("/healthz").json()["chat_trace"] is True
