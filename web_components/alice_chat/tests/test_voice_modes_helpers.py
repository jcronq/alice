"""Table mode + transcript mode pure helpers in ``src/chat-helpers.js`` (node)."""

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
out.spk = [
  ux.lineSpeaker(null), ux.lineSpeaker({speaker: "jason", display: "Jason"}),
  ux.lineSpeaker({speaker: "probably:katie"}), ux.lineSpeaker({speaker: "unknown"}),
  ux.lineSpeaker({speaker: "unconfirmed:junie", display: "Junie"}), ux.lineSpeaker({speaker: "short"}),
];
out.single = ux.clipLines("can I\n cast shield", {speaker: "jason", display: "Jason"});
out.multi = ux.clipLines("Jason: can I cast shield\nKatie?: no\n(overlapping): uh huh\nstray", {speaker: "multiple"});
out.empty = ux.clipLines("  ", null);
out.groups = ux.groupLines([{speaker: "A", text: "1"}, {speaker: "A", text: "2"}, {speaker: "B", text: "3"}]);
out.addr = [ux.addressesAlice("Alice, how does cover work"), ux.addressesAlice("malice aforethought"),
            ux.addressesAlice("hey ALICE")];
out.only = [ux.addressedOnly("Alice?"), ux.addressedOnly("Hey Alice, um, quick question"),
            ux.addressedOnly("Alice how does cover work")];
const lines = [{speaker: "Jason", text: "can I cast shield\nafter it hits"}, {speaker: "Katie", text: "Alice, is that right?"}];
const msg = ux.tableMessage({gameLabel: "D&D 5e", trigger: "name", lines});
out.msg = msg;
out.parsed = ux.parseTableMessage(msg);
out.parsedOther = ux.parseTableMessage(ux.tableMessage({gameLabel: "Pathfinder [2e] · beta", trigger: "rules", lines}));
out.notTable = ux.parseTableMessage("hello [table: x]\n");
out.manual = ux.tableMessage({gameLabel: "", trigger: "manual", lines}).split("\n")[0];
const L = Array.from({length: 60}, (_, i) => i);
out.win = [ux.tableWindow(L.slice(0, 10), 8), ux.tableWindow(L.slice(0, 10), 0).length,
           ux.tableWindow(L, 5).length, ux.tableWindow(L, 5)[0], ux.tableWindow(L, 58, {max: 12, context: 3})];
out.clean = [
  ux.txShouldCleanup({speechMs: 31000, uncleaned: 3}),
  ux.txShouldCleanup({speechMs: 31000, uncleaned: 3, hearing: true}),
  ux.txShouldCleanup({speechMs: 31000, uncleaned: 3, inflight: true}),
  ux.txShouldCleanup({speechMs: 5000, quietMs: 7000, uncleaned: 1}),
  ux.txShouldCleanup({speechMs: 5000, quietMs: 2000, uncleaned: 1}),
  ux.txShouldCleanup({speechMs: 99000, quietMs: 99000, uncleaned: 0}),
];
out.upto = [ux.cleanedUpto(null), ux.cleanedUpto({chunks: []}), ux.cleanedUpto({chunks: [{to: 3}, {to: 9}]})];
out.clock = [ux.fmtClock("nope"), ux.fmtClock("2026-12-20T15:04:05Z").length > 0];
out.games = ux.TABLE_GAMES.map(g => g.id);
process.stdout.write(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_voice_modes_helpers():
    o = _run()
    assert o["spk"] == ["Speaker", "Jason", "Katie?", "Unrecognized voice", "Junie (unconfirmed)", "Speaker"]
    assert o["single"] == [{"speaker": "Jason", "text": "can I cast shield"}]
    assert o["multi"] == [{"speaker": "Jason", "text": "can I cast shield"}, {"speaker": "Katie?", "text": "no"},
                          {"speaker": "(overlapping)", "text": "uh huh"}, {"speaker": "Speaker", "text": "stray"}]
    assert o["empty"] == []
    assert o["groups"] == [{"speaker": "A", "text": "1 2"}, {"speaker": "B", "text": "3"}]
    assert o["addr"] == [True, False, True]
    assert o["only"] == [True, True, False]
    msg = o["msg"].split("\n")
    assert msg[0] == "[table: D&D 5e · asked by name]"
    assert msg[1].startswith("(Table mode, D&D 5e: you're the rules expert")
    for want in ("Be brief", "cite the rule", "unsure", "don't interrupt the flow", "misheard", "spoke to you by name"):
        assert want in msg[1], want
    assert msg[2:] == ["Jason: can I cast shield after it hits", "Katie: Alice, is that right?"]
    assert o["parsed"] == {"game": "D&D 5e", "trigger": "asked by name", "lines": [
        {"speaker": "Jason", "text": "can I cast shield after it hits"},
        {"speaker": "Katie", "text": "Alice, is that right?"}]}
    assert o["parsedOther"]["game"] == "Pathfinder [2e beta" and o["parsedOther"]["trigger"] == "rules question"
    assert o["notTable"] is None
    assert o["manual"] == "[table: a tabletop game · asked]"
    assert o["win"][0] == [4, 5, 6, 7, 8, 9]
    assert o["win"][1] == 10
    assert o["win"][2] == 44 and o["win"][3] == 16
    assert o["win"][4] == [55, 56, 57, 58, 59]
    assert o["clean"] == [True, False, False, True, False, False]
    assert o["upto"] == [0, 0, 9]
    assert o["clock"] == ["", True]
    assert o["games"] == ["dnd5e", "w40k10", "other"]
