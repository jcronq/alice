"""Chat rewind / edit / delete against a real-shaped session store.

Fake backends only: synthetic Claude Agent SDK and pi session JSONLs in
a tmp dir, turns simulated by appending entries between the editor's
``begin_turn`` / ``end_turn`` hooks — exactly what the daemon does
around ``_run_turn``. No LLM, no daemon.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

import pytest

from alice_speaking import context_rewind as cr


# ---------------------------------------------------------------------------
# Fake harness: Claude SDK transcript


class FakeClaude:
    """Appends Claude-Code-shaped entries to a session file."""

    def __init__(self, store: cr.ClaudeSessionStore) -> None:
        self.store = store
        self.sid: str | None = None
        self.parent: str | None = None

    def _append(self, entry: dict) -> str:
        if self.sid is None:
            self.sid = str(uuid.uuid4())
        p = self.store.project_dir / f"{self.sid}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        u = str(uuid.uuid4())
        entry = {
            **entry,
            "uuid": u,
            "parentUuid": self.parent,
            "sessionId": self.sid,
            "timestamp": "2026-12-17T00:00:00Z",
            "isSidechain": False,
        }
        with p.open("a") as fh:
            fh.write(json.dumps(entry) + "\n")
            # non-transcript noise the real CLI interleaves
            fh.write(json.dumps({"type": "api-request", "id": "x"}) + "\n")
        self.parent = u
        return u

    def turn(self, prompt: str, replies: list[str], via: str = "bash") -> None:
        self._append({"type": "user", "message": {"role": "user", "content": prompt}})
        self._append({"type": "attachment", "attachment": {"kind": "hook"}})
        for i, text in enumerate(replies):
            tid = f"toolu_{uuid.uuid4().hex[:8]}"
            if via == "bash":
                block = {"type": "tool_use", "id": tid, "name": "Bash",
                         "input": {"command": "status-chat " + json.dumps(text)}}
            else:
                block = {"type": "tool_use", "id": tid, "name": "mcp__alice__send_message",
                         "input": {"recipient": "self", "message": text}}
            self._append({"type": "assistant", "message": {"role": "assistant", "content": [block]}})
            self._append({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}})
        self._append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "done"}]}})


class FakePi:
    def __init__(self, store: cr.PiSessionStore) -> None:
        self.store = store
        self.sid: str | None = None
        self.parent: str | None = None
        self.path: Path | None = None

    def _append(self, entry: dict) -> None:
        if self.sid is None:
            self.sid = str(uuid.uuid4())
            self.store.session_dir.mkdir(parents=True, exist_ok=True)
            self.path = self.store.session_dir / f"2026-12-17T00-00-00-000Z_{self.sid}.jsonl"
            self.path.write_text(json.dumps({"type": "session", "version": 3, "id": self.sid,
                                             "timestamp": "x", "cwd": "/tmp"}) + "\n")
        eid = uuid.uuid4().hex[:8]
        with self.path.open("a") as fh:
            fh.write(json.dumps({**entry, "id": eid, "parentId": self.parent, "timestamp": "x"}) + "\n")
        self.parent = eid

    def turn(self, prompt: str, replies: list[str]) -> None:
        self._append({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}})
        for text in replies:
            self._append({"type": "message", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "c", "name": "send_message",
                 "arguments": {"recipient": "self", "message": text}}]}})
            self._append({"type": "message", "message": {"role": "toolResult", "toolCallId": "c",
                                                          "content": [{"type": "text", "text": "sent"}]}})


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


class Harness:
    """Editor + fake backend + display rows, driving turns the daemon way."""

    def __init__(self, tmp: Path, kind: str = "claude", mode: str = "statussite") -> None:
        self.state_dir = tmp / "state"
        self.state_dir.mkdir()
        self.mode = mode
        if kind == "claude":
            self.store = cr.ClaudeSessionStore(Path("/state/worker/x"), config_dir=tmp / "claude")
            self.fake = FakeClaude(self.store)
        else:
            self.store = cr.PiSessionStore(tmp / "pi-sessions")
            self.fake = FakePi(self.store)
        self.busy = False
        self.editor = cr.ContextEditor(
            store=self.store,
            state_dir=self.state_dir,
            session_path=self.state_dir / "session.json",
            turn_log_path=self.state_dir / "speaking-turns.jsonl",
            summary_path=self.state_dir / "context-summary.md",
            state=cr.EditorState(
                get_session_id=lambda: self.fake.sid,
                set_session_id=self._set_sid,
                is_busy=lambda: self.busy,
            ),
        )
        self.rows: list[dict] = []
        self.clock = time.time() - 10_000

    def _set_sid(self, sid):
        self.fake.sid = sid
        self.fake.parent = self.store.leaf(sid) if sid else None
        if isinstance(self.fake, FakePi):
            self.fake.path = self.store.path(sid) if sid else None

    def tick(self, dt: float = 5.0) -> float:
        self.clock += dt
        return self.clock

    def chat(self, text: str, replies: list[str], kind: str = None) -> None:
        """One Jason chat message + Alice's replies, with display rows
        timestamped the way each host writes them."""
        at = _iso(self.tick())
        self.rows.append({"from": "jason", "at": at, "text": text})
        if self.mode == "statussite":
            tail = "\n".join(f"  {r['from']}: {r['text']}" for r in self.rows[:-1][-8:])
            prompt = (f"---\ntype: status-chat\nmessage_at: {at}\n---\n\n{text}\n\n"
                      f"Recent chat:\n{tail}\n")
            turn_kind = kind or "surface"
        else:
            prompt = f"[CLI from Jason]\n\n{text}"
            turn_kind = kind or "cli"
        start = self.tick(1)
        self._turn(prompt, replies, turn_kind, start)
        if self.mode != "statussite" and replies:
            # podman-exec: one reply row, appended after the turn ends
            self.rows.append({"from": "alice", "at": _iso(self.tick(1)), "text": "".join(replies)})

    def other_turn(self, text: str) -> None:
        """A non-chat turn (e.g. Signal) sharing the context."""
        self._turn(text, [], "signal", self.tick())

    def _turn(self, prompt, replies, kind, start):
        orig_time = time.time
        cr.time.time = lambda: start  # type: ignore[assignment]
        try:
            self.editor.begin_turn(turn_id=uuid.uuid4().hex[:12], kind=kind, prompt=prompt)
        finally:
            cr.time.time = orig_time  # type: ignore[assignment]
        via = "bash" if self.mode == "statussite" else "send"
        if isinstance(self.fake, FakeClaude):
            self.fake.turn(prompt, replies, via=via)
        else:
            self.fake.turn(prompt, replies)
        for i, r in enumerate(replies):
            if self.mode == "statussite":
                self.rows.append({"from": "alice", "at": _iso(start + 1 + i * 0.01), "text": r})
        end = start + 3
        self.clock = max(self.clock, end)
        with (self.state_dir / "speaking-turns.jsonl").open("a") as fh:
            fh.write(json.dumps({"ts": end + 0.01, "sender_number": "j", "sender_name": "Jason",
                                 "inbound": prompt, "outbound": replies[-1] if replies else None}) + "\n")
        cr.time.time = lambda: end  # type: ignore[assignment]
        try:
            self.editor.end_turn()
        finally:
            cr.time.time = orig_time  # type: ignore[assignment]

    def idx(self, text: str) -> int:
        return next(i for i, r in enumerate(self.rows) if r["text"] == text)

    def count(self) -> int:
        return len(self.store.messages(self.fake.sid)) if self.fake.sid else 0

    def prompts(self) -> list[str]:
        out = []
        for e in self.store.messages(self.fake.sid):
            if self.store.is_prompt(e):
                out.append("".join(c[k] for c, k in self.store.prompt_strings(e)))
        return out

    def emissions(self) -> list[str]:
        out = []
        for e in self.store.messages(self.fake.sid):
            for name, args in self.store.tool_calls(e):
                if cr.is_chat_emission(name, args):
                    out.append(args["message"] if "message" in args else args.get("command"))
        return out

    def turn_log_len(self) -> int:
        return len((self.state_dir / "speaking-turns.jsonl").read_text().splitlines())


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def _three_turns(h: Harness) -> None:
    h.chat("q1", ["a1"])
    h.chat("q2", ["a2a", "a2b"])
    h.chat("q3", ["a3"])


# ---------------------------------------------------------------------------
# Claude store


def test_checkpoints_recorded_per_turn(h):
    _three_turns(h)
    cps = h.editor.checkpoints.read()
    assert len(cps) == 3
    assert cps[0].leaf_before is None and cps[0].session_before is None
    assert cps[1].leaf_before == cps[0].leaf_after
    assert all(c.chat_at for c in cps)
    assert cps[2].leaf_after == h.store.leaf(h.fake.sid)


def test_rewind_to_alice_row_keeps_through_its_turn(h):
    _three_turns(h)
    old_sid, before = h.fake.sid, h.count()
    res = h.editor.apply("rewind", h.rows, h.idx("a2b"))
    assert res["session_before"] == old_sid and res["session_after"] != old_sid
    assert res["message_count_before"] == before
    assert res["plan"]["display_drop_from"] == h.idx("a2b") + 1
    # fork ends where turn 2 ended; turn 3 is gone from the model
    assert h.prompts()[-1].count("q2") >= 1 and not any("q3" in p.split("\n\n")[1] for p in h.prompts())
    assert len(h.prompts()) == 2
    assert h.count() == res["message_count_after"] < before
    # session.json now points at the fork, original file untouched
    assert json.loads((h.state_dir / "session.json").read_text())["session_id"] == h.fake.sid
    assert h.store.path(old_sid).is_file()
    assert len(h.store.messages(old_sid)) == before
    # turn_log + checkpoints cut to match
    assert h.turn_log_len() == 2
    assert len(h.editor.checkpoints.read()) == 2


def test_rewind_to_middle_alice_row_redacts_later_same_turn_reply(h):
    _three_turns(h)
    res = h.editor.apply("rewind", h.rows, h.idx("a2a"))
    assert res["plan"]["display_drop_from"] == h.idx("a2a") + 1
    em = h.emissions()
    assert '"a2a"' in em[1] and cr.REDACTED_ALICE in em[2]


def test_rewind_to_jason_row_cuts_before_its_turn_and_resends(h):
    _three_turns(h)
    res = h.editor.apply("rewind", h.rows, h.idx("q2"))
    plan = res["plan"]
    assert plan["resend"] is True
    assert plan["display_drop_from"] == h.idx("q2")
    assert plan["turns_dropped"] == 2
    assert len(h.prompts()) == 1
    assert h.turn_log_len() == 1


def test_rewind_to_first_turn_of_session_starts_fresh(h):
    _three_turns(h)
    res = h.editor.apply("rewind", h.rows, h.idx("q1"))
    assert res["session_after"] is None
    assert not (h.state_dir / "session.json").exists()
    assert h.turn_log_len() == 0


def test_other_channel_turns_are_counted(h):
    h.chat("q1", ["a1"])
    h.other_turn("signal from katie")
    h.chat("q2", ["a2"])
    plan = h.editor.plan("rewind", h.rows, h.idx("a1"))
    assert plan.turns_dropped == 2 and plan.other_channel_turns_dropped == 1


def test_delete_jason_row_redacts_prompt_and_later_quoted_tail(h):
    _three_turns(h)
    before = h.count()
    res = h.editor.apply("delete", h.rows, h.idx("q1"))
    assert res["plan"]["display_delete"] == h.idx("q1")
    assert h.count() == before  # in-place: same shape, new session
    prompts = h.prompts()
    assert prompts[0] == cr.REDACTED_USER
    assert "  jason: q1" not in prompts[1] and f"  jason: {cr.REDACTED_USER}" in prompts[1]
    log = (h.state_dir / "speaking-turns.jsonl").read_text()
    assert "  jason: q1\\n" not in log


def test_edit_alice_row_rewrites_its_tool_call(h):
    _three_turns(h)
    h.editor.apply("edit", h.rows, h.idx("a2b"), "better answer")
    em = h.emissions()
    assert em[2] == "status-chat 'better answer'"
    assert '"a2a"' in em[1]
    assert "  alice: better answer" in h.prompts()[2]


def test_delete_alice_row(h):
    _three_turns(h)
    h.editor.apply("delete", h.rows, h.idx("a1"))
    assert cr.REDACTED_ALICE in h.emissions()[0]


def test_delete_alice_row_reaches_later_reactions_to_it(h):
    h.chat("q1", ["the plan"])
    h.chat('q2\n  Jason reacted 👍 to your message "the plan"', ["a2"])
    h.editor.apply("delete", h.rows, h.idx("the plan"))
    assert "the plan" not in h.prompts()[1] and "reacted 👍 to your message" in h.prompts()[1]
    assert "the plan" not in (h.state_dir / "speaking-turns.jsonl").read_text()


def test_edit_jason_row_is_cut_before_plus_resend(h):
    _three_turns(h)
    res = h.editor.apply("edit", h.rows, h.idx("q3"), "q3 v2")
    assert res["plan"]["resend"] and len(h.prompts()) == 2


def test_restore_undoes_last_mutation(h):
    _three_turns(h)
    sid, n, tl = h.fake.sid, h.count(), h.turn_log_len()
    h.editor.apply("rewind", h.rows, h.idx("q2"))
    assert h.fake.sid != sid
    h.editor.restore()
    assert h.fake.sid == sid and h.count() == n and h.turn_log_len() == tl
    assert len(h.editor.checkpoints.read()) == 3


def test_untracked_row_is_refused(h):
    h.rows.append({"from": "jason", "at": _iso(h.clock - 500), "text": "old"})
    h.rows.append({"from": "alice", "at": _iso(h.clock - 499), "text": "old reply"})
    _three_turns(h)
    with pytest.raises(cr.ContextConflict):
        h.editor.plan("delete", h.rows, 0)


def test_failed_send_row_is_display_only(h):
    _three_turns(h)
    h.rows.append({"from": "jason", "at": _iso(h.tick()), "text": "never sent"})
    plan = h.editor.plan("delete", h.rows, len(h.rows) - 1)
    assert plan.target_turn is None and plan.display_delete == len(h.rows) - 1


def test_edits_keep_working_after_a_rewind(h):
    """Checkpoints of kept turns are remapped into the fork."""
    _three_turns(h)
    h.editor.apply("rewind", h.rows, h.idx("a2b"))  # session switched
    rows = h.rows[: h.idx("a2b") + 1]
    h.editor.apply("delete", rows, h.idx("a1"))
    assert cr.REDACTED_ALICE in h.emissions()[0]
    cps = h.editor.checkpoints.read()
    assert all(c.session_after == h.fake.sid for c in cps)
    # and a further rewind still lands on the right boundary
    h.editor.apply("rewind", rows, h.idx("q2"))
    assert len(h.prompts()) == 1


def test_in_place_edit_on_older_session_refused(h):
    _three_turns(h)
    cps = h.editor.checkpoints.read()
    cps[0].session_after = "some-older-session"
    h.editor.checkpoints.rewrite(cps)
    with pytest.raises(cr.ContextConflict):
        h.editor.plan("delete", h.rows, h.idx("a1"))


def test_summary_written_after_cut_is_shelved(h):
    _three_turns(h)
    (h.state_dir / "context-summary.md").write_text("s")
    h.editor.apply("rewind", h.rows, h.idx("q2"))
    assert not (h.state_dir / "context-summary.md").exists()
    assert (h.state_dir / cr.BACKUP_DIR / "context-summary.shelved.md").exists()


def test_fork_remaps_uuids_and_chain(h):
    _three_turns(h)
    old = h.fake.sid
    h.editor.apply("rewind", h.rows, h.idx("a2b"))
    msgs = h.store.messages(h.fake.sid)
    old_ids = {e["uuid"] for e in h.store.messages(old)}
    assert not old_ids & {e["uuid"] for e in msgs}
    ids = {e["uuid"] for e in msgs}
    assert msgs[0]["parentUuid"] is None
    assert all(e["parentUuid"] in ids for e in msgs[1:])
    assert all(e["sessionId"] == h.fake.sid for e in msgs)


# ---------------------------------------------------------------------------
# pi store + podman-exec style display rows


@pytest.fixture
def hp(tmp_path):
    return Harness(tmp_path, kind="pi", mode="podman")


def test_pi_rewind_alice_row_after_turn_end(hp):
    hp.chat("q1", ["a1"])
    hp.chat("q2", ["a2"])
    hp.chat("q3", ["a3"])
    old = hp.fake.sid
    res = hp.editor.apply("rewind", hp.rows, hp.idx("a2"))
    assert res["session_after"] != old
    p = hp.store.path(hp.fake.sid)
    header = json.loads(p.read_text().splitlines()[0])
    assert header["type"] == "session" and header["id"] == hp.fake.sid
    assert len(hp.prompts()) == 2
    assert hp.turn_log_len() == 2


def test_pi_edit_single_row_many_sends(hp):
    hp.chat("q1", ["part one ", "part two"])
    hp.chat("q2", ["a2"])
    hp.editor.apply("edit", hp.rows, hp.idx("part one part two"), "merged")
    assert hp.emissions()[:2] == ["merged", ""]


def test_pi_delete_user_row(hp):
    hp.chat("q1", ["a1"])
    hp.chat("q2", ["a2"])
    hp.editor.apply("delete", hp.rows, hp.idx("q1"))
    assert hp.prompts()[0] == cr.REDACTED_USER


def test_pi_rewind_user_row_first_turn_fresh(hp):
    hp.chat("q1", ["a1"])
    res = hp.editor.apply("rewind", hp.rows, hp.idx("q1"))
    assert res["session_after"] is None


# ---------------------------------------------------------------------------
# request handler (busy / lock)


def test_handle_request_refuses_mid_turn(h):
    _three_turns(h)

    async def go():
        lock = asyncio.Lock()
        await lock.acquire()
        status, body = await cr.handle_request(
            h.editor, lock, {"action": "rewind", "rows": h.rows, "target": h.idx("a1")}
        )
        lock.release()
        return status, body

    status, body = asyncio.run(go())
    assert status == 409 and "in flight" in body["error"]


def test_handle_request_preview_and_apply(h):
    _three_turns(h)
    events = []

    async def go():
        lock = asyncio.Lock()
        p = await cr.handle_request(
            h.editor, lock,
            {"action": "preview", "op": "rewind", "rows": h.rows, "target": h.idx("a1")},
        )
        a = await cr.handle_request(
            h.editor, lock, {"action": "rewind", "rows": h.rows, "target": h.idx("a1")},
            emit=lambda name, **kw: events.append((name, kw)),
        )
        i = await cr.handle_request(h.editor, lock, {"action": "info"})
        return p, a, i

    (ps, pb), (as_, ab), (is_, ib) = asyncio.run(go())
    assert ps == 200 and pb["plan"]["turns_dropped"] == 2 and pb["busy"] is False
    assert as_ == 200 and ab["message_count_after"] < ab["message_count_before"]
    assert ib["message_count"] == ab["message_count_after"] and ib["has_backup"]
    assert events and events[0][0] == "context_rewind"
    # responses never carry message text
    assert "q1" not in json.dumps([pb, ab, ib, events])


def test_handle_request_unsupported_harness(tmp_path):
    ed = cr.ContextEditor(
        store=None, state_dir=tmp_path, session_path=tmp_path / "s.json",
        turn_log_path=tmp_path / "t.jsonl", summary_path=None,
        state=cr.EditorState(lambda: None, lambda s: None, lambda: False),
    )
    status, _ = asyncio.run(cr.handle_request(
        ed, asyncio.Lock(), {"action": "rewind", "rows": [{"from": "jason", "at": "x"}], "target": 0}))
    assert status == 501


def test_parse_at_formats():
    a = cr.parse_at("2026-12-17T02:00:00-0500")
    b = cr.parse_at("2026-12-17T07:00:00+00:00")
    assert a == b
    assert cr.parse_at("garbage") is None


def test_status_chat_detection():
    assert cr.is_chat_emission("Bash", {"command": 'status-chat "hi"'})
    assert cr.is_chat_emission("bash", {"command": '/home/alice/alice-tools/bin/status-chat "hi"'})
    assert not cr.is_chat_emission("Bash", {"command": "grep status-chat file"})
    assert not cr.is_chat_emission("Bash", {"command": "status-chat --react 👍"})  # adds no message
    assert cr.is_chat_emission("send_message", {"recipient": "self", "message": "x"})
    assert not cr.is_chat_emission("send_message", {"recipient": "jason", "message": "x"})


def test_last_matching_tail_reader(tmp_path):
    p = tmp_path / "s.jsonl"
    rows = [{"type": "user", "uuid": f"u{i}", "pad": "x" * 50} for i in range(200)]
    rows.append({"type": "api-request", "id": "noise"})
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    pred = cr.ClaudeSessionStore.is_message
    # tiny chunk forces many backwards windows + partial-line stitching
    assert cr._last_matching(p, pred, chunk=37)["uuid"] == "u199"
    assert cr._last_matching(p, lambda e: e.get("uuid") == "u0", chunk=64)["uuid"] == "u0"
    assert cr._last_matching(p, lambda e: False, chunk=64) is None
