#!/usr/bin/env node
// Listening sounds (web_components/alice_chat/src/listening-sounds.js) on recorded turns, on a
// virtual clock: where do they fall, and does anything he said or when his turn ended change?
// Real voice detection, turn machine, sounds module, stream session and recogniser
// (conv_stream_worker.py); only the loudspeaker, the room and Alice's answer are made up.
//
//   node listening_replay.mjs --python <venv python> --clips <dir> --mode on|off|pause|trace
//        [--where page|call] [--echo -50] [--guard off] [--noise -70] [--part 0/4] --json out.json
//
// <dir>: 16 kHz WAVs and index.json [{k, words: [[word, start_ms, end_ms]]}]. Free recordings
// only, never anybody's private ones. ``echo``: how loud a hum of hers comes back through the
// microphone (dBFS, loudest 50 ms; left out: not at all, earbuds). ``off``: no sounds. ``pause``:
// one in every pause of 400 ms after 1 s of speech (Truong et al. 2010), as a comparison.
// ``where``: whose waiting times end his turn, conversation mode's or those of a call (turn_driver.mjs).
// ``trace``: no sounds, but every
// pause one could fall into, for choosing the rule. ``guard off``: her hums stay in
// the transcript. ``noise``: a hiss so loud (dBFS) all along; with ``off`` it shows how much the
// recogniser changes its mind for next to nothing.
import {spawn} from "node:child_process";
import {readFileSync, writeFileSync} from "node:fs";
import {createInterface} from "node:readline";
import {dirname, join, resolve} from "node:path";
import {fileURLToPath} from "node:url";

const args = Object.fromEntries(process.argv.slice(2).reduce((a, x, i, arr) => {
  if (x.startsWith("--")) a.push([x.slice(2), arr[i + 1]]);
  return a;
}, []));
const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "../../../web_components/alice_chat/src");
const H = await import(join(SRC, "chat-helpers.js"));
const T = await import(join(SRC, "turn-machine.js"));
const L = await import(join(SRC, "listening-sounds.js"));
const C = args.where === "call" ? await import(resolve(HERE, "../backend/calls/turn_driver.mjs")) : null;
const ASSETS = resolve(HERE, "../assets/listening");

const MODE = args.mode || "on", ECHO = args.echo == null ? null : Number(args.echo);
const RATE = 16000, FRAME = 683, FRAME_MS = FRAME / RATE * 1000;
const STT_MS = 165;                // a pass and the way there and back; fixed, so that runs compare
const LATENCY_MS = 40, THINK_MS = 2500, MAKE_MS = 350, SAY_MS = 1500;
const [PART, PARTS] = (args.part || "0/1").split("/").map(Number);

function wav(path) {
  const b = readFileSync(path);
  let off = 12;
  while (b.toString("ascii", off, off + 4) !== "data") off += 8 + b.readUInt32LE(off + 4);
  const n = b.readUInt32LE(off + 4) / 2, x = new Float32Array(n);
  for (let i = 0; i < n; i++) x[i] = b.readInt16LE(off + 8 + i * 2) / 32768;
  return x;
}
function seeded(seed) {
  let a = seed;
  return () => { a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32; };
}

// Her sounds as the microphone gets them: 16 kHz, with a small room (0.25 s) behind them.
const used = /^USED = \((.*)\)/m.exec(readFileSync(resolve(HERE, "../backend/listening.py"), "utf8"))[1].match(/[a-z0-9-]+/g);
const made = JSON.parse(readFileSync(join(ASSETS, "sounds.json"), "utf8")).sounds.filter(s => used.includes(s.id));
const echoes = new Map();
{
  const rnd = seeded(5), ir = Array.from({length: RATE / 4 / 8}, (_, i) => (i ? (rnd() - 0.5) * 0.5 : 1) * Math.exp(-i * 8 / (RATE * 0.05)));
  for (const s of made) {
    const hi = wav(join(ASSETS, `${s.id}.wav`)), n = Math.floor(hi.length * 2 / 3), x = new Float32Array(n);
    for (let i = 0; i < n; i++) { const t = i * 1.5, k = Math.floor(t); x[i] = hi[k] * (1 - t + k) + (hi[k + 1] || 0) * (t - k); }
    const y = new Float32Array(n + RATE / 4);
    ir.forEach((g, i) => { for (let j = 0; j < n; j++) y[j + i * 8] += x[j] * g; });
    let peak = 0;
    for (let i = 0; i + 800 <= y.length; i += 200) { let e = 0; for (let j = 0; j < 800; j++) e += y[i + j] ** 2; peak = Math.max(peak, e / 800); }
    const g = ECHO == null ? 0 : 10 ** (((s.kind === "breath" ? ECHO - 8 : ECHO) - 10 * Math.log10(peak)) / 20);
    echoes.set(s.id, y.map(v => v * g));
  }
}

const py = spawn(args.python || "python3", [join(HERE, "conv_stream_worker.py")], {stdio: ["pipe", "pipe", "inherit"]});
const waiting = [];
createInterface({input: py.stdout}).on("line", (l) => waiting.shift()(JSON.parse(l)));
const call = (cmd) => new Promise((res) => { waiting.push(res); py.stdin.write(JSON.stringify(cmd) + "\n"); });

async function replay(k, seed) {
  const x = wav(join(args.clips, `${k}.wav`)), n = x.length;
  if (args.noise) { const rnd = seeded(seed), g = Math.sqrt(12) * 10 ** (Number(args.noise) / 20); for (let i = 0; i < n; i++) x[i] += (rnd() - 0.5) * g; }
  let clock = 0;
  const out = {k, sounds: [], sends: [], answers: [], stops: 0, ducks: 0};
  const context = {state: "running", outputLatency: LATENCY_MS / 1000, get currentTime() { return clock / 1000; }, destination: {},
    createGain: () => ({gain: {setTargetAtTime() {}}, connect() {}}),
    createBufferSource: () => ({connect() {}, stop() {}, start() {
      const s = this.buffer, at = clock + LATENCY_MS;
      out.sounds.push({at: Math.round(at), kind: s.kind, id: s.id, ms: s.ms, after: snd._heard && snd._heard.text.slice(-40)});
      const e = echoes.get(s.id), i0 = Math.round(at / 1000 * RATE);
      for (let i = 0; i < e.length && i0 + i < n; i++) x[i0 + i] += e[i];
      q.push({at: clock + s.ms, kind: "ended", src: this});
    }})};
  let seen = null;
  const decide = MODE === "trace" ? (v) => {         // every pause whose words are known in time, once
    if (v.open && !v.talking && v.complete && v.pauseMs >= 250 && v.pauseMs <= 1300) {
      if (seen !== snd._voiceAt) (out.pauses = out.pauses || []).push({text: v.text, speech: Math.round(v.speechMs), words: v.words, frames: []});
      seen = snd._voiceAt;
      out.pauses.at(-1).frames.push([Math.round(clock + LATENCY_MS), Math.round(v.pauseMs), Math.round(vad.runMs || 0)]);
    }
    return {why: ""};
  } : MODE !== "pause" ? L.lsDecide : (v) => {
    const last = v.played[v.played.length - 1];
    return v.open && !v.talking && v.pauseMs >= 400 && v.pauseMs < 900 && v.speechMs >= 1000 && !(last && v.now - last.at < 1400)
      ? {make: true} : {why: ""};
  };
  const snd = MODE === "off" ? null : new L.ListeningSounds({people: ["him"], sounds: made.map(s => ({...s, url: s.id}))},
    () => context, {now: () => clock, random: seeded(seed), decide, load: async (id) => made.find(s => s.id === id)});
  await new Promise(r => setTimeout(r));
  if (snd) {
    if (args.guard === "off") { const f = snd.words.bind(snd); snd.words = (m, s) => { f(m, s); return m; }; snd.final = (t) => t; }
    // She knows him, and he has heard her: this is not the first thing he says.
    snd.who({speaker: "him", confidence: "high"});
    snd._warmSince = -60000;
  }
  let st = T.tmInit({at: 0, words: true, ...(C && {windowDefaultMs: T.TM_WINDOW_CONV_MS, wordEndMs: t => C.wordEndMs(t)})}), vad = H.vadInit(), stream = null, ring = [], seq = 0, talking = false, quietUntil = 0;
  const q = [];
  const b64 = (c) => { const a = new Int16Array(c.length); c.forEach((v, i) => { a[i] = Math.max(-1, Math.min(1, v)) * 32767; }); return Buffer.from(a.buffer).toString("base64"); };
  const pass = async (s, chunk) => {
    s.chunks.push(chunk);
    const due = (await call({op: "add", pcm: b64(chunk)})).due;
    if (due && !s.busy) await partial(s);
  };
  const partial = async (s) => { s.busy = true; const p = await call({op: "partial"}); q.push({at: clock + STT_MS, kind: "partial", s, p}); };
  const afterStream = (s) => { ring = H.trimPreroll(s.chunks.slice(-8), RATE * H.CONV_PREROLL_MS / 1000); vad = {...vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0}; };
  const dispatch = async (ev) => { const r = T.tmStep(st, {at: clock, ...ev}); st = r.st; for (const e of r.effects) await effect(e); };
  const cancel = async (s) => { stream = null; afterStream(s); await call({op: "cancel"}); };
  const effect = async (e) => {
    if (e.do === "arm") q.push({at: Math.max(clock, e.at) + 5, kind: "timer"});
    else if (e.do === "finalize" && stream && stream.start === e.capture_start) {
      const s = stream; stream = null; afterStream(s);
      const f = await call({op: "final"});
      q.push({at: clock + STT_MS, kind: "final", s, f});
    } else if (e.do === "cancel_stream" && stream && stream.start === e.capture_start) await cancel(stream);
    else if (e.do === "send") { out.sends.push({at: Math.round(clock), text: e.text}); q.push({at: clock + THINK_MS, kind: "reply", turn: e.turn}); }
    else if (e.do === "play" && !talking) {
      await dispatch({type: "tts_started"});
      if (st.alice.state !== "speaking") return;
      talking = true;
      q.push({at: clock + MAKE_MS, kind: "answer"});
    } else if (e.do === "stop_tts" && e.why === "barge-in") { out.stops += 1; talking = false; quietUntil = clock + 300; await dispatch({type: "tts_ended"}); }
    else if (e.do === "duck") out.ducks += 1;
  };
  const drain = async (now) => {
    for (;;) {
      q.sort((a, b) => a.at - b.at);
      if (!q.length || q[0].at > now) { clock = now; return; }
      const it = q.shift();
      clock = Math.max(clock, it.at);
      if (it.kind === "timer") await dispatch({type: "window_elapsed"});
      else if (it.kind === "ended") it.src.onended && it.src.onended();
      else if (it.kind === "partial") {
        it.s.busy = false;
        if (stream !== it.s) continue;
        const m = snd ? snd.words(it.p, it.s) : it.p;
        await dispatch(T.tmPartialEvent(m, it.s));
      } else if (it.kind === "final") {
        const text = it.f.noise ? "" : snd ? snd.final(it.f.text, it.s.id) : it.f.text;
        await dispatch({type: "clip_transcribed", capture_start: it.s.start, text, noise: !text, speaker: "him", confidence: "high"});
      } else if (it.kind === "reply") await dispatch({type: "reply_arrived", kind: "reply", turn: it.turn, key: "r" + it.turn});
      else if (it.kind === "answer" && talking) { out.answers.push(Math.round(clock)); if (snd) snd.answer(); q.push({at: clock + SAY_MS, kind: "said"}); }
      else if (it.kind === "said" && talking) { talking = false; quietUntil = clock + 300; await dispatch({type: "tts_ended"}); }
    }
  };
  for (let e = FRAME; e <= n; e += FRAME) {
    await drain(e / RATE * 1000);
    const chunk = x.slice(e - FRAME, e);
    if (stream && !T.tmStreamOpen(st, stream.start)) await cancel(stream);
    const r = H.vadStep(vad, H.frameDb(chunk), FRAME_MS, {playing: talking || clock < quietUntil,
      flat: H.frameFlatness(chunk, RATE), maxMs: Infinity});
    vad = r.st;
    if (snd) snd.frame(st, vad, chunk, FRAME_MS, {talking, noisy: T.tmNoisy(st)});
    if (stream) await pass(stream, chunk);
    if (r.event === "start") {
      const start = clock - vad.speechMs;
      if (!stream) {
        const chunks = [...ring, chunk], m = chunks.reduce((a, c) => a + c.length, 0);
        const s = stream = {id: "s" + (++seq), start, t0: clock - m / RATE * 1000, busy: false, chunks: []};
        ring = [];
        await call({op: "start", id: s.id});
        for (const c of chunks) await pass(s, c);
      }
      await dispatch({type: "vad_start", at: start});
    } else if (r.event === "end") await dispatch({type: "vad_end", at: clock - vad.silenceMs});
    if (!stream) ring = H.trimPreroll([...ring, chunk], RATE * H.CONV_PREROLL_MS / 1000);
  }
  if (stream) await call({op: "cancel"});
  if (snd) out.echoes = snd._echoes;
  return out;
}

const index = JSON.parse(readFileSync(join(args.clips, "index.json"), "utf8"));
const results = [];
for (let i = 0; i < index.length; i++) if (i % PARTS === PART) results.push(await replay(index[i].k, 100 + i));
writeFileSync(args.json, JSON.stringify(results));
py.stdin.end();
