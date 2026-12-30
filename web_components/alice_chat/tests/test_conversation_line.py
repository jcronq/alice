"""conversation-line.js without a browser: the page's end of the conversation on the server. A made-up
socket, clock and AudioContext; what is said on the line, and what happens when it breaks."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
SETUP = """
const M = await import(%s);
let clock = 0;
const timers = new Map(); let nr = 0;
globalThis.setTimeout = (f, ms) => (timers.set(++nr, [clock + ms, f]), nr);
globalThis.clearTimeout = (n) => timers.delete(n);
const settle = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
async function pass(ms) {
  const end = clock + ms;
  for (;;) {
    await settle();
    const due = [...timers].filter(([, [at]]) => at <= end).sort((a, b) => a[1][0] - b[1][0])[0];
    if (!due) break;
    timers.delete(due[0]); clock = Math.max(clock, due[1][0]); due[1][1]();
  }
  clock = end; await settle();
}
class Ctx {                      // sound that can be looked at
  constructor(rate = 48000) { this.sampleRate = rate; this.t0 = clock; this.pieces = []; }
  get currentTime() { return (clock - this.t0) / 1000; }
  createGain() { return {connect() {}, gain: {setValueAtTime() {}, linearRampToValueAtTime: (v, at) => { this.faded = at; }}}; }
  createBuffer(_n, length) { const x = new Float32Array(length); return {length, getChannelData: () => x}; }
  createBufferSource() { const s = {connect() {}, start: (at) => this.pieces.push({at, x: s.buffer.getChannelData(0)}), stop: (at) => { s.stopped = at; }}; return s; }
}
const sockets = [], log = [];
class Sock {
  constructor() { this.sent = []; this.bufferedAmount = 0; sockets.push(this); }
  send(x) { this.sent.push(typeof x === "string" ? JSON.parse(x) : x.byteLength); }
  close() { this.closed = true; }
  says(m) { this.onmessage({data: typeof m === "string" ? m : m instanceof ArrayBuffer ? m : JSON.stringify(m)}); }
}
const ctx = new Ctx();
const voice = new M.HerVoice({ctx: () => ctx});
let on = true;
const line = new M.EngineLine({url: "x", voice, now: () => clock, socket: () => new Sock(), ask: async () => on,
  onOver: w => log.push(["over", w]), onSignedOut: () => log.push(["signed out"]), onHeard: (t, s) => log.push(["heard", t, s])});
const open = async (id = "a") => { const s = sockets.at(-1); s.onopen(); s.says({type: "ready", v: 1, id, resume_s: 20, still: true}); await settle(); return s; };
const loud = () => Float32Array.from({length: 2048}, (_, i) => 0.3 * Math.sin(i / 20));
const pcm = (n, f = () => 8000) => Int16Array.from({length: n}, (_, i) => f(i)).buffer;
const out = {};
"""


def js(body: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    code = SETUP % json.dumps((SRC / "conversation-line.js").as_uri()) + body + "\nconsole.log(JSON.stringify(out));"
    r = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout)


def test_a_broken_line_goes_on_and_a_long_gap_begins_anew_without_a_greeting():
    r = js("""
      line.start(); let s = await open();
      out.first = s.sent[0]; out.view = line.view;
      line.mute(true); s.onclose({code: 1006}); out.soon = line.view;
      await pass(400); s = await open(); out.again = s.sent;
      s.onclose({code: 1006});
      await pass(25000); out.lost = line.view;
      s = await open("b"); out.anew = s.sent[0]; out.id = line.id;
      s.says({type: "over", why: "unavailable"}); await pass(400); s = sockets.at(-1); s.onopen(); out.third = s.sent[0]; out.log = log;""")
    assert r["first"] == {"type": "hello", "v": 1} and r["view"] == "listening" and r["soon"] != "reconnecting"
    assert r["again"] == [{"type": "hello", "v": 1, "resume": "a"}, {"type": "mute", "on": True}]
    assert r["lost"] == "reconnecting"
    assert r["anew"] == r["third"] == {"type": "hello", "v": 1, "again": True} and r["id"] == "b" and r["log"] == []


def test_switched_off_signed_out_and_over():
    r = js("""
      line.start(); on = false; sockets[0].onclose({code: 1006}); await settle(); out.off = [...log]; out.tries = sockets.length;
      await pass(60000); out.later = sockets.length;
      const two = new M.EngineLine({url: "x", voice, now: () => clock, socket: () => new Sock(), ask: async () => true,
        onSignedOut: () => log.push(["signed out"])});
      two.start(); await open(); sockets.at(-1).onclose({code: 1008}); await pass(60000); out.signed = log.at(-1); out.n = sockets.length;""")
    assert r["off"] == [["over", "off"]] and r["tries"] == r["later"] == 1
    assert r["signed"] == ["signed out"] and r["n"] == 2


def test_the_microphone_goes_out_only_when_it_may():
    r = js("""
      const n = (s) => s.sent.filter(x => typeof x === "number").length;
      line.start(); line.sound(loud(), 48000); let s = await open(); out.before = n(s);
      line.sound(loud(), 48000); out.one = s.sent.at(-1);
      line.mute(true); line.sound(loud(), 48000); line.mute(false); out.muted = n(s);
      line.interrupted(true); line.sound(loud(), 48000); line.interrupted(false); out.taken = n(s);
      s.bufferedAmount = 10 ** 6; line.sound(loud(), 48000); out.stuck = [s.closed, line.ready];""")
    assert r == {"before": 0, "one": 682 * 2, "muted": 1, "taken": 1, "stuck": [True, False]}


def test_an_empty_room_is_one_word_a_second_and_nothing_he_says_is_lost():
    r = js("""
      line.start(); const s = await open(); s.says({type: "state", state: "listening"});
      const quiet = new Float32Array(1600), say = async (x) => { line.sound(x, 16000); await pass(100); };
      for (let i = 0; i < 300; i++) await say(quiet);
      out.sound = s.sent.filter(x => typeof x === "number").length;
      out.still = s.sent.filter(x => x.type === "still").reduce((a, x) => a + x.ms, 0);
      const before = s.sent.length;
      await say(loud().subarray(0, 1600));
      out.then = s.sent.slice(before);""")
    assert 95 <= r["sound"] <= 105 and 18000 < r["still"] <= 20000
    assert r["then"][0]["type"] == "still" and [x for x in r["then"] if isinstance(x, int)] == [3200] * 6     # 0.5 s from before


def test_her_voice_has_no_seams_and_stops_at_once():
    r = js("""
      const all = Array.from({length: 24000}, (_, i) => Math.round(9000 * Math.sin(i / 9)));
      voice.add(pcm(1200, i => all[i])); out.early = ctx.pieces.length;
      for (let i = 1200; i < 24000; i += 240) voice.add(pcm(240, k => all[i + k]));
      out.gaps = ctx.pieces.slice(1).map((p, i) => Math.abs(p.at - ctx.pieces[i].at - ctx.pieces[i].x.length / 48000)).reduce((a, b) => Math.max(a, b), 0);
      const x = ctx.pieces.flatMap(p => [...p.x]);
      out.jump = Math.max(...x.slice(1).map((v, i) => Math.abs(v - x[i]))); out.n = x.length;
      out.speaking = voice.speaking; voice.stop(); out.stopped = voice.speaking; out.faded = ctx.faded - ctx.currentTime;
      voice.add(pcm(240)); out.short = voice.speaking; await pass(299); const n = ctx.pieces.length; await pass(2); out.tail = ctx.pieces.length - n;""")
    assert r["early"] == 0 and r["gaps"] < 1e-6 and r["n"] == 48000
    assert r["jump"] < 9000 / 32768 / 9 / 2 * 1.05                    # no step larger than the sine's own
    assert r["speaking"] and not r["stopped"] and abs(r["faded"] - 0.01) < 1e-6 and r["short"] and r["tail"] == 1


def test_a_tap_and_the_end():
    r = js("""
      line.start(); const s = await open(); s.says({type: "state", state: "waiting"}); line.tap();
      s.says({type: "state", state: "speaking"}); line.tap(); s.says({type: "heard", text: "how was", state: "hearing"}); s.says("nonsense");
      line.bye(); line.bye(); await pass(60000); out.sent = s.sent.slice(1); out.n = sockets.length; out.log = log; out.closed = s.closed;""")
    assert r["sent"] == [{"type": "wake"}, {"type": "stop"}, {"type": "bye"}] and r["n"] == 1 and r["closed"]
    assert r["log"] == [["heard", "how was", "hearing"]]
