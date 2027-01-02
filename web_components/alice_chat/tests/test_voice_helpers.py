"""Voice-mode pure helpers in ``src/chat-helpers.js`` (run under node)."""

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
out.tap = ux.pttReleaseAction(120);
out.hold = ux.pttReleaseAction(900);
out.edge = ux.pttReleaseAction(ux.PTT_HOLD_MS);
const F = (n, v) => new Float32Array(n).fill(v);
const ring = ux.trimPreroll([F(100, 1), F(100, 2), F(100, 3)], 150);
out.ring = [ring.length, ring[0].length, ring[0][0], ring[1][0]];
out.ringShort = ux.trimPreroll([F(10, 1)], 150).length;
out.cat = Array.from(ux.concatF32([F(2, 1), F(1, 2)]));
out.rs48 = ux.resampleTo(F(4800, 0.5), 48000).length;
out.rs44 = ux.resampleTo(F(44100, 0.5), 44100).length;
out.rsVal = ux.resampleTo(F(480, 0.5), 48000)[10];
out.rs16 = ux.resampleTo(F(160, 0.25), 16000).length;
// A tone in pieces, as the browser hands them out: its loudness afterwards, and how far it is from the true one.
const piecewise = (rate, hz) => {
  const r = new ux.Resampler(rate), n = rate, o = [];
  for (let i = 0; i < n; i += 2048) o.push(...r.add(Float32Array.from({length: Math.min(2048, n - i)}, (_, j) => Math.sin(2 * Math.PI * hz * (i + j) / rate))));
  const y = o.slice(200, -200);
  return [o.length, Math.sqrt(2 * y.reduce((s, v) => s + v * v, 0) / y.length),
          Math.max(...y.map((v, i) => Math.abs(v - Math.sin(2 * Math.PI * hz * (i + 200) / 16000))))];
};
out.pieces = [48000, 44100, 96000].map(rate => ({speech: piecewise(rate, 1000), s: piecewise(rate, 6000), above: piecewise(rate, 10000)}));
const wav = ux.encodeWav16(Float32Array.from([0, 1, -1, 2]), 16000);
const dv = new DataView(wav.buffer);
out.wav = [String.fromCharCode(...wav.slice(0, 4)), String.fromCharCode(...wav.slice(8, 12)),
           dv.getUint32(24, true), dv.getUint16(22, true), dv.getUint32(40, true), wav.length,
           dv.getInt16(44, true), dv.getInt16(46, true), dv.getInt16(48, true), dv.getInt16(50, true)];
out.sigZero = ux.hasSignal(F(64, 0));
out.sig = ux.hasSignal(Float32Array.from([0, 0, 1e-6]));
out.preroll = ux.PTT_PREROLL_MS;
out.insecure = ux.micUnavailableReason({secure: false, hasGetUserMedia: true, hasAudioContext: true});
out.noRec = ux.micUnavailableReason({secure: true, hasGetUserMedia: true, hasAudioContext: false});
out.ok = ux.micUnavailableReason({secure: true, hasGetUserMedia: true, hasAudioContext: true});
const sent = Date.parse("2026-12-19T20:00:00Z") / 1000;
const row = (o) => ({from: "alice", text: "hi", at: "2026-12-19T20:00:05Z", id: "r1", ...o});
const base = {speakOn: true, voiceSentAt: sent, spoken: new Set()};
out.speak = ux.shouldSpeakRow(row({}), base);
out.speakNumericAt = ux.shouldSpeakRow(row({at: sent + 3}), base);
out.off = ux.shouldSpeakRow(row({}), {...base, speakOn: false});
out.typed = ux.shouldSpeakRow(row({}), {...base, voiceSentAt: 0});
out.jason = ux.shouldSpeakRow(row({from: "jason"}), base);
out.old = ux.shouldSpeakRow(row({at: "2026-12-19T19:00:00Z"}), base);
out.skew = ux.shouldSpeakRow(row({at: "2026-12-19T19:59:55Z"}), base);
out.empty = ux.shouldSpeakRow(row({text: "  "}), base);
out.repeat = ux.shouldSpeakRow(row({}), {...base, spoken: new Set([ux.spokenKey(row({}))])});
out.elsewhere = [1, 599, 601].map(d => ux.shouldSpeakRow(row({at: sent + d}), {...base, elsewhereAt: sent}));
console.log(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_voice_helpers():
    o = _run()
    assert (o["tap"], o["hold"], o["edge"]) == ("latch", "send", "send")
    # pre-roll ring keeps the newest samples only, splitting the oldest chunk
    assert o["ring"] == [2, 50, 2, 3] and o["ringShort"] == 1
    assert o["cat"] == [1, 1, 2]
    assert (o["rs48"], o["rs44"], o["rs16"]) == (1600, 16000, 160)
    assert abs(o["rsVal"] - 0.5) < 1e-3
    for p in o["pieces"]:                      # nothing lost where two pieces meet, and no "s" folded back into speech
        assert p["speech"][0] > 15980 and p["speech"][2] < 0.005 and p["s"][1] > 0.95 and p["above"][1] < 0.01
    assert o["wav"] == ["RIFF", "WAVE", 16000, 1, 8, 52, 0, 32767, -32768, 32767]
    assert o["elsewhere"] == [False, False, True]          # he talks to her in the phone app: not a second time here
    assert o["sigZero"] is False and o["sig"] is True
    assert 300 <= o["preroll"] <= 1000
    assert "https" in o["insecure"] and o["noRec"] and o["ok"] == ""
    assert o["speak"] and o["speakNumericAt"] and o["skew"]
    for k in ("off", "typed", "jason", "old", "empty", "repeat"):
        assert o[k] is False, k


AUDIO_SESSION_SCRIPT = r"""
import * as ux from %(mod)s;
const log = [];
const nav = {audioSession: {_t: "playback", get type() { return this._t; }, set type(v) { log.push(v); this._t = v; }}};
const out = {
  capture: ux.setAudioSession("play-and-record", nav),
  again: ux.setAudioSession("play-and-record", nav),   // no redundant write
  release: ux.setAudioSession("playback", nav),
  none: ux.setAudioSession("playback", {}),
  throws: ux.setAudioSession("playback", {audioSession: {set type(v) { throw new Error("x"); }, get type() { return "auto"; }}}),
  log, label: [ux.readAloudLabel(false), ux.readAloudLabel(true)],
};
console.log(JSON.stringify(out));
"""


def test_audio_session_helper_and_read_aloud_label(tmp_path):
    import json
    import subprocess

    js = tmp_path / "s.mjs"
    js.write_text(AUDIO_SESSION_SCRIPT % {"mod": json.dumps((SRC / "chat-helpers.js").as_uri())})
    out = json.loads(subprocess.run(["node", str(js)], capture_output=True, text=True, check=True, timeout=30).stdout)
    assert out["capture"] == "play-and-record" and out["again"] == "play-and-record"
    assert out["release"] == "playback" and out["log"] == ["play-and-record", "playback"]
    assert out["none"] is None and out["throws"] is None
    assert out["label"] == ["🔊 Read aloud", "■ Stop reading"]
