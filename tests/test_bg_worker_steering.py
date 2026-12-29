"""Steerable in-process background workers.

Covers:
* :mod:`alice_speaking.internal.bg_inbox` write / read semantics
  (atomic, ordered, exactly-once, finished/unknown handles).
* Injection into a running sub-kernel: a message posted mid-run shows up
  in the next PostToolUse ``additionalContext`` exactly once (fake
  kernel — no real Claude runs).
* ``steer_worker`` / ``list_workers`` (daemon backing + MCP tool shape)
  for running, unknown and finished handles.
* Dispatch-log row shape (``steerable: true``, ``steer_kind: inbox``).
* Orphan-reaper interaction (live inbox workers are not reaped; dead
  ones still are).
* Pi sub-kernels get a PiSteerInbox fed by steer_worker.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
import types

import pytest

from alice_speaking import daemon as daemon_module
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.internal import steerable_dispatch as sd
from alice_speaking.internal.bg_inbox import BgInboxStore, format_steer_block
from alice_speaking.tools import workers as workers_tools
from core.kernel.types import KernelResult
from hooks import orphan_reaper as reaper


# ---------------------------------------------------------------------------
# bg_inbox store semantics


def test_post_then_drain_ordered_and_exactly_once(tmp_path):
    store = BgInboxStore(tmp_path)
    store.open("bg-aaa", description="d", principal="Jason")
    for i in range(5):
        assert store.post("bg-aaa", f"msg {i}")["ok"]
    assert store.pending_count("bg-aaa") == 5
    drained = store.drain("bg-aaa")
    assert [m["text"] for m in drained] == [f"msg {i}" for i in range(5)]
    # Consumed exactly once.
    assert store.drain("bg-aaa") == []
    assert store.pending_count("bg-aaa") == 0
    assert store.meta("bg-aaa")["delivered"] == 5


def test_writes_are_atomic_no_tmp_left(tmp_path):
    store = BgInboxStore(tmp_path)
    store.open("bg-aaa")
    store.post("bg-aaa", "hello")
    msg_dir = tmp_path / "bg-aaa" / "msg"
    names = [p.name for p in msg_dir.iterdir()]
    assert len(names) == 1 and names[0].endswith(".json")
    assert not any(".tmp" in n for n in os.listdir(tmp_path / "bg-aaa"))


def test_concurrent_claim_only_one_drainer_wins(tmp_path):
    store = BgInboxStore(tmp_path)
    store.open("bg-aaa")
    store.post("bg-aaa", "only once")
    # Simulate a racing drainer that claims the file first.
    msg = next((tmp_path / "bg-aaa" / "msg").glob("*.json"))
    other = BgInboxStore(tmp_path)
    first = other.drain("bg-aaa")
    assert [m["text"] for m in first] == ["only once"]
    assert not msg.exists()
    assert store.drain("bg-aaa") == []


def test_post_unknown_and_finished_handles(tmp_path):
    store = BgInboxStore(tmp_path)
    res = store.post("bg-nope", "x")
    assert res == {"ok": False, "error": "unknown worker handle 'bg-nope'"}
    store.open("bg-aaa")
    store.close("bg-aaa")
    res = store.post("bg-aaa", "x")
    assert not res["ok"] and "already finished" in res["error"]
    assert store.post("../etc", "x")["ok"] is False
    store.open("bg-bbb")
    assert store.post("bg-bbb", "   ")["error"] == "empty message"


def test_close_returns_undelivered(tmp_path):
    store = BgInboxStore(tmp_path)
    store.open("bg-aaa")
    store.post("bg-aaa", "late")
    left = store.close("bg-aaa")
    assert [m["text"] for m in left] == ["late"]
    assert store.status("bg-aaa") == "finished"
    assert store.list_running() == []


def test_startup_sweep_marks_foreign_running_lost(tmp_path):
    store = BgInboxStore(tmp_path)
    store.open("bg-mine")
    store.open("bg-old")
    meta = store.meta("bg-old")
    meta["pid"] = -1
    (tmp_path / "bg-old" / "meta.json").write_text(json.dumps(meta))
    assert store.mark_foreign_running_lost() == 1
    assert store.status("bg-old") == "lost"
    assert store.status("bg-mine") == "running"
    assert "already lost" in store.post("bg-old", "x")["error"]


def test_format_steer_block_framing():
    one = format_steer_block(["use the v2 API"], principal="Jason")
    assert one.startswith(
        "--- Steering from Speaking (on behalf of Jason) — adjust your plan accordingly ---"
    )
    assert "use the v2 API" in one
    many = format_steer_block(["a", "b"], principal="?")
    assert "2 steering messages from Speaking (on behalf of the user)" in many


# ---------------------------------------------------------------------------
# Daemon fixtures — a bare SpeakingDaemon with only the dispatch state


class _Events:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []

    def emit(self, name: str, **kw) -> None:
        self.rows.append((name, kw))

    def names(self) -> list[str]:
        return [n for n, _ in self.rows]


class _FakeClaudeKernel:
    """Calls the PostToolUse hooks between simulated tool calls.

    Waits on ``gate`` after the first tool call so the test can post a
    steer message mid-run; records every ``additionalContext`` seen.
    """

    def __init__(self, gate: asyncio.Event, tool_calls: int = 4) -> None:
        self.gate = gate
        self.tool_calls = tool_calls
        self.contexts: list[str | None] = []
        self.spec = None
        self.started = asyncio.Event()

    async def run(self, prompt, spec, handlers=None):
        self.spec = spec
        hooks = [h for m in (spec.hooks or {}).get("PostToolUse", []) for h in m.hooks]
        for i in range(self.tool_calls):
            for hook in hooks:
                out = await hook({"tool_name": "Bash"}, f"tu{i}", None)
                ctx = (out.get("hookSpecificOutput") or {}).get("additionalContext")
                self.contexts.append(ctx)
            if i == 0:
                self.started.set()
                await self.gate.wait()
        return KernelResult(
            text="done", session_id=None, usage=None, duration_ms=1,
            cost_usd=None, is_error=False, num_turns=1,
        )


class _FakePiKernel(_FakeClaudeKernel):
    def __init__(self, gate):
        super().__init__(gate)
        self.steer = None

    def attach_steer(self, inbox):
        self.steer = inbox


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "DISPATCH_LOG", tmp_path / "dispatch.jsonl")
    monkeypatch.setattr(daemon_module, "SUBAGENT_STOP_LOG", str(tmp_path / "stop.jsonl"))
    monkeypatch.setattr(
        daemon_module.auto_fix_module, "record_auto_fix_inflight", lambda *a, **k: None
    )
    monkeypatch.setattr(
        daemon_module.auto_fix_module, "record_auto_fix_task_intake", lambda *a, **k: None
    )
    monkeypatch.setattr(
        daemon_module.worker_markers_module, "write_dispatch_marker", lambda *a, **k: None
    )
    monkeypatch.setattr(
        daemon_module.stage_run_client_module, "infer_item_slug", lambda *a, **k: None
    )
    d = SpeakingDaemon.__new__(SpeakingDaemon)
    d.cfg = types.SimpleNamespace(
        mind_dir=None, speaking={}, work_dir=tmp_path, state_dir=tmp_path / "state"
    )
    d.events = _Events()
    d.turn_runner = types.SimpleNamespace(
        _backend=types.SimpleNamespace(backend="subscription", harness=""),
        _model="fake-model",
        _skills_cwd=tmp_path,
        _mind_dir=None,
    )
    d._current_reply_channel = None
    d._current_principal_display_name = "Jason"
    d._subagent_tasks = {}
    d._bg_inbox = BgInboxStore(tmp_path / "state" / "bg-inbox")
    d._subagent_meta = {}
    d._bg_pi_steers = {}
    return d


def _install_kernel(monkeypatch, kernel):
    monkeypatch.setattr(daemon_module, "make_kernel", lambda *a, **k: kernel)


def _read_jsonl(path: pathlib.Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


# ---------------------------------------------------------------------------
# Injection into a running sub-kernel


def test_mid_run_steer_injected_exactly_once(daemon, monkeypatch, tmp_path):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakeClaudeKernel(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("fix the thing", "do the work")
        await kernel.started.wait()
        res = await daemon._steer_worker(handle, "only touch file A")
        assert res["ok"], res
        gate.set()
        await daemon._subagent_tasks[handle]
        return handle, kernel, daemon._queue.get_nowait()

    handle, kernel, completion = asyncio.run(go())
    injected = [c for c in kernel.contexts if c]
    assert len(injected) == 1
    assert "Steering from Speaking (on behalf of Jason)" in injected[0]
    assert "only touch file A" in injected[0]
    # Injected after the tool call following the post (index 1), not before.
    assert kernel.contexts[0] is None and kernel.contexts[1] == injected[0]
    assert completion.handle == handle
    assert completion.result_text == "done"  # nothing undelivered
    assert "bg_steer_injected" in daemon.events.names()
    # Finished → steer now errors, inbox closed.
    assert daemon._bg_inbox.status(handle) == "finished"
    assert handle not in daemon._subagent_meta


def test_steer_after_last_tool_call_reported_undelivered(daemon, monkeypatch):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()

        class _OneCall(_FakeClaudeKernel):
            async def run(self, prompt, spec, handlers=None):
                self.started.set()
                await self.gate.wait()  # no tool calls after the post
                return KernelResult(
                    text="report", session_id=None, usage=None, duration_ms=1,
                    cost_usd=None, is_error=False, num_turns=1,
                )

        kernel = _OneCall(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("d", "p")
        await kernel.started.wait()
        assert (await daemon._steer_worker(handle, "too late"))["ok"]
        gate.set()
        await daemon._subagent_tasks[handle]
        return daemon._queue.get_nowait()

    completion = asyncio.run(go())
    assert completion.result_text.startswith("[steering] 1 steer message(s)")
    assert "too late" in completion.result_text
    assert completion.result_text.endswith("report")
    assert "bg_steer_undelivered" in daemon.events.names()


def test_steer_unknown_and_finished_handles(daemon, monkeypatch):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        gate.set()
        kernel = _FakeClaudeKernel(gate, tool_calls=1)
        _install_kernel(monkeypatch, kernel)
        unknown = await daemon._steer_worker("bg-000000000000", "x")
        handle = await daemon._dispatch_subagent("d", "p")
        await daemon._subagent_tasks[handle]
        finished = await daemon._steer_worker(handle, "x")
        empty = await daemon._steer_worker(handle, "  ")
        return unknown, finished, empty

    unknown, finished, empty = asyncio.run(go())
    assert not unknown["ok"] and "unknown worker handle" in unknown["error"]
    assert not finished["ok"] and "already finished" in finished["error"]
    assert empty == {"ok": False, "error": "empty message"}


def test_list_workers_reports_running(daemon, monkeypatch):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakeClaudeKernel(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("refactor X", "p")
        await kernel.started.wait()
        await daemon._steer_worker(handle, "queued")
        running = daemon._list_workers()
        gate.set()
        await daemon._subagent_tasks[handle]
        return handle, running, daemon._list_workers()

    handle, running, after = asyncio.run(go())
    assert len(running) == 1
    row = running[0]
    assert row["handle"] == handle
    assert row["description"] == "refactor X"
    assert row["steerable"] is True
    assert row["pending_steers"] == 1
    assert isinstance(row["age_seconds"], int)
    assert after == []


def test_dispatch_log_row_shape(daemon, monkeypatch, tmp_path):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        gate.set()
        kernel = _FakeClaudeKernel(gate, tool_calls=1)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("desc", "p")
        await daemon._subagent_tasks[handle]
        return handle, kernel

    handle, kernel = asyncio.run(go())
    (row,) = _read_jsonl(tmp_path / "dispatch.jsonl")
    assert row["tool_call_id"] == handle
    assert row["handle"] == handle
    assert row["steerable"] is True
    assert row["steer_kind"] == "inbox"
    assert row["session_name"] is None  # never a Remote-Control target
    assert row["session_id"] == ""
    (stop,) = _read_jsonl(tmp_path / "stop.jsonl")
    assert stop["tool_call_id"] == handle and stop["exit_status"] == "ok"
    # Claude-path kernel got the PostToolUse hook.
    assert "PostToolUse" in (kernel.spec.hooks or {})


def test_inbox_open_failure_degrades_to_unsteerable(daemon, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(daemon._bg_inbox, "open", boom)

    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakeClaudeKernel(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("d", "p")
        await kernel.started.wait()
        res = await daemon._steer_worker(handle, "x")
        gate.set()
        await daemon._subagent_tasks[handle]
        return res, kernel

    res, kernel = asyncio.run(go())
    assert not res["ok"] and "no steering inbox" in res["error"]
    (row,) = _read_jsonl(tmp_path / "dispatch.jsonl")
    assert row["steerable"] is False and row["steer_kind"] is None
    assert kernel.spec.hooks is None


def test_pi_subkernel_gets_steer_inbox(daemon, monkeypatch, tmp_path):
    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakePiKernel(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("d", "p")
        await kernel.started.wait()
        steer_dir = kernel.steer.directory
        assert (await daemon._steer_worker(handle, "pi please adjust"))["ok"]
        files = sorted(steer_dir.glob("*.json"))
        payloads = [json.loads(f.read_text()) for f in files]
        # Simulate pi's delivery receipt for the steered user message.
        kernel.steer.observe(
            {"type": "message_end",
             "message": {"role": "user", "content": payloads[0]["text"]}}
        )
        gate.set()
        await daemon._subagent_tasks[handle]
        return handle, kernel, payloads, daemon._queue.get_nowait()

    handle, kernel, payloads, completion = asyncio.run(go())
    assert kernel.spec.hooks is None  # pi path doesn't use SDK hooks
    assert len(payloads) == 1
    assert "pi please adjust" in payloads[0]["text"]
    assert "Steering from Speaking" in payloads[0]["text"]
    assert completion.result_text == "done"  # delivered → not reported
    assert daemon._bg_inbox.pending_count(handle) == 0
    assert handle not in daemon._bg_pi_steers


def test_pretooluse_deny_reason_mentions_steer_worker():
    async def stub_dispatch(description, prompt, **_kw):
        return "bg-0123456789ab"

    class _Stub:
        _dispatch_subagent = staticmethod(stub_dispatch)

    hook = SpeakingDaemon._pretooluse_hook.__get__(_Stub(), _Stub)
    out = asyncio.run(
        hook({"tool_name": "Agent", "tool_input": {"description": "d", "prompt": "p"}},
             "tu", None)
    )
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Task intercepted" in reason
    assert "mcp__alice__steer_worker(handle='bg-0123456789ab'" in reason


# ---------------------------------------------------------------------------
# MCP tool wrappers


def _tool(tools, name):
    return next(t for t in tools if t.name == name)


def test_mcp_steer_worker_tool_ok_and_error():
    calls = []

    async def steer(handle, message):
        calls.append((handle, message))
        if handle == "bg-good":
            return {"ok": True, "message_id": "m1"}
        return {"ok": False, "error": f"unknown worker handle {handle!r}"}

    tools = workers_tools.build(steer=steer, lister=lambda: [])
    t = _tool(tools, "steer_worker")
    ok = asyncio.run(t.handler({"handle": "bg-good", "message": "hi"}))
    assert "isError" not in ok and ok["content"][0]["text"].startswith("ok")
    bad = asyncio.run(t.handler({"handle": "bg-bad", "message": "hi"}))
    assert bad["isError"] and "unknown worker handle" in bad["content"][0]["text"]
    missing = asyncio.run(t.handler({"handle": "", "message": "hi"}))
    assert missing["isError"]
    assert calls == [("bg-good", "hi"), ("bg-bad", "hi")]


def test_mcp_list_workers_tool():
    rows = [{"handle": "bg-a", "description": "build", "age_seconds": 125,
             "steerable": True, "pending_steers": 0}]

    async def steer(h, m):
        return {"ok": True}

    tools = workers_tools.build(steer=steer, lister=lambda: rows)
    out = asyncio.run(_tool(tools, "list_workers").handler({}))
    text = out["content"][0]["text"]
    assert "bg-a (2m) — build" in text
    empty = workers_tools.build(steer=steer, lister=lambda: [])
    assert "no background workers" in asyncio.run(
        _tool(empty, "list_workers").handler({})
    )["content"][0]["text"]


def test_tools_build_registers_worker_tools(tmp_path):
    from alice_speaking import tools as tools_module

    async def steer(h, m):
        return {"ok": True}

    cfg = types.SimpleNamespace(mind_dir=tmp_path, work_dir=tmp_path, state_dir=tmp_path)
    try:
        _servers, allowed, _defs = tools_module.build(
            cfg, address_book=None, worker_steer=steer, worker_lister=lambda: []
        )
    except AttributeError:
        pytest.skip("tool builders need a fuller Config stub")
    assert "mcp__alice__steer_worker" in allowed
    assert "mcp__alice__list_workers" in allowed


# ---------------------------------------------------------------------------
# Orphan reaper interaction


def _reaper_cfg(tmp_path, now, **kw):
    return reaper.ReaperConfig(
        start_log=tmp_path / "start.jsonl",
        stop_log=tmp_path / "stop.jsonl",
        sessions_dir=tmp_path / "sessions",
        bg_inbox_dir=tmp_path / "bg-inbox",
        now=now,
        live_session_names=lambda: frozenset(),
        **kw,
    )


def _write_start(tmp_path, handle, ts):
    (tmp_path / "start.jsonl").write_text(
        json.dumps({
            "ts": ts, "tool_call_id": handle, "handle": handle, "session_id": "",
            "steerable": True, "steer_kind": "inbox", "session_name": None,
        }) + "\n"
    )


def test_reaper_skips_live_inbox_worker(tmp_path):
    now = time.time()
    store = BgInboxStore(tmp_path / "bg-inbox")
    store.open("bg-live")  # running + fresh heartbeat
    _write_start(tmp_path, "bg-live", now - 3 * 3600)
    assert reaper.compute_reap_rows(_reaper_cfg(tmp_path, now)) == []


def test_reaper_reaps_inbox_worker_with_stale_heartbeat(tmp_path):
    now = time.time()
    store = BgInboxStore(tmp_path / "bg-inbox")
    store.open("bg-dead")
    hb = tmp_path / "bg-inbox" / "bg-dead" / "heartbeat"
    os.utime(hb, (now - 3600, now - 3600))
    _write_start(tmp_path, "bg-dead", now - 3 * 3600)
    rows = reaper.compute_reap_rows(_reaper_cfg(tmp_path, now))
    assert [r["tool_call_id"] for r in rows] == ["bg-dead"]
    assert rows[0]["reaped_reason"] == "orphan"


def test_reaper_reaps_finished_inbox_without_stop_row(tmp_path):
    now = time.time()
    store = BgInboxStore(tmp_path / "bg-inbox")
    store.open("bg-fin")
    store.close("bg-fin")
    _write_start(tmp_path, "bg-fin", now - 3 * 3600)
    rows = reaper.compute_reap_rows(_reaper_cfg(tmp_path, now))
    assert [r["tool_call_id"] for r in rows] == ["bg-fin"]


def test_reaper_does_not_touch_young_inbox_worker(tmp_path):
    now = time.time()
    _write_start(tmp_path, "bg-young", now - 60)  # no inbox dir at all
    assert reaper.compute_reap_rows(_reaper_cfg(tmp_path, now)) == []


def test_reaper_never_probes_remote_control_for_inbox_rows(tmp_path):
    now = time.time()
    probed = []

    def probe():
        probed.append(1)
        return frozenset()

    BgInboxStore(tmp_path / "bg-inbox").open("bg-live")
    _write_start(tmp_path, "bg-live", now - 3 * 3600)
    cfg = reaper.ReaperConfig(
        start_log=tmp_path / "start.jsonl", stop_log=tmp_path / "stop.jsonl",
        sessions_dir=tmp_path / "sessions", bg_inbox_dir=tmp_path / "bg-inbox",
        now=now, live_session_names=probe,
    )
    assert reaper.compute_reap_rows(cfg) == []
    assert probed == []  # session_name is None → no RC probe


# ---------------------------------------------------------------------------
# Status-site running_now: inbox rows never get a Remote-Control endpoint


def test_running_now_parses_inbox_row_without_rc_endpoint():
    from status_site.sources import running_now

    od = running_now._parse_start_row({
        "ts": 1.0, "tool_call_id": "bg-x", "handle": "bg-x", "session_id": "",
        "steerable": True, "steer_kind": "inbox", "session_name": None,
    })
    assert od.steerable is True
    assert od.steer_kind == "inbox"
    assert od.handle == "bg-x"
    assert od.session_name is None  # → steerable_endpoint stays None


# ---------------------------------------------------------------------------
# inner/state/workers.json — Activity-tab feed (worker_state hooks)


def _ws_rows(path: pathlib.Path) -> dict[str, dict]:
    return {w["handle"]: w for w in json.loads(path.read_text())["workers"]}


def test_workers_json_tracks_dispatch_steer_finish(daemon, monkeypatch, tmp_path):
    from alice_speaking.internal.worker_state import WorkerStateFile

    path = tmp_path / "mind" / "inner" / "state" / "workers.json"
    daemon._worker_state = WorkerStateFile(path)

    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()

        class _Reporting(_FakeClaudeKernel):
            async def run(self, prompt, spec, handlers=None):
                await super().run(prompt, spec, handlers)
                return KernelResult(
                    text='ok\n```json\n{"kind": "code", "pr_url": '
                    '"https://github.com/jcronq/cozyhem-engine/pull/88"}\n```',
                    session_id=None, usage=None, duration_ms=1,
                    cost_usd=None, is_error=False, num_turns=1,
                )

        kernel = _Reporting(gate)
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("Fix the lights", "p")
        await kernel.started.wait()
        mid = _ws_rows(path)[handle]
        await daemon._steer_worker(handle, "narrow it")
        steered = _ws_rows(path)[handle]["steers"]
        gate.set()
        await daemon._subagent_tasks[handle]
        return handle, mid, steered

    handle, mid, steered = asyncio.run(go())
    assert mid["status"] == "running" and mid["description"] == "Fix the lights"
    assert steered == 1
    done = _ws_rows(path)[handle]
    assert done["status"] == "finished" and done["outcome"] == "done"
    assert done["pr_urls"] == ["https://github.com/jcronq/cozyhem-engine/pull/88"]


def test_workers_json_cancelled_and_failed(daemon, monkeypatch, tmp_path):
    from alice_speaking.internal.worker_state import WorkerStateFile

    path = tmp_path / "workers.json"
    daemon._worker_state = WorkerStateFile(path)

    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakeClaudeKernel(gate)
        _install_kernel(monkeypatch, kernel)
        h_cancel = await daemon._dispatch_subagent("will be cancelled", "p")
        await kernel.started.wait()
        task = daemon._subagent_tasks[h_cancel]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        class _Crash:
            async def run(self, *a, **k):
                raise RuntimeError("boom")

        _install_kernel(monkeypatch, _Crash())
        h_fail = await daemon._dispatch_subagent("will crash", "p")
        await daemon._subagent_tasks[h_fail]
        return h_cancel, h_fail

    h_cancel, h_fail = asyncio.run(go())
    rows = _ws_rows(path)
    assert rows[h_cancel]["outcome"] == "cancelled"
    assert rows[h_fail]["outcome"] == "failed"
    assert "boom" not in path.read_text()  # metadata only


def test_workers_json_write_failure_never_blocks_dispatch(daemon, monkeypatch, tmp_path):
    from alice_speaking.internal.worker_state import WorkerStateFile

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    daemon._worker_state = WorkerStateFile(blocker / "workers.json")

    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        gate.set()
        _install_kernel(monkeypatch, _FakeClaudeKernel(gate, tool_calls=1))
        handle = await daemon._dispatch_subagent("d", "p")
        await daemon._subagent_tasks[handle]
        return daemon._queue.get_nowait()

    completion = asyncio.run(go())
    assert completion.result_text == "done" and not completion.is_error


@pytest.mark.parametrize("how,status", [("done", "done"), ("crash", "rejected"), ("cancel", "rejected")])
def test_the_registered_task_ends_with_the_job(daemon, monkeypatch, tmp_path, how, status):
    from alice_forge.task_store import JOB_TAG, TaskStore
    from alice_speaking import daemon as daemon_module
    from alice_speaking.internal.worker_state import WorkerStateFile

    daemon._worker_state = WorkerStateFile(tmp_path / "workers.json")
    log = tmp_path / "start.jsonl"
    monkeypatch.setattr(daemon_module.dispatch_row_module, "DISPATCH_LOG", log)
    monkeypatch.setattr(daemon_module, "SUBAGENT_STOP_LOG", str(tmp_path / "stop.jsonl"))
    monkeypatch.setattr(daemon.cfg, "mind_dir", tmp_path / "mind")
    store = TaskStore(tmp_path / "mind" / "inner" / "tasks")
    tid = store.create(title="Fix the lights", tags=[JOB_TAG]).id
    store.update(tid, status="selected")
    store.update(tid, status="building")

    async def go():
        daemon._queue = asyncio.Queue()
        gate = asyncio.Event()
        kernel = _FakeClaudeKernel(gate)
        if how == "crash":
            async def boom(*a, **k):
                raise RuntimeError("no")
            kernel.run = boom
        _install_kernel(monkeypatch, kernel)
        handle = await daemon._dispatch_subagent("Fix the lights", "p", tool_use_id="toolu_1")
        with log.open("a") as f:  # what the PreToolUse hook writes
            f.write(json.dumps({"ts": 1, "task_id": tid, "tool_call_id": "toolu_1"}) + "\n")
        assert store.load(tid).status == "building"
        task = daemon._subagent_tasks[handle]
        if how != "crash":
            await kernel.started.wait()
        task.cancel() if how == "cancel" else gate.set()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert store.load(tid).status == status
