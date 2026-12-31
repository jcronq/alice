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
const S = await import(new URL("./as-said.js", %s).href);
const frames = [], drawn = {};
const frame = f => frames.push(f);
const told = new S.AsSaid({now: () => clock, frame, draw: t => { drawn[t.key] = t.whole ? "ALL " + t.text : S.visible(t.text, t.upto); }});
const her = new M.HerWords({voice, told: () => told, frame, open: (id, text) => id.startsWith("say-") ? null : told.open(id, text)});
voice.onStop = () => her.hush();
// ``ms`` go by, a frame every 20.
const run = async (ms) => { for (let i = 0; i < ms; i += 20) { await pass(20); for (const f of frames.splice(0)) f(); } };
const line = new M.EngineLine({url: "x", voice, now: () => clock, socket: () => new Sock(), ask: async () => on,
  onOver: w => log.push(["over", w]), onSignedOut: () => log.push(["signed out"]), onHeard: (t, s) => log.push(["heard", t, s]), onWords: m => her.coming(m), onAnew: () => log.push(["anew"])});
const ready = async (id = "a") => { const s = sockets.at(-1); s.onopen(); s.says({type: "ready", v: 1, id, resume_s: 20, still: true}); await settle(); return s; };
const loud = () => Float32Array.from({length: 2048}, (_, i) => 0.3 * Math.sin(i / 20));
const pcm = (n, f = () => 8000) => Int16Array.from({length: n}, (_, i) => f(i)).buffer;
const out = {};
"""


def js(body: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    at = json.dumps((SRC / "conversation-line.js").as_uri())
    code = SETUP % (at, at) + body + "\nconsole.log(JSON.stringify(out));"
    r = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout)


def test_a_broken_line_goes_on_and_a_long_gap_begins_anew_without_a_greeting():
    r = js("""
      line.start(); let s = await ready();
      out.first = s.sent[0]; out.view = line.view;
      line.mute(true); s.onclose({code: 1006}); out.soon = line.view;
      await pass(400); s = await ready(); out.again = s.sent;
      s.onclose({code: 1006});
      await pass(25000); out.lost = line.view;
      s = await ready("b"); out.told = log.splice(0); out.anew = s.sent[0]; out.id = line.id;
      s.says({type: "over", why: "unavailable"}); await pass(400); s = sockets.at(-1); s.onopen(); out.third = s.sent[0]; out.log = log;""")
    assert r["first"] == {"type": "hello", "v": 1} and r["view"] == "listening" and r["soon"] != "reconnecting"
    assert r["again"] == [{"type": "hello", "v": 1, "resume": "a"}, {"type": "mute", "on": True}]
    assert r["lost"] == "reconnecting"
    assert r["anew"] == r["third"] == {"type": "hello", "v": 1, "again": True} and r["id"] == "b" and r["log"] == [] and r["told"] == [["anew"]]


def test_switched_off_signed_out_and_over():
    r = js("""
      line.start(); on = false; sockets[0].onclose({code: 1006}); await settle(); out.off = [...log]; out.tries = sockets.length;
      await pass(60000); out.later = sockets.length;
      const two = new M.EngineLine({url: "x", voice, now: () => clock, socket: () => new Sock(), ask: async () => true,
        onSignedOut: () => log.push(["signed out"])});
      two.start(); await ready(); sockets.at(-1).onclose({code: 1008}); await pass(60000); out.signed = log.at(-1); out.n = sockets.length;""")
    assert r["off"] == [["over", "off"]] and r["tries"] == r["later"] == 1
    assert r["signed"] == ["signed out"] and r["n"] == 2


def test_the_microphone_goes_out_only_when_it_may():
    r = js("""
      const n = (s) => s.sent.filter(x => typeof x === "number").length;
      line.start(); line.sound(loud(), 48000); let s = await ready(); out.before = n(s);
      line.sound(loud(), 48000); out.one = s.sent.at(-1);
      line.mute(true); line.sound(loud(), 48000); line.mute(false); out.muted = n(s);
      line.interrupted(true); line.sound(loud(), 48000); line.interrupted(false); out.taken = n(s);
      s.bufferedAmount = 10 ** 6; line.sound(loud(), 48000); out.stuck = [s.closed, line.ready];""")
    assert 670 * 2 <= r.pop("one") <= 683 * 2                  # 2048 samples of 48 kHz; the filter still waits for a few
    assert r == {"before": 0, "muted": 1, "taken": 1, "stuck": [True, False]}


def test_an_empty_room_is_one_word_a_second_and_nothing_he_says_is_lost():
    r = js("""
      line.start(); const s = await ready(); s.says({type: "state", state: "listening"});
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
      line.start(); const s = await ready(); s.says({type: "state", state: "waiting"}); line.tap();
      s.says({type: "state", state: "speaking"}); line.tap(); s.says({type: "heard", text: "how was", state: "hearing"}); s.says("nonsense");
      line.bye(); line.bye(); await pass(60000); out.sent = s.sent.slice(1); out.n = sockets.length; out.log = log; out.closed = s.closed;""")
    assert r["sent"] == [{"type": "wake"}, {"type": "stop"}, {"type": "bye"}] and r["n"] == 1 and r["closed"]
    assert r["log"] == [["heard", "how was", "hearing"]]


SAYS = """
      const says = (n, text, at, ms, id = "m") => { s.says({type: "words", id, n, text, at, by: "voice"}); if (ms) s.says(pcm(ms * 24)); };
      line.start(); const s = await ready();
"""


def test_how_much_of_a_piece_was_heard():
    r = js("""
      voice.add(pcm(2400)); const one = voice.mark(); out.none = one.heard();
      voice.add(pcm(4800)); const two = voice.mark(); voice.add(pcm(2400));
      await pass(105); out.before = one.heard() < 1; await pass(100); out.half = one.heard(); out.two = two.heard();
      ctx.outputLatency = 0.05; out.late = one.heard(); ctx.outputLatency = 0;
      await pass(1000); out.all = [one.heard(), two.heard()];
      voice.add(pcm(2400)); await pass(60); out.more = two.heard();""")          # it ran dry in the middle: the gap doesn't count
    assert r["none"] is None and r["two"] is None and r["before"]
    assert r["half"] == pytest.approx(100, abs=2) and r["late"] == pytest.approx(50, abs=2)
    assert r["all"] == pytest.approx([200, 100], abs=2) and r["more"] == pytest.approx(155, abs=8)


def test_her_words_come_when_they_are_heard_and_stop_with_her():
    r = js(SAYS + """
      says(1, "One two three.", [0, 400, 800], 1000); await run(200); out.a = drawn.m; await run(400); out.b = drawn.m;
      says(2, " Four five.", [100, 500], 900); await run(800); out.c = drawn.m;
      s.says({type: "stop"}); await run(9000); out.cut = drawn.m;
      says(2, " Four five.", [100, 500], 900); await run(300); out.again = drawn.m; await run(900); out.d = drawn.m;
      const t = told.get("m"); t.row = "m"; told.retext(t, "One two three. Four five."); her.stored(t); out.end = drawn.m;""")
    assert (r["a"], r["b"]) == ("One", "One two") and r["c"] == r["cut"] == r["again"] == "One two three. Four"
    assert r["d"] == "One two three. Four five." and r["end"] == "ALL One two three. Four five."


def test_a_message_that_is_there_before_she_says_it():
    r = js(SAYS + """
      const t = told.open("m", "One **two** three.\\n\\nFour five."); t.row = "m"; t.held = true; told._show(t, 0);
      says(1, "One **two** three.", [0, 400, 800], 1000); await run(600); out.a = drawn.m;
      await run(600); out.b = drawn.m; says(2, "\\n\\nFour five.", [0, 300], 600); await run(200); out.c = drawn.m; await run(900); out.d = drawn.m;
      const u = told.open("x", "The address is https://x.org"); u.row = "x"; u.held = true; says(3, "I've written it in the chat.", [], 100, "x"); out.other = drawn.x;""")
    assert r["a"] == "One **two**" and r["b"] == "One **two** three." and r["c"].endswith("three.\n\nFour")
    assert r["d"].startswith("ALL") and r["other"].startswith("ALL")


def test_what_isnt_in_the_chat_and_a_sound_that_never_comes():
    r = js(SAYS + """
      says(1, "Hey there.", [0, 200], 400, "say-1"); await run(600); out.hello = Object.keys(drawn);
      says(2, "One two three.", [0, 400, 800], 0); await run(3000); out.waits = drawn.m ?? ""; await run(4000); out.there = drawn.m;
      says(3, "Not made.", [0, 0], 20, "n"); await run(500); out.none = drawn.n;""")
    assert r["hello"] == [] and r["waits"] == "" and r["there"] == "One two three." and r["none"] == "Not made."
