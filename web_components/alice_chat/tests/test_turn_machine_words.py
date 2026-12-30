"""Word mode of the turn machine (streaming STT, 2026-12-20): the end of turn
counts from the last new non-filler word in the partial transcripts, never
from loudness. Breathing, a scream or room tone (sound, no words) must never
open, extend or reopen a turn. Table driven on an injected clock; ``P``
builds a ``partial`` event (word spans in ms on the same clock)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def P(at, words, covered=None, start=0, tail=0):
    """A partial at ``at``: ``words`` = [(word, start_ms, end_ms)], all
    committed; ``tail`` = real words heard but not yet committed."""
    return {"type": "partial", "at": at, "capture_start": start, "covered_at": at if covered is None else covered,
            "text": " ".join(w for w, _, _ in words), "tail": tail,
            "spans": [[s, e] for w, s, e in words if w.lower() not in ("uh", "um", "hmm")],
            "last": next((w.lower() for w, _, _ in reversed(words) if w.lower() not in ("uh", "um", "hmm")), "")}


END = 2500                       # TM_WORD_END_MS
TURN = [("turn", 100, 350), ("off", 400, 700)]
D = 700 + END                    # his turn's deadline: 3200
THE = ("the", 2900, 3050)        # after a 2.2 s pause (< END)


def said(to=2800):
    """He says "turn off" (last word ends at 700); partials every 400 ms until ``to``."""
    return [{"type": "vad_start", "at": 0}, *[P(t, TURN) for t in range(800, to + 1, 400)]]


# Sent and spoken: "Turn off." went at 3400, Alice's reply plays from 4100.
REPLYING = [*said(), {"type": "fire", "at": D},
            {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.", "speaker": "jason",
             "confidence": "high"},
            {"type": "reply_arrived", "at": 4000, "kind": "reply", "key": "r1"}, {"type": "tts_started", "at": 4100}]

SCENARIOS: dict[str, list[dict]] = {
    # A sound (a breath, the room) is on when she begins; he goes on into words over her voice.
    "sound_before_her_voice": [
        *REPLYING[:-2], {"type": "vad_start", "at": 3900}, *REPLYING[-2:],
        P(4400, [], start=3900), P(4700, [("wait", 4450, 4650)], start=3900),
        P(4800, [("wait", 4450, 4650), ("no", 4700, 4790)], start=3900), {"type": "fire", "at": 4900},
    ],
    # …and only agreement: she goes on.
    "sound_before_her_voice_okay": [
        *REPLYING[:-2], {"type": "vad_start", "at": 3900}, *REPLYING[-2:],
        *[{**P(t, [("okay", 4450, 4650)], start=3900), "busy": True} for t in (4700, 4800)], {"type": "vad_end", "at": 4700},
        P(5200, [("okay", 4450, 4650)], start=3900),
        {"type": "clip_transcribed", "at": 5400, "capture_start": 3900, "text": "Okay.", "speaker": "short", "confidence": "none"},
    ],
    # Required: 10 s of noise after his words (breath, baby, hiss: the VAD
    # stays in speech, no vad_end, the transcript gains no word).
    "noise_10s_after_speech": [
        {"type": "vad_start", "at": 0}, P(400, TURN[:1]), P(800, TURN), {"type": "snap", "at": 900},
        *[P(t, TURN) for t in range(1200, 3001, 400)],
        {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off the lights.",
         "speaker": "jason", "confidence": "high", "token": "t1"},
        *[P(t, TURN) for t in range(3600, 10801, 400)],
        {"type": "fire", "at": 12000},
    ],
    # Required: 10 s of noise and nothing else. No word, so no turn at all.
    "noise_10s_only": [
        {"type": "vad_start", "at": 0},
        *[P(t, []) for t in range(400, 5601, 400)], {"type": "snap", "at": 5700},
        *[P(t, []) for t in range(6000, 10001, 400)],
        {"type": "fire", "at": 12000},
    ],
    # A scream after he stopped: the VAD toggles on and off, no words.
    "scream_does_not_extend": [
        {"type": "vad_start", "at": 0},
        P(400, TURN[:1]), P(800, TURN),
        {"type": "vad_end", "at": 900}, {"type": "vad_start", "at": 1000},
        P(1200, TURN), {"type": "vad_end", "at": 1500}, {"type": "vad_start", "at": 1550},
        *[P(t, TURN) for t in range(1600, 3001, 400)],
        {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3350, "capture_start": 0, "text": "Turn off.",
         "speaker": "jason", "confidence": "high"},
    ],
    # Required: a 2.2 s pause mid-sentence (< END) doesn't end his turn.
    "mid_sentence_pause": [
        *said(2800), {"type": "fire", "at": 3000},
        P(3150, TURN + [THE]),
        P(3550, TURN + [THE, ("lights", 3100, 3400)]),
        {"type": "fire", "at": 4000}, {"type": "snap", "at": 4000},
        *[P(t, TURN + [THE, ("lights", 3100, 3400)]) for t in range(4000, 5601, 400)],
        {"type": "fire", "at": 6000},
    ],
    # The same pause, but "the" is still uncommitted when 3200 comes: held
    # one pass, then committed.
    "pending_tail_holds": [
        *said(2800), P(3150, TURN, tail=1), {"type": "fire", "at": D},
        P(3550, TURN + [THE]),
        *[P(t, TURN + [THE]) for t in range(3950, 5201, 400)],
        {"type": "fire", "at": 6000},
    ],
    # A tail that never commits (flickering noise) holds at most TM_TAIL_GRACE_MS.
    "pending_tail_bounded": [
        *said(2800), *[P(t, TURN, tail=1) for t in range(3150, 4800, 400)],
        {"type": "fire", "at": D},
    ],
    "fillers_do_not_extend": [
        {"type": "vad_start", "at": 0},
        P(800, TURN), P(1600, TURN + [("uh", 1300, 1500)]),
        *[P(t, TURN + [("uh", 1300, 1500), ("um", 1700, 1900)]) for t in range(2000, 3001, 400)],
        {"type": "fire", "at": D},
    ],
    "transcript_lag_waits": [
        {"type": "vad_start", "at": 0},
        P(800, TURN),
        P(1300, TURN, covered=1200),                          # the recogniser is behind
        {"type": "fire", "at": D},                            # covered 1200 < 3200 - 600: wait
        P(3350, TURN, covered=3300),
    ],
    "wordless_never_opens": [
        {"type": "vad_start", "at": 0},
        P(400, []), {"type": "snap", "at": 500}, P(800, []), P(1200, []),
        {"type": "vad_end", "at": 1300},
        P(1600, []),                                           # caught up 300 ms past the quiet
        {"type": "snap", "at": 1700},
    ],
    "breathing_while_thinking_never_supersedes": [
        *said(), {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.",
         "speaker": "jason", "confidence": "high"},
        {"type": "vad_start", "at": 4000},
        P(4400, [], start=4000), P(4800, [], start=4000), {"type": "vad_end", "at": 5000},
        P(5400, [], start=4000),
        {"type": "reply_arrived", "at": 6000, "kind": "reply", "key": "r1"},
    ],
    # A breath that began right after his turn ended, still going.
    "breath_at_deadline_does_not_hold_send": [
        *said(), {"type": "fire", "at": D},
        {"type": "vad_start", "at": 3250},                    # after finalize: a new (wordless) stream
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.",
         "speaker": "jason", "confidence": "high"},
        P(3700, [], start=3250), {"type": "vad_end", "at": 3900}, P(4300, [], start=3250),
        {"type": "reply_arrived", "at": 5000, "kind": "reply", "key": "r1"},
    ],
    "words_while_thinking": [
        *said(), {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.",
         "speaker": "jason", "confidence": "high", "token": "t1"},
        {"type": "vad_start", "at": 4000},
        P(4400, [("and", 4050, 4200), ("the", 4250, 4350)], start=4000),
        *[P(t, [("and", 4050, 4200), ("the", 4250, 4350), ("fan", 4400, 4700)], start=4000)
          for t in range(4800, 6801, 400)],
        {"type": "fire", "at": 7200},
        {"type": "clip_transcribed", "at": 7400, "capture_start": 4000, "text": "And the fan.",
         "speaker": "jason", "confidence": "high", "token": "t2"},
    ],
    "barge_by_words": [
        *REPLYING, {"type": "vad_start", "at": 6000},
        P(6400, [("wait", 6100, 6350)], start=6000), P(6500, [("wait", 6100, 6350)], start=6000),
    ],
    **{f"over_her_{name}": [
        *REPLYING, {"type": "interrupt", "is": how}, {"type": "vad_start", "at": 6000, "voice": voice},
        *[P(6300 + 100 * n, [(w, 6100 + 100 * i, 6190 + 100 * i) for i, w in enumerate(heard.split())], start=6000)
          for n, heard in enumerate(looks)],
        *([{"type": "vad_end", "at": 6900}, P(7300, [(w, 6100, 6200) for w in looks[-1].split()], start=6000)] if ends else []),
    ] for name, how, voice, looks, ends in (
        ("one_word", "word", True, ["", "to", "tuesday", "tuesday is"], False),
        ("misheard_once", "word", True, ["folks", "okay", "okay"], False),
        ("two_words", "words:2", True, ["tuesday", "tuesday", "tuesday is", "tuesday is better"], False),
        ("unknown_setting", "loud", True, ["tuesday", "tuesday"], False),
        ("a_noise", "voice", False, ["", ""], True),
        ("a_voice", "voice", True, ["", "tuesday", "tuesday"], False),
        ("a_voice_no_words", "voice", True, ["", ""], True),
    )},
    "one_short_word": [
        *REPLYING, {"type": "vad_start", "at": 6000},
        *[{**P(t, [("why", 6100, 6300)], start=6000), "spans": [], "tail": 1} for t in (6400, 6500)],
        {"type": "vad_end", "at": 6350}, {**P(6800, [("why", 6100, 6300)], start=6000), "spans": [], "tail": 1},
        {"type": "clip_transcribed", "at": 7000, "capture_start": 6000, "text": "Why?", "speaker": "jason",
         "confidence": "high", "token": "t9"}, {"type": "fire", "at": 9900},
    ],
    "barge_breathing_restores": [
        *REPLYING, {"type": "vad_start", "at": 6000},
        P(6400, [], start=6000), {"type": "vad_end", "at": 6500}, P(6800, [], start=6000),
    ],
    "barge_backchannel_word_final_rejects": [
        *REPLYING, {"type": "vad_start", "at": 6000},
        P(6400, [("yeah", 6100, 6300)], start=6000), {"type": "vad_end", "at": 6450},
        P(6800, [("yeah", 6100, 6300)], start=6000),
        {"type": "clip_transcribed", "at": 7000, "capture_start": 6000, "text": "Yeah.", "speaker": "jason",
         "confidence": "high", "clip": "c9"},
    ],
    "max_turn_cap": [
        {"type": "vad_start", "at": 0},
        *[P(t, [("w", s, s + 200) for s in range(0, t - 200, 300)]) for t in range(400, 62001, 400)],
        {"type": "fire", "at": 62000},
    ],
    # "off" first timed at the buffer's end (late), then re-timed earlier.
    "retimed_last_word": [
        {"type": "vad_start", "at": 0},
        P(800, [("turn", 100, 350), ("off", 400, 780)]),
        *[P(t, [("turn", 100, 350), ("off", 400, 620)]) for t in range(1200, 2801, 400)],
        {"type": "fire", "at": 3300},
    ],
    # A new short word ending before the late estimate of the previous one.
    "new_word_counted_by_count": [
        {"type": "vad_start", "at": 0},
        P(800, [("turn", 100, 350), ("off", 400, 780)]),
        *[P(t, [("turn", 100, 350), ("off", 400, 500), ("now", 560, 760)]) for t in range(1200, 2801, 400)],
        {"type": "fire", "at": 3300},
    ],
    # Live 2026-12-21 19:51: his turn went out, he carried on ("off now" in
    # the partials confirms a supersede), the final pass of that stream adds
    # no word ("Turn off."), so the turn is unsuperseded — while a breath has
    # already opened the next stream. That stream must be closed, or every
    # later word goes into it and nothing is heard again.
    "words_that_were_none": [
        *said(), {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.", "speaker": "jason",
         "confidence": "high"},
        {"type": "vad_start", "at": 3600},
        P(4000, [("off", 3700, 3800), ("now", 3850, 3950)], start=3600),
        {"type": "vad_end", "at": 4100},
        *[P(t, [("off", 3700, 3800), ("now", 3850, 3950)], start=3600) for t in range(4400, 6401, 400)],
        {"type": "fire", "at": 6450},
        {"type": "vad_start", "at": 6600}, P(7000, [], start=6600),
        {"type": "clip_transcribed", "at": 7100, "capture_start": 3600, "text": "", "noise": True},
        P(7400, [], start=6600), {"type": "vad_end", "at": 7000}, P(7800, [], start=6600),
    ],
    # A probe whose final pass is noise is rejected while the next stream
    # (more sound) is already open: that stream goes too, and is closed.
    "rejected_probe_closes_open_stream": [
        *said(), {"type": "fire", "at": D},
        {"type": "clip_transcribed", "at": 3400, "capture_start": 0, "text": "Turn off.", "speaker": "jason",
         "confidence": "high"},
        {"type": "vad_start", "at": 3600},
        P(4000, [("yeah", 3700, 3900)], start=3600), {"type": "vad_end", "at": 4000},
        P(4400, [("yeah", 3700, 3900)], start=3600),
        {"type": "vad_start", "at": 4500},
        {"type": "clip_transcribed", "at": 4700, "capture_start": 3600, "text": "", "noise": True},
    ],
    # The caller can tell a voice from a noise (a phone call). It began again before the
    # deadline: the words may still come…
    "voice_goes_on": [
        *said(2800), {"type": "window_elapsed", "at": 3100, "voice_since": 3000, "quiet_since": None},
        {"type": "fire", "at": D}, P(3300, TURN), P(3700, [*TURN, ("now", 3050, 3300)]),
        {"type": "window_elapsed", "at": 3900, "voice_since": None, "quiet_since": 3500}, P(4000, [*TURN, ("now", 3050, 3300)]),
        {"type": "fire", "at": 6000},
    ],
    # …but not for ever, and a voice that was there all the time (a TV) holds nothing.
    "voice_without_words": [
        *said(2800), {"type": "window_elapsed", "at": 3100, "voice_since": 3000, "quiet_since": None},
        *[P(t, TURN) for t in range(3200, 4401, 400)], {"type": "fire", "at": 5000},
    ],
    "voice_all_the_time": [
        {"type": "window_elapsed", "at": 0, "voice_since": 0, "quiet_since": None}, *said(2800), {"type": "fire", "at": D}],
    # He is known to be quiet since 750: a transcript as far as that is enough.
    "known_silence": [
        {"type": "vad_start", "at": 0}, P(950, TURN),
        {"type": "window_elapsed", "at": 960, "voice_since": None, "quiet_since": 750}, {"type": "fire", "at": D}],
    "stream_lost_falls_back": [
        {"type": "vad_start", "at": 0}, P(800, TURN),
        {"type": "stream_lost", "at": 900},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Turn off.", "speaker": "jason",
         "confidence": "high"},
        {"type": "fire", "at": 6000},
    ],
}

SCRIPT = r"""
const tm = await import(%(mod)s);
const scen = %(scen)s;
const out = {};
for (const [name, evs] of Object.entries(scen)) {
  let st = tm.tmInit({at: 0, words: true});
  const fx = [];
  const snaps = [];
  let armed = [];
  const run = (ev) => {
    const r = tm.tmStep(st, ev); st = r.st;
    for (const e of r.effects) {
      if (e.do === "arm") armed.push(e.at);
      fx.push({...e, _at: ev.at, _ev: ev.type});
    }
  };
  for (const ev of evs) {
    if (ev.type === "interrupt") { st = {...st, interrupt: ev.is}; continue; }
    if (ev.type === "fire") {
      const due = armed.filter(a => a <= ev.at).sort((a, b) => a - b);
      armed = armed.filter(a => a > ev.at);
      for (const a of due) run({type: "window_elapsed", at: a});
      continue;
    }
    if (ev.type === "snap") { snaps.push({floor: tm.tmFloor(st), canSpeak: tm.tmCanSpeak(st), hearing: tm.tmHearing(st),
                                           alice: st.alice.state, utt: st.utt && st.utt.status,
                                           deadline: st.utt && st.utt.deadline}); continue; }
    run(ev);
  }
  out[name] = {fx, snaps, alice: st.alice.state, floor: tm.tmFloor(st), utt: st.utt && st.utt.status,
               turns: st.turns, words: st.words, tentative: st.tentative,
               pauses: Object.fromEntries(Object.entries(st.speakers).map(([k, v]) => [k, v.pauses]))};
}
out.partialEvent = tm.tmPartialEvent(
  {text: "uh turn off", words: [["uh", 0.1, 0.2], ["turn", 0.3, 0.5], ["off", 0.6, 0.9]], audio_ms: 1200},
  {start: 5000, t0: 4500});
out.partialStable = tm.tmPartialEvent(
  {text: "turn off the um", words: [["turn", 0.3, 0.5], ["off", 0.6, 0.9], ["the", 1.0, 1.1], ["um", 1.2, 1.3]],
   stable: 2, stable_ms: 1000, audio_ms: 1400},
  {start: 5000, t0: 4500});
out.wordEndMs = tm.TM_WORD_END_MS;
out.fillers = ["uh", "Um,", "hmm.", "turn", "", "Okay"].map(tm.tmIsFiller);
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def out() -> dict:
    mod = json.dumps((SRC / "turn-machine.js").as_uri())
    script = SCRIPT % {"mod": mod, "scen": json.dumps(SCENARIOS)}
    r = subprocess.run(["node", "--input-type=module"], input=script,
                       capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _fx(o, kind):
    return [e for e in o["fx"] if e["do"] == kind]


def _fx(o, kind):
    return [e for e in o["fx"] if e["do"] == kind]


def test_words_that_were_none_leave_no_stream_open(out):
    o = out["words_that_were_none"]
    assert len(_fx(o, "cut")) == 1 and len(_fx(o, "go_on")) == 1
    assert len(_fx(o, "send")) == 1                              # the earlier turn stands
    assert [e["capture_start"] for e in _fx(o, "cancel_stream")] == [6600]
    assert o["utt"] is None and o["alice"] == "thinking"


def test_agreement_while_she_thinks_leaves_no_stream_open(out):
    o = out["rejected_probe_closes_open_stream"]
    assert len(_fx(o, "send")) == 1 and not _fx(o, "cut")
    assert _fx(o, "finalize")[-1]["_at"] == 4400                 # decided as soon as he is quiet


# Model of alice-chat's stream bookkeeping (_convPcmWords / _convFinalize /
# _convCancelStream): a stream opens on vad_start when none is open and is
# forgotten only on finalize / cancel_stream. Random event sequences must
# never leave the client's open stream untracked by the machine, or the
# machine waiting on a stream the client doesn't have — either way
# conversation mode would go deaf.
FUZZ = r"""
const tm = await import(%(mod)s);
let seed = 1;
const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
const pick = (xs) => xs[Math.floor(rnd() * xs.length)];
const WORDS = ["turn", "off", "the", "lights", "so", "and", "please", "yeah"];
const bad = [];
for (let s = 1; s <= %(runs)d && bad.length < 3; s++) {
  seed = s;
  let st = tm.tmInit({words: true}), t = 0, stream = null, replies = 0;
  const finals = [], trace = [];
  const apply = (ev) => {
    const r = tm.tmStep(st, ev); st = r.st;
    trace.push(ev.type + "@" + ev.at + ":" + r.effects.map(e => e.do).join(","));
    for (const e of r.effects) {
      if (e.do === "finalize" && stream && stream.start === e.capture_start) { finals.push(stream); stream = null; }
      if (e.do === "cancel_stream" && stream && stream.start === e.capture_start) stream = null;
    }
  };
  for (let i = 0; i < 60; i++) {
    t += Math.round(100 + rnd() * 900);
    const k = rnd();
    if (k < 0.18) { if (!stream) stream = {start: t, words: []}; apply({type: "vad_start", at: t}); }
    else if (k < 0.3) apply({type: "vad_end", at: t});
    else if (k < 0.55) {
      if (stream) {
        if (rnd() < 0.5) stream.words.push([t - 300, t - 100]);
        apply({type: "partial", at: t, capture_start: stream.start, text: stream.words.map(() => pick(WORDS)).join(" "),
               spans: stream.words, last: stream.words.length ? pick(WORDS) : "", tail: rnd() < 0.2 ? 1 : 0,
               covered_at: t - 100});
      }
    } else if (k < 0.68) {
      if (finals.length) {
        const f = finals.shift(), noise = rnd() < 0.3;
        apply({type: "clip_transcribed", at: t, capture_start: f.start, noise,
               text: noise ? "" : pick(["I suppose.", "turn off the lights", "and the fan please", "so"]),
               speaker: pick(["jason", "short", "unknown"]), confidence: pick(["high", "none", "low"])});
      }
    } else if (k < 0.8) apply({type: "window_elapsed", at: t});
    else if (k < 0.88) apply({type: "reply_arrived", at: t, kind: "reply", key: "r" + (++replies)});
    else if (k < 0.93) apply({type: "tts_started", at: t});
    else apply({type: "tts_ended", at: t});
    const open = st.utt ? st.utt.clips.filter(c => c.streaming && !c.finalizing).map(c => c.start) : [];
    const want = stream ? [stream.start] : [];
    if (JSON.stringify(open) !== JSON.stringify(want)
        || (stream && !tm.tmStreamOpen(st, stream.start))) {
      bad.push({seed: s, client: want, machine: open, trace: trace.slice(-6)});
      break;
    }
  }
}
console.log(JSON.stringify(bad));
"""


def test_client_stream_and_machine_never_disagree():
    mod = json.dumps((SRC / "turn-machine.js").as_uri())
    r = subprocess.run(["node", "--input-type=module"], input=FUZZ % {"mod": mod, "runs": 3000},
                       capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []


def test_window_is_the_one_constant(out):
    assert out["wordEndMs"] == END == 2500


def test_noise_for_10s_after_speech_adds_no_words_and_no_extension(out):
    o = out["noise_10s_after_speech"]
    assert {a["at"] for a in _fx(o, "arm") if a["_at"] >= 800} == {D}   # never moved by the noise
    f = _fx(o, "finalize")
    assert len(f) == 1 and f[0]["_at"] == D                   # last word 700 + 2500
    s = _fx(o, "send")
    assert len(s) == 1 and s[0]["_at"] == 3400 and s[0]["text"] == "Turn off the lights."
    assert o["snaps"][0]["floor"] == "you" and o["snaps"][0]["hearing"] is True
    live = [b for b in _fx(o, "bubble") if b["status"] == "hearing"]
    assert live and live[-1]["text"] == "turn off"            # his words, live in the bubble
    assert all(b["text"] in ("", "turn", "turn off", "Turn off the lights.") for b in _fx(o, "bubble"))


def test_noise_only_for_10s_never_makes_a_turn(out):
    o = out["noise_10s_only"]
    assert not _fx(o, "send") and not _fx(o, "finalize") and not _fx(o, "arm")
    assert not [b for b in _fx(o, "bubble") if b["status"] != "dropped"]
    c = _fx(o, "cancel_stream")
    assert len(c) == 1 and c[0]["why"] == "long" and c[0]["_at"] == 6000
    assert o["snaps"][0]["floor"] == ""


def test_scream_does_not_extend_the_turn(out):
    o = out["scream_does_not_extend"]
    assert [e["_at"] for e in _fx(o, "finalize")] == [D]
    assert [e["_at"] for e in _fx(o, "send")] == [3350]
    assert all(a["at"] == D for a in _fx(o, "arm") if a["_at"] >= 800)   # VAD toggles never re-armed it


def test_speech_then_no_new_words_for_2_5s_ends_the_turn(out):
    o = out["fillers_do_not_extend"]                           # (fillers after it aren't new words)
    assert [e["_at"] for e in _fx(o, "finalize")] == [700 + 2500]


def test_mid_sentence_pause_under_2_5s_does_not_end_it(out):
    o = out["mid_sentence_pause"]
    assert [e["_at"] for e in _fx(o, "finalize")] == [3400 + END]
    assert o["snaps"][0]["deadline"] == 3400 + END and o["snaps"][0]["utt"] == "open"


def test_uncommitted_word_holds_the_end_one_pass(out):
    o = out["pending_tail_holds"]
    assert [e["_at"] for e in _fx(o, "finalize")] == [3050 + END]


def test_uncommitted_noise_holds_at_most_the_grace(out):
    o = out["pending_tail_bounded"]
    assert [e["_at"] for e in _fx(o, "finalize")] == [4350]      # first partial ≥ 3200 + 1000


def test_end_waits_for_the_transcript_to_catch_up(out):
    f = _fx(out["transcript_lag_waits"], "finalize")
    assert len(f) == 1 and f[0]["_at"] == 3350


def test_a_voice_that_goes_on_holds_the_end_until_its_words_are_known(out):
    assert [e["_at"] for e in _fx(out["voice_goes_on"], "finalize")] == [3300 + END]
    assert [e["_at"] for e in _fx(out["voice_without_words"], "finalize")] == [D + 1500]
    assert [e["_at"] for e in _fx(out["voice_all_the_time"], "finalize")] == [D]


def test_a_known_silence_needs_no_further_pass(out):
    assert [e["_at"] for e in _fx(out["known_silence"], "finalize")] == [D]


def test_wordless_stream_never_opens_a_turn(out):
    o = out["wordless_never_opens"]
    assert not _fx(o, "send") and not _fx(o, "finalize")
    assert not [b for b in _fx(o, "bubble") if b["status"] != "dropped"]   # never a visible bubble
    c = _fx(o, "cancel_stream")
    assert len(c) == 1 and c[0]["_at"] == 1600 and c[0]["why"] == "quiet"
    assert o["snaps"][0]["floor"] == "" and o["snaps"][0]["canSpeak"] is True   # a breath is no floor
    assert o["utt"] is None


def test_breathing_while_thinking_never_supersedes(out):
    o = out["breathing_while_thinking_never_supersedes"]
    assert len(_fx(o, "send")) == 1 and not _fx(o, "cut")
    assert [e["_at"] for e in _fx(o, "cancel_stream")] == [5400]
    assert [r["verdict"] for r in _fx(o, "reply")] == ["speak"]


def test_breath_at_deadline_does_not_hold_the_send(out):
    o = out["breath_at_deadline_does_not_hold_send"]
    s = _fx(o, "send")
    assert len(s) == 1 and s[0]["_at"] == 3400
    assert not _fx(o, "cut")
    assert [e["_at"] for e in _fx(o, "cancel_stream")] == [4300]
    assert [r["verdict"] for r in _fx(o, "reply")] == ["speak"]


def test_words_while_thinking_cut_on_the_partial(out):
    o = out["words_while_thinking"]
    cut = _fx(o, "cut")
    assert len(cut) == 1 and cut[0]["_at"] == 5200              # "and the" may be a cough; "fan" twice; no wait for STT
    sends = _fx(o, "send")
    assert [s["text"] for s in sends] == ["Turn off.", "And the fan."] and sends[1]["_at"] == 7400
    assert sends[1]["tokens"] == [{"token": "t2", "inherit": None}]
    assert [e["_at"] for e in _fx(o, "finalize")] == [D, 4700 + END]


def test_barge_confirmed_by_partial_words(out):
    o = out["barge_by_words"]
    assert [e["_at"] for e in _fx(o, "duck")] == [6000]
    st = _fx(o, "stop_tts")
    assert len(st) == 1 and st[0]["_at"] == 6500 and st[0]["why"] == "barge-in"


def test_words_stop_her_when_the_sound_began_before_her_voice(out):
    """No onset comes then, and only an onset used to open an interruption: she talked on."""
    o = out["sound_before_her_voice"]
    assert [(e["_at"], e["why"]) for e in _fx(o, "stop_tts")] == [(4800, "barge-in")]
    assert o["alice"] != "speaking"
    o = out["sound_before_her_voice_okay"]
    assert not _fx(o, "stop_tts") and o["alice"] == "speaking" and o["utt"] is None


@pytest.mark.parametrize("name,duck,stopped_at", [
    ("one_word", False, 6500),              # the second look with a word in it ("to", then "tuesday")
    ("misheard_once", False, None),         # half an "okay"
    ("two_words", False, 6600),
    ("unknown_setting", False, 6400),
    ("a_noise", None, None),                # not even quieter
    ("a_voice", True, 6500),                # silent from the start…
    ("a_voice_no_words", True, None),       # …and she goes on
])
def test_what_stops_her_is_a_setting(out, name, duck, stopped_at):
    o = out[f"over_her_{name}"]
    assert [e["silent"] for e in _fx(o, "duck")] == ([] if duck is None else [duck])
    assert [e["_at"] for e in _fx(o, "stop_tts")] == ([stopped_at] if stopped_at else [])
    assert bool(_fx(o, "unduck")) == name.startswith(("a_noise", "a_voice_no"))


def test_one_short_word_is_heard_again_and_not_dropped(out):
    o = out["one_short_word"]
    assert [e["_at"] for e in _fx(o, "stop_tts")] == [6500] and _fx(o, "finalize")[-1]["_at"] == 6800
    assert _fx(o, "send")[-1]["text"] == "Why?" and not _fx(o, "cancel_stream")


def test_barge_breathing_restores(out):
    o = out["barge_breathing_restores"]
    assert _fx(o, "unduck") and not _fx(o, "stop_tts")
    assert [e["_at"] for e in _fx(o, "cancel_stream")] == [6800]
    assert o["alice"] == "speaking" and o["utt"] is None


def test_barge_backchannel_settles_on_final_and_logs_outcome(out):
    o = out["barge_backchannel_word_final_rejects"]
    assert [e["_at"] for e in _fx(o, "finalize")] == [D, 6800]   # the probe: once quiet + caught up
    assert not _fx(o, "stop_tts") and _fx(o, "unduck")
    d = _fx(o, "clips_dropped")
    assert len(d) == 1 and d[0]["starts"] == [6000] and d[0]["why"] == "backchannel"


def test_turn_capped_at_max(out):
    f = _fx(out["max_turn_cap"], "finalize")
    assert len(f) == 1 and 60000 <= f[0]["_at"] <= 60400


def test_retimed_last_word_moves_the_end_earlier(out):
    assert [e["_at"] for e in _fx(out["retimed_last_word"], "finalize")] == [620 + END]


def test_new_word_counted_even_if_it_ends_before_a_late_estimate(out):
    o = out["new_word_counted_by_count"]
    assert [a["at"] for a in _fx(o, "arm")] == [780 + END, 760 + END]
    assert [e["_at"] for e in _fx(o, "finalize")] == [760 + END]


def test_stream_lost_falls_back_to_clip(out):
    o = out["stream_lost_falls_back"]
    assert o["words"] is False
    s = _fx(o, "send")
    assert len(s) == 1 and s[0]["text"] == "Turn off."


def test_partial_event_maps_times_and_drops_fillers(out):
    e = out["partialEvent"]
    assert e["capture_start"] == 5000 and e["covered_at"] == 5700 and e["tail"] == 0
    assert e["spans"] == [[4800, 5000], [5100, 5400]]
    assert out["fillers"] == [True, True, True, False, True, False]


def test_partial_event_counts_only_committed_words(out):
    e = out["partialStable"]
    assert e["spans"] == [[4800, 5000], [5100, 5400]]           # "the" not committed yet
    assert e["tail"] == 1                                        # "the" pending; "um" is a filler
    assert e["covered_at"] == 5500 and e["text"] == "turn off the um"


PAUSE = """
globalThis.HTMLElement = class {}; const made = {};
globalThis.customElements = {define: (n, c) => { made[n] = c; }, get: n => made[n]};
await import(%s);
const chat = made["alice-chat"].prototype, log = [];
const audio = {volume: 1, paused: false, currentTime: 2, pause() { this.paused = true; log.push(["pause", this.volume]); },
               play() { this.paused = false; log.push(["play", this.currentTime]); return Promise.resolve(); }};
const el = {_audio: audio, _speakingNow: true, _applyDuck: chat._applyDuck};
chat._duckSpeech.call(el, true, true); chat._duckSpeech.call(el, false);
chat._duckSpeech.call(el, true, false); log.push(audio.volume); chat._duckSpeech.call(el, false); log.push(audio.volume);
console.log(JSON.stringify(log));
"""


def test_the_browser_pauses_her_or_makes_her_quieter():
    r = subprocess.run(["node", "--input-type=module"], input=PAUSE % json.dumps((SRC / "alice-chat.js").as_uri()),
                       capture_output=True, text=True, timeout=30, check=False)
    assert json.loads(r.stdout) == [["pause", 1], ["play", 0], 0.3, 1], r.stderr
