"""Conversation-mode pure helpers in ``src/chat-helpers.js`` (node):
the energy VAD, the transcript safety gate, and sentence chunking of a
streaming reply for TTS."""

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
const F = 42.7;  // ms per 2048-sample frame at 48 kHz
// Run a dB sequence ([[db, frames], ...]) through the VAD; return events with frame index.
function run(seq, opts = {}) {
  let st = ux.vadInit(); const ev = []; let i = 0;
  for (const [db, n] of seq) for (let k = 0; k < n; k++, i++) {
    const r = ux.vadStep(st, db, F, opts); st = r.st;
    if (r.event) ev.push([r.event, i, Math.round(st.speechMs)]);
  }
  return ev;
}
out.basic = run([[-70, 40], [-25, 30], [-70, 30]]);
out.click = run([[-70, 40], [-20, 2], [-70, 30]]);                    // 85 ms click: no start
out.pause = run([[-70, 40], [-25, 20], [-68, 12], [-25, 20], [-70, 30]]); // 0.5 s gap: one utterance
out.fan = run([[-40, 200], [-38, 50]]);                               // steady noise becomes floor
out.fanSpeech = run([[-40, 200], [-20, 20], [-40, 30]]);
out.echoPlaying = run([[-70, 40], [-50, 30]], {playing: true});       // quiet echo while Alice talks
out.echoIdle = run([[-70, 40], [-50, 30]]);
out.bargeIn = run([[-70, 40], [-22, 30]], {playing: true});
out.bargeBlip = run([[-70, 40], [-22, 6], [-70, 30]], {playing: true});   // 256 ms over TTS: not sustained
out.echoLoud = run([[-70, 40], [-45, 60]], {playing: true});             // her own voice leaking at -45 dBFS
out.maxLen = run([[-70, 10], [-25, 400]], {maxMs: 5000}).map(e => e[0]);
out.db = [Math.round(ux.frameDb(new Float32Array(100).fill(0.1))), ux.frameDb(new Float32Array(10)) < -150];

const v = (t, ms) => ux.transcriptVerdict(t, {speechMs: ms}).action;
out.verdict = {
  allIn: v("All in. All in.", 700), allInPtt: ux.transcriptVerdict("All in. All in.").action,
  yesYes: v("yes yes yes", 900), hello: v("Hello.", 350), helloLong: v("Hello.", 800),
  yesShort: v("Yes.", 300), filler: v("Um, uh.", 900), dot: v(".", 900), empty: v("", 900),
  real: v("Turn off the kitchen lights", 1500), shortCmd: v("Stop that.", 700),
  repeatedLong: v("the the plan is the plan for the day ok", 3000),
};

// Streaming chunker: deltas fed as a draft grows == the chunks of the final text,
// and nothing is spoken twice or lost.
const reply = "Sure. Here's the plan for today, Jason. First the dentist at ten! Then a call " +
  "with Mike at three? After that you're free.\n\n```sh\nls -la. rm x.\n```\nThat's it.";
let next = 0; const streamed = [];
for (let n = 1; n <= reply.length; n += 7) {
  const r = ux.speakableChunks(reply.slice(0, n), next); next = r.next; streamed.push(...r.chunks);
}
const fin = ux.speakableChunks(reply, next, {final: true, first: next === 0});
streamed.push(...fin.chunks);
out.streamed = streamed;
out.whole = ux.speakableChunks(reply, 0, {final: true}).chunks;
out.first = ux.speakableChunks("Ok. Let me look that up for you now. More", 0).chunks;
out.short = ux.speakableChunks("Done.", 0, {final: true}).chunks;
out.partial = ux.speakableChunks("Working on", 0).chunks;
out.cp = ux.commonPrefixLen("abcdef", "abcxyz");
out.ios = [
  ux.pausesMicForPlayback({ua: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X)"}),
  ux.pausesMicForPlayback({hasAudioSession: true, maxTouchPoints: 5, ua: "Macintosh"}),   // iPadOS
  ux.pausesMicForPlayback({hasAudioSession: true, maxTouchPoints: 0, ua: "Macintosh"}),   // macOS Safari
  ux.pausesMicForPlayback({hasAudioSession: false, maxTouchPoints: 0, ua: "X11; Linux Chrome"}),
];
out.labels = ["listening", "hearing", "thinking", "speaking"].map(s => ux.convLabel(s));
out.labelSoft = [ux.convLabel("thinking", {soft: true}), ux.convLabel("pausing")];
out.md = ux.ttsSource("Here is **bold** and `ls` see [the doc](https://a.b/c) or https://q.r/s.\n- item one\n## Head\n```\nsecret\n```\ndone");
out.mdOpen = ux.ttsSource("Run:\n```sh\nrm -rf x. y");
out.consts = [ux.CONV_END_SILENCE_MS, ux.CONV_PREROLL_MS, ux.CONV_IDLE_MS];
console.log(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def o():
    return _run()


def test_vad_start_end_and_preroll_timing(o):
    (s, s_i, _), (e, e_i, speech) = o["basic"]
    assert (s, e) == ("start", "end")
    assert 40 <= s_i <= 44                      # ~120 ms onset after speech begins at frame 40
    assert 70 + 18 <= e_i <= 70 + 21            # ~800 ms of silence after speech ends at 70
    assert 1100 <= speech <= 1400               # ~30 frames voiced


def test_vad_ignores_clicks_and_bridges_short_pauses(o):
    assert o["click"] == []
    assert [e[0] for e in o["pause"]] == ["start", "end"]


def test_vad_adapts_to_steady_noise(o):
    assert o["fan"] == []
    assert [e[0] for e in o["fanSpeech"]] == ["start", "end"]


def test_vad_higher_bar_while_alice_speaks(o):
    assert o["echoPlaying"] == []               # residual echo can't barge in
    assert o["echoIdle"] and o["echoIdle"][0][0] == "start"
    assert o["bargeIn"] and o["bargeIn"][0][0] == "start"
    assert o["maxLen"][:2] == ["start", "end"]     # force-ended at maxMs
    assert o["db"] == [-20, True]


def test_transcript_safety_gate(o):
    v = o["verdict"]
    assert v["allIn"] == v["allInPtt"] == v["yesYes"] == "hold"
    assert v["hello"] == v["yesShort"] == "hold"            # too short to trust
    assert v["helloLong"] == v["shortCmd"] == v["real"] == v["repeatedLong"] == "send"
    assert v["filler"] == v["dot"] == v["empty"] == "drop"


def test_streaming_chunks_match_final_and_skip_code(o):
    # Streamed (sentence-at-a-time) and whole-reply chunking group
    # differently but say exactly the same words, nothing twice.
    norm = lambda xs: " ".join(" ".join(xs).split())
    assert norm(o["streamed"]) == norm(o["whole"])
    assert o["streamed"][0] == o["whole"][0]
    joined = " ".join(o["whole"])
    assert "rm x" not in joined and "(code omitted)" in joined and joined.endswith("That's it.")
    assert o["whole"][0] == "Sure. Here's the plan for today, Jason."   # first chunk ≥ 12 chars
    assert o["first"] == ["Ok. Let me look that up for you now."]
    assert o["short"] == ["Done."] and o["partial"] == []
    assert o["cp"] == 3


def test_barge_in_needs_sustained_speech_and_is_fast(o):
    # ≥300 ms of speech over the raised bar → start; stops TTS well inside 500 ms
    start = o["bargeIn"][0]
    assert start[0] == "start" and 300 <= (start[1] - 40 + 1) * 42.7 <= 500
    assert o["bargeBlip"] == [] and o["echoLoud"] == [] and o["echoPlaying"] == []


def test_ios_detection_and_labels(o):
    # pausesMicForPlayback is still used by push-to-talk; conversation mode
    # keeps the mic open on every platform now (barge-in on iOS too).
    assert o["ios"] == [True, True, False, False]
    assert o["labels"][0] == "Listening" and o["labels"][1].startswith("Hearing")
    assert o["labels"][2].startswith("Thinking") and o["labels"][3] == "Speaking · tap to stop"
    # a pause never reads like a send
    assert o["labelSoft"] == ["Thinking · keep talking to add more", "Listening · take your time"]
    end, pre, idle = o["consts"]
    assert 700 <= end <= 900 and pre >= 300 and idle == 120000


def test_tts_source_strips_markdown(o):
    assert o["md"] == "Here is bold and ls see the doc or (link).\nitem one\nHead\n\n(code omitted)\n\ndone"
    assert o["mdOpen"] == "Run:\n"
