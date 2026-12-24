"""Counselor mode pure helpers in ``src/chat-helpers.js`` (node)."""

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
out.addr = ["Alice, help us", "What do you think, Alice?", "hey alice", "Did you ask Alice to order it",
            "malice", "Alice?"].map(ux.counselAddressed);
out.split = ux.splitClipMs([{speaker: "Jordan", text: "one two three"}, {speaker: "Kim", text: "four"}], 4000);
out.base = ["Jordan?", "Jordan (overlapping)", "(overlapping)", "Kim"].map(ux.baseSpeaker);
const lines = [{speaker: "Jordan", text: "a", ms: 60000}, {speaker: "Kim?", text: "b", ms: 20000},
               {speaker: "(overlapping)", text: "c", ms: 5000}];
out.talk = ux.counselTalk(lines, ["Jordan", "Kim"]);
out.talkText = ux.counselTalkText(lines, ["Jordan", "Kim"]);
const P = ["Jordan", "Kim"];
const win = [{speaker: "Kim", text: "I feel alone", ms: 2000, fresh: true},
             {speaker: "Jordan", text: "well\nthe job pays", ms: 1500, fresh: true}];
out.msgs = {};
for (const a of ["open", "reflect", "deescalate", "rebalance", "checkin", "close", "respond", "manual",
                 "safety", "closing", "save"]) {
  out.msgs[a] = ux.counselMessage({action: a, reason: "why] it\nfired", partners: P, lines: a === "open" ? [] : win,
    sessionLines: lines, quiet: "Kim", dominant: "Jordan", voice: "Kim: energy +7 dB (up)"});
}
out.parsed = ux.parseCounselMessage(out.msgs.reflect);
out.notCounsel = ux.parseCounselMessage("[table: D&D 5e · asked]\nx");
const L = [{speaker: "Jordan", text: "1", affect: {rms_db: -20}}, {speaker: "Kim", text: "2", echo: true},
           {speaker: "Kim", text: "3", loud: true, affect: {rms_db: -25}}, {speaker: "Jordan", text: "4"}];
out.decide = ux.counselDecideLines(L, 2);
out.hist = ux.counselHistory(L, 2);
out.median = [ux.median([3, 1, 2]), ux.median([4, 1, 2, 3]), ux.median([])];
out.impact = [null, {plan: {}}, {plan: {other_channel_turns_dropped: 0}},
              {plan: {other_channel_turns_dropped: 1}}, {plan: {other_channel_turns_dropped: 3}}]
  .map(ux.counselDiscardImpact);
const now = 1_000_000_000_000;
out.recover = [ux.counselRecoverText({partners: ["Jordan", "Kim"], at: now - 7 * 60000}, now),
               ux.counselRecoverText({partners: [], at: now - 3 * 3600000}, now),
               ux.counselRecoverText(null, now)];
process.stdout.write(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_counselor_helpers():
    o = _run()
    assert o["addr"] == [True, True, True, False, False, True]
    assert [x["ms"] for x in o["split"]] == [3000, 1000]
    assert o["base"] == ["Jordan", "Jordan", "", "Kim"]
    assert o["talk"]["total"] == 80000 and o["talk"]["per"]["Jordan"]["share"] == 0.75
    assert o["talkText"] == "Jordan 1m00s (75%), Kim 20s (25%)"
    m = o["msgs"]
    for a, text in m.items():
        head, note = text.split("\n")[:2]
        assert head.startswith(f"[counsel: {a}"), a
        for want in ("couples counselor", "never take sides", "by name", "1-3 short", "Ask rather than prescribe",
                     "PRIVATE SESSION", "do not write anything", "unless they explicitly ask you to save",
                     "abuse, threats", "individual resources", "never recite the numbers"):
            assert want in note, (a, want)
    assert "ground rules" in m["open"] and "what each of them wants to talk about" in m["open"]
    assert "mirror back" in m["reflect"] and "short pause" in m["deescalate"]
    assert "invite Kim" in m["rebalance"] and "criticising Jordan" in m["rebalance"]
    assert "Do NOT do a joint" in m["safety"] and "988" in m["safety"] and "1-800-799-7233" in m["safety"]
    assert "what each of them said they need" in m["closing"] and "agreements" in m["closing"]
    assert "explicitly asked to save" in m["save"] and "No transcript" in m["save"]
    stats = m["reflect"].split("\n")[2]
    assert stats.startswith("(Talk time this session: Jordan 1m00s (75%), Kim 20s (25%).")
    assert "Voice, vs each person's own usual: Kim: energy +7 dB up ." in stats or "Kim: energy +7 dB up" in stats
    assert "Why now: why it fired." in stats
    assert m["reflect"].split("\n")[3:] == ["Kim: I feel alone", "Jordan: well the job pays"]
    assert o["parsed"] == {"action": "reflect", "label": "reflect", "reason": "why it fired",
                           "lines": [{"speaker": "Kim", "text": "I feel alone"},
                                     {"speaker": "Jordan", "text": "well the job pays"}]}
    assert o["notCounsel"] is None
    assert [(x["text"], x["fresh"]) for x in o["decide"]] == [("1", False), ("3", True), ("4", True)]
    assert o["decide"][1]["loud"] is True and o["decide"][0]["affect"] == {"rms_db": -20}
    assert o["hist"] == [{"speaker": "Jordan", "affect": {"rms_db": -20}}]
    assert o["median"] == [2, 2.5, None]


def test_discard_impact_and_recover_text():
    o = _run()
    unknown, noplan, none, one, three = o["impact"]
    assert unknown["others"] is None and unknown["confirm"] and "Any other messages" in unknown["text"]
    assert noplan["others"] is None and noplan["confirm"]
    assert none == {"others": 0, "confirm": False, "text": ""}
    assert one["others"] == 1 and one["text"].startswith("1 other message Alice received") and " is also" in one["text"]
    assert three["others"] == 3 and three["text"].startswith("3 other messages") and " are also dropped" in three["text"]
    assert "Signal" in three["text"] and "can't keep what came in between" in three["text"]
    a, b, c = o["recover"]
    assert a["head"] == "Unfinished counselor session (Jordan & Kim)"
    assert a["body"].startswith("It was started 7 min ago and never saved or discarded")
    assert "discarding it is recommended" in a["body"]
    assert b["head"] == "Unfinished counselor session" and "started 3 h ago" in b["body"]
    assert c["body"].startswith("It was never saved or discarded")


SESSION_SCRIPT = r"""
import * as ux from %(mod)s;
const out = {};
const win = [{speaker: "Jordan", text: "I feel stretched thin", ms: 3000, fresh: true},
             {speaker: "Unrecognized voice 2", text: "juice", ms: 500, fresh: true}];
out.solo = ux.counselMessage({action: "respond", partners: ["Jordan"], lines: win, sessionLines: win,
  voice: "Jordan: quieter (−4 dB), slower", mode: "solo", background: ["Unrecognized voice 2"]});
out.soloNoVoice = ux.counselMessage({action: "respond", partners: ["Jordan"], lines: win, mode: "solo"});
out.couple = ux.counselMessage({action: "respond", partners: ["Jordan", "Kim"], lines: win,
  voice: "voices near their usual levels", background: ["Unrecognized voice 2"]});
out.parsedSolo = ux.parseCounselMessage(out.solo);
out.dir = ["Sounds hard. [[counsel:solo]]", "ok [[counsel:couple]] [[counsel:solo]]", "plain", "x [[counsel:nope]]"]
  .map(ux.counselDirective);
out.strip = ["Sounds hard. [[counsel:solo]]", "Sounds hard. [[coun", "Sounds hard. [[counsel:sol", "a [b] c", "plain"]
  .map(ux.stripCounselDirectives);
out.tts = ux.ttsSource("Take your time. [[counsel:solo]]");
out.voices = ux.counselVoices([{speaker: "Jordan", ms: 1000}, {speaker: "Jordan?", ms: 500},
  {speaker: "Unrecognized voice 2", ms: 300}, {speaker: "Kim", ms: 9, echo: true}, {speaker: "(overlapping)", ms: 5}]);
process.stdout.write(JSON.stringify(out));
"""


def test_counselor_session_helpers():
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SESSION_SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    solo = o["solo"]
    assert solo.startswith("[counsel: respond]\n(Counselor mode, 1:1: you're sitting with Jordan as their therapist")
    assert "Voice, vs their own usual: Jordan: quieter" in solo        # the voice line reaches Speaking
    assert "[[counsel:solo]]" in solo and "[[counsel:couple]]" in solo  # marker documented
    assert "\nOther voice (possibly a child): juice" in solo and "Unrecognized voice 2:" not in solo
    assert "Talk time this session: Jordan 3s (100%)" in solo            # background excluded
    assert "Voice, vs" not in o["soloNoVoice"]
    assert "couples counselor" in o["couple"] and "Voice, vs each person's own usual: voices near" in o["couple"]
    assert o["parsedSolo"]["action"] == "respond" and o["parsedSolo"]["lines"][0]["speaker"] == "Jordan"
    assert o["dir"] == ["solo", "solo", "", ""]
    assert o["strip"] == ["Sounds hard.", "Sounds hard.", "Sounds hard.", "a [b] c", "plain"]
    assert "counsel" not in o["tts"]
    assert o["voices"] == {"Jordan": {"n": 2, "ms": 1500}, "Unrecognized voice 2": {"n": 1, "ms": 300}}
