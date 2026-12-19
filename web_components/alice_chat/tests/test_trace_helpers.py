"""Pure helpers behind the thinking + tool-call trace block (node)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

SCRIPT = r"""
import * as ux from %(mod)s;
const out = {};
const steps = [
  {id: "s1", kind: "thinking", state: "done", started: 100, ended: 104, text: "hm"},
  {id: "tc:a", kind: "tool", state: "done", started: 104, ended: 105.5, name: "Read"},
  {id: "tc:b", kind: "tool", state: "running", started: 130, name: "Bash"},
];
out.key = ux.chatRowKey({variant: "trace", turn_id: "t1", at: "x", text: ""});
out.merge = ux.mergeTraceStep(steps.slice(0, 1), {id: "s1", state: "running", text: "more"})
  .concat(ux.mergeTraceStep([], {id: "n", kind: "tool"}));
out.mergeOrder = ux.mergeTraceStep(steps, {id: "s1", text: "x"}).map(s => s.id);
out.mergeNoId = ux.mergeTraceStep(steps, {kind: "tool"}).length;
// Sliding window: past the cap the NEWEST steps survive (long turns).
out.window = ux.mergeTraceStep(steps, {id: "new", kind: "tool"}, 2).map(s => s.id);
out.maxSteps = ux.TRACE_MAX_STEPS;
out.doneSummary = ux.traceSummary({steps: steps.slice(0, 2), duration_s: 42});
out.computed = ux.traceSummary({steps: steps.slice(0, 2)});
out.live = ux.traceSummary({steps}, {nowSec: 142, live: true});
out.one = ux.traceSummary({steps: [steps[0]]});
out.empty = ux.traceSummary({steps: []});
out.fmt = [0.2, 5, 59.6, 61, 3725].map(ux.formatTraceDuration);
out.meta = steps.map(s => ux.traceStepMeta(s, {nowSec: 133}));
out.metaErr = ux.traceStepMeta({kind: "tool", name: "X", state: "error", started: 1, ended: 3});
const store = {m: {}, getItem(k) { return this.m[k] ?? null; }, setItem(k, v) { this.m[k] = v; }};
const many = new Set(Array.from({length: 150}, (_, i) => "t" + i));
out.saved = ux.saveOpenTraces(store, many).length;
out.loaded = Array.from(ux.loadOpenTraces(store)).slice(0, 2);
out.loadBad = ux.loadOpenTraces({getItem() { return "{nope"; }}).size;
out.loadNone = ux.loadOpenTraces(null).size;
console.log(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(
        ["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_trace_helpers() -> None:
    out = _run()
    assert out["window"] == ["tc:b", "new"]
    assert out["maxSteps"] == 200
    assert out["key"] == "tr:t1"
    assert out["merge"][0] == {"id": "s1", "kind": "thinking", "state": "running", "started": 100,
                               "ended": 104, "text": "more"}
    assert out["merge"][1] == {"id": "n", "kind": "tool"}
    assert out["mergeOrder"] == ["s1", "tc:a", "tc:b"]
    assert out["mergeNoId"] == 3
    assert out["doneSummary"] == "Thinking · 2 steps · 42s"
    assert out["computed"] == "Thinking · 2 steps · 6s"
    assert out["live"] == "Thinking… · 3 steps · 42s"
    assert out["one"] == "Thinking · 1 step · 4s"
    assert out["empty"] == "Thinking · 0 steps"
    assert out["fmt"] == ["<1s", "5s", "1m 00s", "1m 01s", "1h 02m"]
    assert out["meta"] == [
        {"title": "Thinking", "meta": "4s ✓"},
        {"title": "Read", "meta": "2s ✓"},
        {"title": "Bash", "meta": "3s …"},
    ]
    assert out["metaErr"] == {"title": "X", "meta": "2s ✗ error"}
    assert out["saved"] == 100 and out["loaded"] == ["t50", "t51"]
    assert out["loadBad"] == 0 and out["loadNone"] == 0
