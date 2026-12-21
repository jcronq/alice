#!/usr/bin/env node
// Replay real conversation-mode clips through streaming STT + word-based
// endpointing, on a virtual clock (audio time), with the REAL client code
// (chat-helpers.js vadStep / frameDb / frameFlatness, turn-machine.js in word
// mode) and the REAL server stream session + engines (conv_stream_worker.py:
// Silero + Parakeet on this host's CPU, measured latencies).
//
//   node apps/alice-console/scripts/conv_stream_replay.mjs \
//     --python apps/alice-console/venv/bin/python --clips /scratch/clips [--json out.json]
//
// Per clip it reports when the turn ends (finalize = end of turn; send =
// after the final pass) relative to his last word (the whole clip through the
// same Silero mask + recogniser), the old VAD path's estimate for the same
// clip, and whether any stretch of sound with no words (breathing, a scream,
// room tone) opened, extended or reopened a turn. Read-only: no clip log, no
// voiceprints, no chat. Clips are never copied anywhere by this script.
import {spawn} from "node:child_process";
import {readdirSync, readFileSync, writeFileSync} from "node:fs";
import {createInterface} from "node:readline";
import {dirname, join, resolve} from "node:path";
import {fileURLToPath} from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "../../../web_components/alice_chat/src");
const H = await import(join(SRC, "chat-helpers.js"));
const T = await import(join(SRC, "turn-machine.js"));

const args = Object.fromEntries(process.argv.slice(2).reduce((a, x, i, arr) => {
  if (x.startsWith("--")) a.push([x.slice(2), arr[i + 1] && !arr[i + 1].startsWith("--") ? arr[i + 1] : "1"]);
  return a;
}, []));
const PY = args.python || "python3";
const CLIPS = args.clips;
const SINCE = args.since || "";
const RATE = 16000;
const FRAME = 683;                 // ≈ the browser's 2048-sample chunk at 48 kHz
const NET_MS = 15;                 // socket round trip on the LAN
const TAIL_S = Number(args.tail || 5);    // room tone after the clip (the stream runs on)
const HEAD_S = Number(args.head || 1.5);  // room tone before it (a warm mic: the VAD floor has settled)
const STRETCH_MIN_MS = 500;        // sound with no word this long = a breath/scream stretch
const WORD_PAD_MS = 250;

// ── worker (JSON lines) ──
const py = spawn(PY, [join(HERE, "conv_stream_worker.py")], {stdio: ["pipe", "pipe", "inherit"]});
const lines = createInterface({input: py.stdout});
const waiting = [];
lines.on("line", (l) => { const w = waiting.shift(); if (w) w(JSON.parse(l)); });
const call = (cmd) => new Promise((res) => { waiting.push(res); py.stdin.write(JSON.stringify(cmd) + "\n"); });

const filler = (w) => T.tmIsFiller(w);

async function replay(path, meta) {
  const ld = await call({op: "load", wav: path, tail_s: TAIL_S, head_s: HEAD_S});
  const HEAD_MS = HEAD_S * 1000;
  const n = ld.n;
  const truth = ld.truth.filter(w => !filler(w[0])).map(w => [w[0], w[1] * 1000, w[2] * 1000]);
  const lastTruth = truth.length ? truth[truth.length - 1][2] : null;
  const clipMs = (n / RATE) * 1000 - TAIL_S * 1000 - HEAD_MS;

  // Read the samples for the browser side (16 kHz mono PCM16 WAV).
  const buf = readFileSync(path);
  let off = 12, dataOff = 0, dataLen = 0;
  while (off < buf.length - 8) {
    const id = buf.toString("ascii", off, off + 4), len = buf.readUInt32LE(off + 4);
    if (id === "data") { dataOff = off + 8; dataLen = len; break; }
    off += 8 + len + (len % 2);
  }
  const raw = new Float32Array(dataLen / 2);
  for (let i = 0; i < raw.length; i++) raw[i] = buf.readInt16LE(dataOff + i * 2) / 32768;
  // + the same room tone the worker put around it (its quietest 300 ms, looped)
  const room = raw.subarray(ld.quiet_at, ld.quiet_at + Math.round(0.3 * RATE));
  const headN = Math.round(HEAD_S * RATE);
  const x = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const k = i - headN;
    x[i] = k >= 0 && k < raw.length ? raw[k] : room[(k < 0 ? i : k - raw.length) % room.length];
  }

  let st = T.tmInit({at: 0, words: true});
  let vad = H.vadInit();
  let stream = null;
  let seq = 0;
  const q = [];        // {at, kind, ev|fn}
  const log = {finalize: [], send: [], supersede: [], cancel: [], bubbles: [], lastEnds: [], partials: [], vadOn: []};
  let vadOnAt = null;

  const dispatch = (ev) => {
    const prevLast = st.utt ? st.utt.lastEnd : null;
    const r = T.tmStep(st, ev);
    st = r.st;
    if (st.utt && st.utt.lastEnd != null && st.utt.lastEnd !== prevLast) log.lastEnds.push({at: ev.at, lastEnd: st.utt.lastEnd});
    for (const e of r.effects) effect(e, ev.at);
  };
  const effect = (e, at) => {
    if (e.do === "arm") q.push({at: e.at, kind: "timer"});
    else if (e.do === "finalize") {
      if (!stream || stream.start !== e.capture_start) return;
      const s = stream; stream = null;
      vad = {...vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0};
      log.finalize.push({at, start: s.start, window: st.utt && st.utt.deadline != null && st.utt.lastEnd != null
        ? Math.round(st.utt.deadline - st.utt.lastEnd) : null, unfinished: !!(st.utt && st.utt.unfinished)});
      q.push({at, kind: "final", s});
    } else if (e.do === "cancel_stream") {
      if (stream && stream.start === e.capture_start) {
        stream = null; vad = {...vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0};
        q.push({at, kind: "cancel"});
      }
      log.cancel.push({at, start: e.capture_start, why: e.why});
    } else if (e.do === "send") log.send.push({at, text: e.text, continues: e.continues});
    else if (e.do === "supersede") log.supersede.push({at});
    else if (e.do === "bubble") log.bubbles.push({at, utt: e.utt, status: e.status, text: e.text});
  };

  const requestPartial = async (at) => {
    const s = stream;
    s.busy = true;
    const p = await call({op: "partial"});
    q.push({at: at + p.ms + NET_MS, kind: "partial", s, p});
  };

  // Deliver everything due up to `now`, in time order.
  const drain = async (now) => {
    for (;;) {
      q.sort((a, b) => a.at - b.at);
      if (!q.length || q[0].at > now) return;
      const it = q.shift();
      if (it.kind === "timer") dispatch({type: "window_elapsed", at: it.at});
      else if (it.kind === "partial") {
        it.s.busy = false;
        if (stream !== it.s) continue;
        const ev = T.tmPartialEvent(it.p, it.s);
        ev.at = it.at;
        log.partials.push({at: it.at, ms: it.p.ms, spans: ev.spans, text: it.p.text});
        dispatch(ev);
        if (stream === it.s) {
          const d = await call({op: "feed", to: Math.min(n, Math.round(it.at / 1000 * RATE))});
          if (d.due) await requestPartial(it.at);
        }
      } else if (it.kind === "final") {
        const f = await call({op: "final"});
        q.push({at: it.at + f.ms + NET_MS, kind: "final_done", s: it.s, f});
      } else if (it.kind === "final_done") {
        const ok = !f_noise(it.f);
        dispatch({type: "clip_transcribed", at: it.at, capture_start: it.s.start, text: ok ? it.f.text : "",
                  noise: !ok, speaker: "jason", confidence: "high", token: "t" + (++seq)});
      } else if (it.kind === "cancel") await call({op: "cancel"});
    }
  };
  const f_noise = (f) => f.noise || !f.text;

  for (let e = FRAME; e <= n; e += FRAME) {
    const now = (e / RATE) * 1000;
    await drain(now);
    const chunk = x.subarray(e - FRAME, e);
    const r = H.vadStep(vad, H.frameDb(chunk), (FRAME / RATE) * 1000,
      {playing: false, flat: vad.inSpeech ? null : H.frameFlatness(chunk, RATE), maxMs: Infinity});
    vad = r.st;
    if (vad.inSpeech && vadOnAt == null) vadOnAt = now - vad.speechMs;
    if (!vad.inSpeech && vadOnAt != null) { log.vadOn.push([vadOnAt, now]); vadOnAt = null; }
    if (stream) {
      const d = await call({op: "feed", to: e});
      if (d.due && !stream.busy) await requestPartial(now);
    }
    if (r.event === "start") {
      const start = now - vad.speechMs;
      if (!stream) {
        const from = Math.max(0, e - FRAME - Math.round(H.CONV_PREROLL_MS / 1000 * RATE));   // the ring: 500 ms before this chunk
        stream = {id: "s" + (++seq), start, t0: (from / RATE) * 1000, busy: false};
        await call({op: "start", id: stream.id, from});
        await call({op: "feed", to: e});
      }
      dispatch({type: "vad_start", at: start});
    } else if (r.event === "end") {
      dispatch({type: "vad_end", at: now - vad.silenceMs});
    }
  }
  if (vadOnAt != null) log.vadOn.push([vadOnAt, (n / RATE) * 1000]);
  await drain(Infinity);

  // ── verdicts ──
  const silero = (ld.silero || []).map(([a, b]) => [a * 1000, b * 1000]);
  const inWord = (t) => truth.some(([, a, b]) => t >= a - WORD_PAD_MS && t <= b + WORD_PAD_MS)
    || silero.some(([a, b]) => t >= a && t <= b);
  // Sound with no words: the browser VAD hears something, but it is neither
  // within WORD_PAD_MS of a word of the whole-clip transcript nor speech to
  // Silero (breathing, a scream, room tone, a thump).
  const stretches = [];
  for (const [a, b] of log.vadOn) {
    let s = null;
    for (let t = a; t <= b; t += 10) {
      if (!inWord(t)) { if (s == null) s = t; }
      else if (s != null) { if (t - s >= STRETCH_MIN_MS) stretches.push([s, t]); s = null; }
    }
    if (s != null && b - s >= STRETCH_MIN_MS) stretches.push([s, b]);
  }
  const inStretch = (t) => stretches.some(([a, b]) => t >= a && t <= b);
  const viol = {opened: [], extended: [], reopened: []};
  // extended: the end-of-turn clock was moved to a "word" inside a no-word stretch
  for (const le of log.lastEnds) if (inStretch(le.lastEnd)) viol.extended.push(Math.round(le.lastEnd));
  // opened: a bubble (anything he'd see) or a send for an utterance whose first word lies in a stretch
  const firstBubble = new Map();
  for (const b of log.bubbles) if (b.status !== "dropped" && !firstBubble.has(b.utt)) firstBubble.set(b.utt, b);
  for (const [, b] of firstBubble) {
    const p = log.partials.filter(p => p.at <= b.at && p.spans.length).pop();
    if (p && inStretch(p.spans[0][0]) && p.spans.every(sp => inStretch(sp[0]))) viol.opened.push(Math.round(b.at));
  }
  // reopened: a supersede whose words lie in a stretch
  for (const s of log.supersede) {
    const p = log.partials.filter(p => p.at <= s.at && p.spans.length).pop();
    if (p && p.spans.slice(-2).every(sp => inStretch(sp[0]))) viol.reopened.push(Math.round(s.at));
  }
  const strayWords = log.partials.flatMap(p => p.spans.filter(sp => inStretch((sp[0] + sp[1]) / 2)).map(sp => Math.round(sp[0])));

  // One row per message sent: the end of turn (its last finalize) and the
  // send (after the final pass), against his last word before that end.
  const turns = log.send.map((sd) => {
    const f = log.finalize.filter(x => x.at <= sd.at).pop();
    const before = truth.filter(w => w[2] <= f.at + 1);
    const lw = before.length ? before[before.length - 1][2] : null;
    return {end_ms: Math.round(f.at - HEAD_MS), last_word_ms: lw == null ? null : Math.round(lw - HEAD_MS),
            end_after_last_word_ms: lw == null ? null : Math.round(f.at - lw),
            send_after_last_word_ms: lw == null ? null : Math.round(sd.at - lw),
            window_ms: f.window, unfinished: f.unfinished, continues: !!sd.continues};
  });
  // The old VAD path on the same clip: it was cut at VAD end (+ trail_ms
  // kept), and the turn ended a window (1.5 s default) after the VAD end.
  const oldEnd = meta.mode === "conv" ? HEAD_MS + clipMs - (meta.trail_ms || 0) + T.TM_WINDOW_DEFAULT_MS : null;
  const pms = log.partials.map(p => p.ms).sort((a, b) => a - b);
  const gaps = log.partials.slice(1).map((p, i) => p.at - log.partials[i].at).sort((a, b) => a - b);
  return {
    clip: path.split("/").pop().replace(".wav", ""), mode: meta.mode || "?", dur_s: +(clipMs / 1000).toFixed(2),
    old_text: meta.text || "", old_outcome: meta.outcome || "",
    truth_words: truth.length, last_word_ms: lastTruth == null ? null : Math.round(lastTruth - HEAD_MS),
    turns, sends: log.send.map(s => ({at: Math.round(s.at - HEAD_MS), text: s.text.slice(0, 120), continues: s.continues})),
    supersedes: log.supersede.length, cancelled_streams: log.cancel.length,
    old_vad_end_after_last_word_ms: oldEnd != null && lastTruth != null ? Math.round(oldEnd - lastTruth) : null,
    old_vad_turn_end_ms: oldEnd == null ? null : Math.round(oldEnd - HEAD_MS),
    finalizes: log.finalize.length,
    no_word_sound_s: +(stretches.reduce((a, [s, e]) => a + e - s, 0) / 1000).toFixed(1),
    stray_partial_words: strayWords.length,
    violations: viol,
    partials: log.partials.length,
    partial_ms_p50: pms.length ? pms[Math.floor(pms.length / 2)] : null,
    partial_ms_max: pms.length ? pms[pms.length - 1] : null,
    partial_gap_ms_p50: gaps.length ? gaps[Math.floor(gaps.length / 2)] : null,
    _debug: args.debug ? {truth: truth.map(w => [w[0], Math.round(w[1] - HEAD_MS), Math.round(w[2] - HEAD_MS)]),
      stretches: stretches.map(([a, b]) => [Math.round(a - HEAD_MS), Math.round(b - HEAD_MS)]),
      lastEnds: log.lastEnds.map(l => [Math.round(l.at - HEAD_MS), Math.round(l.lastEnd - HEAD_MS)]),
      partials: log.partials.map(p => [Math.round(p.at - HEAD_MS), p.text.split(" ").slice(-4).join(" "),
        p.spans.length ? Math.round(p.spans[p.spans.length - 1][1] - HEAD_MS) : null]),
      finalize: log.finalize.map(f => Math.round(f.at - HEAD_MS)), cancel: log.cancel} : undefined,
  };
}

const files = readdirSync(CLIPS).filter(f => f.endsWith(".wav") && f >= SINCE).sort();
const results = [];
for (const f of files) {
  let meta = {};
  try { meta = JSON.parse(readFileSync(join(CLIPS, f.replace(".wav", ".json")), "utf8")); } catch {}
  const r = await replay(join(CLIPS, f), meta);
  if (args.debug && f.includes(args.debug)) console.error(JSON.stringify(r._debug, null, 0));
  results.push(r);
  const t = r.turns.map(x => `${x.end_after_last_word_ms}/${x.send_after_last_word_ms}(w${x.window_ms}${x.unfinished ? "u" : ""})`).join(",") || "-";
  delete r._debug;
  const v = r.violations;
  console.error(`${r.clip} ${r.mode} ${r.dur_s}s words=${r.truth_words} turns=${r.turns.length} ` +
    `end/send after last word=${t} old=${r.old_vad_end_after_last_word_ms} noword=${r.no_word_sound_s}s ` +
    `stray=${r.stray_partial_words} viol=${v.opened.length}/${v.extended.length}/${v.reopened.length} ` +
    `p50=${r.partial_ms_p50}ms gap=${r.partial_gap_ms_p50}ms`);
}
py.stdin.end();
if (args.json) writeFileSync(args.json, JSON.stringify(results, null, 1));
const bad = results.filter(r => r.violations.opened.length || r.violations.extended.length || r.violations.reopened.length);
console.log(JSON.stringify({clips: results.length, with_violations: bad.map(r => r.clip)}));
process.exit(bad.length ? 1 : 0);
