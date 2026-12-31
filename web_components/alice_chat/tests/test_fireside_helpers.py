"""Fireside mode pure helpers in ``src/chat-helpers.js`` (node)."""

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
            "malice", "Alice?"].map(ux.firesideAddressed);
out.split = ux.splitClipMs([{speaker: "Jordan", text: "one two three"}, {speaker: "Kim", text: "four"}], 4000);
out.base = ["Jordan?", "Jordan (overlapping)", "(overlapping)", "Kim"].map(ux.baseSpeaker);
const lines = [{speaker: "Jordan", text: "a", ms: 60000}, {speaker: "Kim?", text: "b", ms: 20000},
               {speaker: "(overlapping)", text: "c", ms: 5000}];
out.talk = ux.firesideTalk(lines, ["Jordan", "Kim"]);
out.talkText = ux.firesideTalkText(lines, ["Jordan", "Kim"]);
const P = ["Jordan", "Kim"];
const win = [{speaker: "Kim", text: "I feel alone", ms: 2000, fresh: true},
             {speaker: "Jordan", text: "well\nthe job pays", ms: 1500, fresh: true}];
out.msgs = {};
for (const a of ["open", "reflect", "deescalate", "rebalance", "checkin", "close", "respond", "manual",
                 "safety", "closing", "save"]) {
  out.msgs[a] = ux.firesideMessage({action: a, reason: "why] it\nfired", names: P, lines: a === "open" ? [] : win,
    sessionLines: lines, quiet: "Kim", dominant: "Jordan", voice: "Kim: energy +7 dB (up)"});
}
out.parsed = ux.parseFiresideMessage(out.msgs.reflect);
out.notFireside = ux.parseFiresideMessage("[table: D&D 5e · asked]\nx");
const L = [{speaker: "Jordan", text: "1", affect: {rms_db: -20}}, {speaker: "Kim", text: "2", echo: true},
           {speaker: "Kim", text: "3", loud: true, affect: {rms_db: -25}}, {speaker: "Jordan", text: "4"}];
out.decide = ux.firesideDecideLines(L, 2);
out.hist = ux.firesideHistory(L, 2);
out.median = [ux.median([3, 1, 2]), ux.median([4, 1, 2, 3]), ux.median([])];
out.impact = [null, {plan: {}}, {plan: {other_channel_turns_dropped: 0}},
              {plan: {other_channel_turns_dropped: 1}}, {plan: {other_channel_turns_dropped: 3}}]
  .map(ux.firesideDiscardImpact);
const now = 1_000_000_000_000;
out.recover = [ux.firesideRecoverText({names: ["Jordan", "Kim"], at: now - 7 * 60000}, now),
               ux.firesideRecoverText({names: [], at: now - 3 * 3600000}, now),
               ux.firesideRecoverText(null, now)];
process.stdout.write(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_fireside_helpers():
    o = _run()
    assert o["addr"] == [True, True, True, False, False, True]
    assert [x["ms"] for x in o["split"]] == [3000, 1000]
    assert o["base"] == ["Jordan", "Jordan", "", "Kim"]
    assert o["talk"]["total"] == 80000 and o["talk"]["per"]["Jordan"]["share"] == 0.75
    assert o["talkText"] == "Jordan 1m00s (75%), Kim 20s (25%)"
    m = o["msgs"]
    for a, text in m.items():
        head, note = text.split("\n")[:2]
        assert head.startswith(f"[fireside: {a}"), a
        for want in ("sitting in with Jordan and Kim", "mostly listen", "never take sides", "by name", "1-3 short", "Ask rather than prescribe",
                     "PRIVATE TALK", "do not write anything", "unless they explicitly ask you to save",
                     "Danger goes before everything", "name no hotline and no reason", "ask openly and calmly", "never recite the numbers"):
            assert want in note, (a, want)
    assert "ground rules" in m["open"] and "what each of them wants to talk about" in m["open"]
    assert "mirror back" in m["reflect"] and "short pause" in m["deescalate"]
    assert "invite Kim" in m["rebalance"] and "criticising Jordan" in m["rebalance"]
    assert "what each of them said they need" in m["closing"] and "agreements" in m["closing"]
    assert "explicitly asked to save" in m["save"] and "No transcript" in m["save"]
    stats = m["reflect"].split("\n")[2]
    assert stats.startswith("(Talk time so far: Jordan 1m00s (75%), Kim 20s (25%).")
    assert "Voice, vs each person's own usual: Kim: energy +7 dB up ." in stats or "Kim: energy +7 dB up" in stats
    assert "Why now: why it fired." in stats
    assert m["reflect"].split("\n")[3:] == ["Kim: I feel alone", "Jordan: well the job pays"]
    assert o["parsed"] == {"action": "reflect", "label": "what she heard", "reason": "why it fired",
                           "lines": [{"speaker": "Kim", "text": "I feel alone"},
                                     {"speaker": "Jordan", "text": "well the job pays"}]}
    assert o["notFireside"] is None
    assert [(x["text"], x["fresh"]) for x in o["decide"]] == [("1", False), ("3", True), ("4", True)]
    assert o["decide"][1]["loud"] is True and o["decide"][0]["affect"] == {"rms_db": -20}
    assert o["hist"] == [{"speaker": "Jordan", "affect": {"rms_db": -20}}]
    assert o["median"] == [2, 2.5, None]


SAFETY_SCRIPT = r"""
import * as ux from %(mod)s;
const out = {};
const lines = [{speaker: "Ann", text: "words", ms: 1000, fresh: true}];
for (const kind of ["self", "partner", "child", "other", "none"]) {
  for (const mode of ["group", "solo", "auto"]) {
    out[`${kind}-${mode}`] = ux.firesideMessage({action: "safety", reason: "someone is afraid", mode,
      names: mode === "solo" ? ["Ann"] : ["Ann", "Ben"], lines, danger: kind === "none" ? null : {kind, also: []}});
  }
}
out.asked = ux.firesideMessage({action: "safety", names: ["Ann", "Ben"], lines, asked: true, danger: {kind: "partner", also: []}});
out.also = ux.firesideMessage({action: "safety", names: ["Ann", "Ben"], lines, danger: {kind: "child", also: ["partner", "self"]}});
out.parsed = ux.parseFiresideMessage(out["partner-group"]);
out.open = ux.firesideMessage({action: "open", names: ["Ann", "Ben"], mode: "auto"});
process.stdout.write(JSON.stringify(out));
"""


def test_a_safety_turn_by_kind_and_by_who_can_hear():
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SAFETY_SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)

    def move(k):
        return o[k].split("SAFETY, this goes before anything else. ")[1]

    for k in ("partner-group", "partner-auto"):     # "auto": not known yet that the other one isn't there
        t = move(k)
        assert "I'd like us to stop here for today." in t and "a word alone" in t
        assert "do NOT name a hotline" in t and "do NOT say why" in t
        # The number only for later, alone, and after asking whether it's safe.
        assert t.index("clearly alone with you") < t.index("safe to talk") < t.index("800-799-7233")
    alone = move("partner-solo")
    assert alone.index("is it safe to talk") < alone.index("800-799-7233") and "START to 88788" in alone
    assert "stop here for today" not in alone and "988" not in alone.replace("88788", "")
    for mode in ("group", "solo"):
        assert "Are you thinking about killing yourself?" in move(f"self-{mode}") and "988" in move(f"self-{mode}")
        assert "800-422-4453" in move(f"child-{mode}") and "911" in move(f"child-{mode}")
        assert "800-799-7233" not in move(f"self-{mode}") + move(f"child-{mode}") + move(f"other-{mode}")
        assert "never a list" in move(f"self-{mode}")
    # Kind unknown: careful, as if it could be between the two.
    assert "no hotline while both can hear" in move("none-group")
    assert "answer it briefly in this same turn, as far as that gives nothing away" in o["asked"]
    assert "asked you something" not in o["partner-group"]
    assert "don't say so and name no abuse hotline while both can hear" in o["also"] and "ask openly about that too" in o["also"]
    # The bubble is on a screen both can see.
    assert o["partner-group"].startswith("[fireside: safety]\n") and "someone is afraid" not in o["partner-group"]
    assert o["parsed"]["label"] == "a pause" and o["parsed"]["reason"] == ""
    assert "name no hotline and no reason" in o["open"]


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
    assert a["head"] == "Unfinished talk (Jordan & Kim)"
    assert a["body"].startswith("It was started 7 min ago and never saved or discarded")
    assert "discarding it is recommended" in a["body"]
    assert b["head"] == "Unfinished talk" and "started 3 h ago" in b["body"]
    assert c["body"].startswith("It was never saved or discarded")


SESSION_SCRIPT = r"""
import * as ux from %(mod)s;
const out = {};
const win = [{speaker: "Jordan", text: "I feel stretched thin", ms: 3000, fresh: true},
             {speaker: "Unrecognized voice 2", text: "juice", ms: 500, fresh: true}];
out.solo = ux.firesideMessage({action: "respond", names: ["Jordan"], lines: win, sessionLines: win,
  voice: "Jordan: quieter (−4 dB), slower", mode: "solo", background: ["Unrecognized voice 2"]});
out.soloNoVoice = ux.firesideMessage({action: "respond", names: ["Jordan"], lines: win, mode: "solo"});
out.group = ux.firesideMessage({action: "respond", names: ["Jordan", "Kim"], lines: win,
  voice: "voices near their usual levels", background: ["Unrecognized voice 2"]});
out.parsedSolo = ux.parseFiresideMessage(out.solo);
out.dir = ["Sounds hard. [[fireside:solo]]", "ok [[fireside:group]] [[fireside:solo]]", "plain", "x [[fireside:nope]]"]
  .map(ux.firesideDirective);
out.strip = ["Sounds hard. [[fireside:solo]]", "Sounds hard. [[fire", "Sounds hard. [[fireside:sol", "a [b] c", "plain"]
  .map(ux.stripFiresideDirectives);
out.tts = ux.ttsSource("Take your time. [[fireside:solo]]");
const store = (o) => ({length: Object.keys(o).length, key: (i) => Object.keys(o)[i], getItem: (k) => o[k]});
out.open = ux.openTalks(store({"alice-chat:fireside-open": '{"client_id":"a","at":1}',
  "alice-chat:earlier-open": '{"client_id":"b"}', "alice-chat:trace-open": "1", "alice-chat:bad-open": "{",
  "other:x-open": '{"client_id":"c"}'})).map(t => [t.key, t.client_id]);
out.openNone = [ux.openTalks(null), ux.openTalks(store({}))];
out.voices = ux.firesideVoices([{speaker: "Jordan", ms: 1000}, {speaker: "Jordan?", ms: 500},
  {speaker: "Unrecognized voice 2", ms: 300}, {speaker: "Kim", ms: 9, echo: true}, {speaker: "(overlapping)", ms: 5}]);
process.stdout.write(JSON.stringify(out));
"""


def test_fireside_session_helpers():
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SESSION_SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    solo = o["solo"]
    assert solo.startswith("[fireside: respond]\n(Fireside mode, 1:1: you're sitting with Jordan, listening")
    assert "Voice, vs their own usual: Jordan: quieter" in solo        # the voice line reaches Speaking
    assert "[[fireside:solo]]" in solo and "[[fireside:group]]" in solo  # marker documented
    assert "\nOther voice (possibly a child): juice" in solo and "Unrecognized voice 2:" not in solo
    assert "Talk time so far: Jordan 3s (100%)" in solo            # background excluded
    assert "Voice, vs" not in o["soloNoVoice"]
    assert "sitting in with Jordan and Kim" in o["group"] and "Voice, vs each person's own usual: voices near" in o["group"]
    assert o["parsedSolo"]["action"] == "respond" and o["parsedSolo"]["lines"][0]["speaker"] == "Jordan"
    assert o["dir"] == ["solo", "solo", "", ""]
    assert o["strip"] == ["Sounds hard.", "Sounds hard.", "Sounds hard.", "a [b] c", "plain"]
    assert "fireside" not in o["tts"]
    # A talk another version of the page left open is offered for discarding too.
    assert o["open"] == [["alice-chat:fireside-open", "a"], ["alice-chat:earlier-open", "b"]]
    assert o["openNone"] == [[], []]
    assert o["voices"] == {"Jordan": {"n": 2, "ms": 1500}, "Unrecognized voice 2": {"n": 1, "ms": 300}}
