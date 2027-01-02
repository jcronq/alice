// conversation-line.js — the page as a line into the one conversation on the server
// (WS /api/voice/conversation, docs/components/conversation.md). The microphone goes up, her voice
// comes down, and the page shows what the server says. Whose turn it is, what is recognised, said,
// kept or private is decided there, for the page as for the app and a phone call: no rule about any
// of that belongs in this file.
//
//   HerVoice    her sound: queued, played without gaps, thrown away at once; and how much of it was heard
//   HerWords    what she says, on the screen when it is heard (as-said.js draws it)
//   EngineLine  the socket: what is said on it, and what happens when it breaks
//   talkOnLine  both in <alice-chat>, instead of the page's own engine (which stays for whoever
//               the server hasn't switched this on for)
import { frameDb, frameFlatness, pcm16, Resampler, vadInit, vadStep } from "./chat-helpers.js";
import { FETCH_MS, placeIn } from "./as-said.js";

export const LINE_OUT_RATE = 24000;
/** So much of her voice is there before it begins; on a mobile network, or once it has run dry, the second. */
export const LINE_START_MS = [100, 200];
/** The end of an answer may be shorter than that: so long it waits for more. */
export const LINE_PATIENCE_MS = 300;
export const LINE_FADE_MS = 10;
export const LINE_RETRY_MS = [300, 1000, 2000, 4000, 8000, 15000];
/** Broken for longer than this, he is told. */
export const LINE_HICCUP_MS = 1500;
export const LINE_ANSWER_MS = 15000;
/** So much sound waits in the browser (8 s of it): the line is dead. A console that is only busy catches up. */
export const LINE_STUCK_BYTES = 8 * 32000;
export const LINE_STILL_MS = 10000;
const STILL_PREROLL_MS = 500;
const PIECE_MS = 100;              // at most, in one frame

export class HerVoice {
  /** ``ctx``: () → the AudioContext the microphone runs in, so that her echo is cancelled.
   *  ``onQuiet``: the last of it has been played. ``onStop``: it is going to be thrown away. */
  constructor({ctx, onQuiet = () => {}, onStop = () => {}, mobile = false}) {
    Object.assign(this, {ctx, onQuiet, onStop, needed: LINE_START_MS[mobile ? 1 : 0]});
    this._drop();
  }

  _drop() {
    Object.assign(this, {waiting: [], waitingMs: 0, until: 0, playing: [], last: 0, pos: 0, out: null, dryAt: 0, piece: null});
    clearTimeout(this._patience);
    clearTimeout(this._quiet);
    this._patience = this._quiet = 0;
  }

  /** Can she be heard, or is it just about to begin? */
  get speaking() {
    const ctx = this.ctx();
    return this.waiting.length > 0 || !!ctx && this.until > ctx.currentTime;
  }

  /** What is added from here on is a piece of its own. ``heard()``: how much of it has been played, in ms; null: it hasn't
   *  begun. Counted from what really came out: a gap in the middle doesn't count, nor what is still on its way to the ear. */
  mark() {
    const piece = this.piece = {spans: []};
    return {heard: () => {
      const ctx = this.ctx(), at = ctx ? ctx.currentTime - (ctx.outputLatency || 0) : 0;
      if (!ctx || !piece.spans.length || at < piece.spans[0][0]) return null;
      return piece.spans.reduce((ms, [from, long]) => ms + Math.max(0, Math.min(at - from, long)) * 1000, 0);
    }};
  }

  /** 16-bit mono, LINE_OUT_RATE. */
  add(bytes) {
    const ctx = this.ctx();
    if (!ctx) return;
    const x = this._toRate(new Int16Array(bytes, 0, bytes.byteLength >> 1), ctx.sampleRate);
    if (!x.length) return;
    this.waiting.push([x, this.piece]);
    this.waitingMs += x.length / ctx.sampleRate * 1000;
    if (this.until && this.until <= ctx.currentTime) {       // it ran dry in the middle: a line that needs more in hand
      if (ctx.currentTime - this.until < LINE_PATIENCE_MS / 1000) this.needed = LINE_START_MS[1];
      this.until = 0;
    }
    if (this.until || this.waitingMs >= this.needed) this._play(ctx);
    else if (!this._patience) this._patience = setTimeout(() => { this._patience = 0; if (this.waiting.length) this._play(ctx); }, LINE_PATIENCE_MS);
  }

  /** Away with what hasn't been played. What is added afterwards is new. */
  stop() {
    this.onStop();
    const {out, playing} = this, ctx = this.ctx();
    this._drop();
    if (!out || !ctx) return;
    const end = ctx.currentTime + LINE_FADE_MS / 1000;
    try {
      out.gain.setValueAtTime(1, ctx.currentTime);
      out.gain.linearRampToValueAtTime(0, end);
      for (const p of playing) p.stop(end);
    } catch {}
  }

  // From piece to piece without a seam: the last sample of one is the first neighbour of the next.
  _toRate(pcm, rate) {
    const step = LINE_OUT_RATE / rate, out = [];
    let {pos, last} = this;
    for (; pos < pcm.length; pos += step) {
      const i = Math.floor(pos), a = i ? pcm[i - 1] : last;
      out.push((a + (pcm[i] - a) * (pos - i)) / 32768);
    }
    this.pos = pos - pcm.length;
    if (pcm.length) this.last = pcm[pcm.length - 1];
    return Float32Array.from(out);
  }

  _play(ctx) {
    clearTimeout(this._patience);
    this._patience = 0;
    if (!this.out) { this.out = ctx.createGain(); this.out.connect(ctx.destination); }
    // On whole samples, one piece begins where the last one ended.
    let at = this.until ? Math.round(this.until * ctx.sampleRate) : Math.ceil((ctx.currentTime + 0.005) * ctx.sampleRate);
    for (const [x, piece] of this.waiting) {
      const buf = ctx.createBuffer(1, x.length, ctx.sampleRate), src = ctx.createBufferSource();
      buf.getChannelData(0).set(x);
      src.buffer = buf;
      src.connect(this.out);
      src.onended = () => { this.playing = this.playing.filter(p => p !== src); };
      src.start(at / ctx.sampleRate);
      this.playing.push(src);
      if (piece) piece.spans.push([at / ctx.sampleRate, x.length / ctx.sampleRate]);
      at += x.length;
    }
    this.waiting = [];
    this.waitingMs = 0;
    this.until = at / ctx.sampleRate;
    if (!this._quiet) this._listen(ctx);
  }

  _listen(ctx) {
    this._quiet = setTimeout(() => {
      this._quiet = 0;
      if (this.speaking) this._listen(ctx); else this.onQuiet();
    }, Math.max(0, this.until - ctx.currentTime) * 1000 + 20);
  }
}

const ink = (s) => s.replace(/\s+/g, "");
const letters = (s) => s.replace(/[^\p{L}\p{N}]+/gu, "").slice(0, 20);
/** Is it another text altogether ("I've written it in the chat"), or only without the marks (**bold**)? */
const another = (written, said) => { const w = letters(written), s = letters(said); return !w.startsWith(s) && !s.startsWith(w); };

/** Her words, when they are heard. The server says in front of each piece of sound what is on the screen for it
 *  (``words``), in which message, and when each word is said. */
export class HerWords {
  /** ``told``: () → the page's AsSaid. ``open(id, text)``: the message with this id as AsSaid knows it, or null if it isn't
   *  one, or stands there already. ``frame``: requestAnimationFrame. */
  constructor({voice, told, open, frame = f => requestAnimationFrame(f)}) {
    Object.assign(this, {voice, told, open, frame, texts: new Map(), pieces: new Map(), queue: [], _on: false});
  }

  coming(w) {
    const sound = this.voice.mark(), id = String(w.id || ""), at = Array.isArray(w.at) ? w.at.map(Number) : [];
    let x = this.texts.get(id), p = this.pieces.get(w.n);
    if (!x) { this._forget(); this.texts.set(id, x = {text: "", t: null}); }
    if (!p) {
      const text = String(w.text || ""), gap = x.text && !/\s$/.test(x.text) && !/^\s/.test(text) ? " " : "";
      p = {id, from: x.text.length, to: x.text.length + gap.length + text.length, part: null};
      x.text += gap + text;
      this.pieces.set(w.n, p);
    }
    if (!x.t || x.t.whole) { x.t = this.open(id, x.text.slice(0, p.to), p.from); p.part = null; }
    if (!x.t) return;                          // a greeting, "still looking"; or it stands there already
    const {t} = x, told = this.told();
    t.cut = false;
    if (!t.row && !t.held) told.retext(t, x.text);
    else if (another(t.text, x.text)) { told.release(t.key); return; }       // nothing to wait for
    if (!p.part || p.part.t !== t) told.shown(p.part = told.add(t, placeIn(t.text, x.text, p.to)));
    this._finished(x);
    this.queue.push({part: p.part, at, heard: sound.heard, begun: false, waits: false});
    this._run();
  }

  /** The message is there as it is stored. */
  stored(t) {
    for (const x of this.texts.values()) if (x.t === t) this._finished(x);
  }
  // It is over when all of it was told, or if it is written with marks that she doesn't say. What is left (a link nobody
  // reads out) comes when it stays quiet (``hold``).
  _finished({t, text}) {
    const all = ink(t.text), said = ink(text);
    if (t.row && another(t.text, text)) this.told().release(t.key);
    else if (t.row && (said.length >= all.length || !all.startsWith(said))) this.told().write(t, t.text, true);
  }
  /** Is something of it still going to be heard? */
  busy(t) { return t.cut || this.queue.some(p => p.part.t === t); }

  /** She was silenced: what stands there is what was heard. If she says it after all, it is told again. */
  hush() {
    const told = this.told();
    this.queue = [];
    if (!told) return;
    told.hush();
    for (const {t} of this.texts.values()) {
      if (!t || t.whole) continue;
      if (!t.final) t.cut = true;
      if (!t.waiting) t.stopped = false;       // all that was told of it was heard
    }
  }

  _forget() {                                  // it may be on for hours
    if (this.texts.size < 20) return;
    const [old] = this.texts.keys();
    this.texts.delete(old);
    for (const [n, p] of this.pieces) if (p.id === old) this.pieces.delete(n);
  }

  _run() {
    if (this._on) return;
    this._on = true;
    const tick = () => {
      this.look();
      this._on = this.queue.length > 0;
      if (this._on) this.frame(tick);
    };
    tick();
  }

  look() {
    const told = this.told();
    for (let p; (p = this.queue[0]);) {
      const next = this.queue.length > 1 && this.queue[1].heard() != null, ms = p.heard();
      if (!p.begun && (next || ms != null)) {
        p.begun = true;
        told.begin(p.part, {get currentTime() { return (p.heard() || 0) / 1000; }}, p.at);
      }
      // Its last word may still sound, but there is nothing left to show.
      if (next || p.begun && ms >= (p.at.at(-1) || 0)) { told.end(p.part); this.queue.shift(); continue; }
      if (!p.begun && !p.waits) { p.waits = true; told.wait(p.part); }
      return;
    }
  }
}

export class EngineLine {
  /** ``url``: of the socket, without the scheme's difference: /api/voice/conversation is asked by GET whether it is on.
   *  ``voice``: a HerVoice. ``onChange``: what there is to see has changed. ``onOver(why)``. ``onHeard(text, state)``: what he is
   *  saying, so far. ``onWords(m)``: what she says with the sound that comes next. ``onAnew``: the old conversation couldn't
   *  be gone on with, this is another. ``onSignedOut``. */
  constructor({url, voice, onChange = () => {}, onOver = () => {}, onHeard = () => {}, onWords = () => {}, onAnew = () => {}, onSignedOut = () => {},
               now = () => performance.now(), socket = u => new WebSocket(u), ask = lineIsOn}) {
    Object.assign(this, {url, voice, onChange, onOver, onHeard, onWords, onAnew, onSignedOut, now, socket, ask});
    Object.assign(this, {id: "", state: "", ready: false, over: "", tries: 0, resumeMs: 0, downAt: 0, stood: false, muted: false, taken: false,
      echoes: false, mayBeStill: false, ws: null});
    this._quietAgain();
  }

  _quietAgain() { Object.assign(this, {vad: vadInit(), loudAt: this.now(), held: [], stillMs: 0}); }

  /** What to show. "Listening" only while his sound really goes out. */
  get view() {
    if (!this.ready && this.tries && this.now() - this.downAt >= LINE_HICCUP_MS) return "reconnecting";
    if (!this.stood) return "starting";
    if (this.taken) return "taken";
    if (this.voice.speaking) return "speaking";
    if (this.state === "listening" && this.muted) return "muted";
    return this.ready || this.state !== "listening" ? this.state || "starting" : "starting";
  }

  start() {
    if (this.over || this.ws || this._again) return;
    this.downAt = this.now();
    this._connect();
  }

  _connect() {
    this._again = 0;
    let ws;
    try { ws = this.ws = this.socket(this.url); } catch { this._broken(); return; }
    ws.binaryType = "arraybuffer";
    this._late = setTimeout(() => { if (this.ws === ws) this._broken(); }, LINE_ANSWER_MS);
    ws.onopen = () => {
      if (this.ws !== ws) return;
      const back = this.id && this.now() - this.downAt < this.resumeMs;
      if (!back) this.id = "";
      this._say({type: "hello", v: 1, ...(back ? {resume: this.id} : this.stood ? {again: true} : {}),
        ...(this.echoes ? {echo: "none"} : {})});
    };
    ws.onmessage = (ev) => { if (this.ws === ws) this._got(ev.data); };
    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      if (ev && ev.code === 1008) { this._end("signed_out"); this.onSignedOut(); return; }
      this._broken();
    };
  }

  _say(msg) { try { this.ws.send(JSON.stringify(msg)); } catch {} }

  _got(data) {
    if (typeof data !== "string") { if (!this.taken) this.voice.add(data); return; }
    let m;
    try { m = JSON.parse(data); } catch { return; }
    if (m.type === "ready") {
      clearTimeout(this._late);
      if (m.id !== this.id) { this.state = "listening"; if (this.stood) this.onAnew(); }
      Object.assign(this, {id: m.id, resumeMs: (m.resume_s || 0) * 1000, mayBeStill: m.still === true, ready: true, stood: true, readyAt: this.now()});
      this._quietAgain();
      if (this.muted) this._say({type: "mute", on: true});     // a new line knows nothing of it
      if (this.taken) this._say({type: "interrupted", on: true});
    } else if (m.type === "stop") this.voice.stop();
    else if (m.type === "state") { this.state = String(m.state); this.tries = 0; }
    else if (m.type === "heard") { this.onHeard(String(m.text || ""), String(m.state || "")); return; }
    else if (m.type === "words") { if (!this.taken) this.onWords(m); return; }
    else if (m.type === "over") { this._told(String(m.why || "error")); return; }
    else return;
    this.onChange();
  }

  _told(why) {
    // He hasn't ended it, nor has she: we were away for too long, or something broke. So begin anew.
    if (this.stood && (why === "unavailable" || why === "error")) { this.id = ""; this._broken(); return; }
    this._end(why);
    this.onOver(why);
  }

  // The line is gone. If it is back soon, she goes on where she was.
  _broken() {
    if (this.over) return;
    this._leave();
    if (this.ready) {
      this.downAt = this.now();
      if (this.downAt - this.readyAt > 10000) this.tries = 0;
    }
    this.ready = false;
    this.voice.stop();
    this._again = setTimeout(() => this._connect(), LINE_RETRY_MS[Math.min(this.tries++, LINE_RETRY_MS.length - 1)]);
    setTimeout(() => { if (!this.over) this.onChange(); }, LINE_HICCUP_MS + 20);
    this.onChange();
    if (!this.stood || this.tries > 1) this._look();
  }

  // Is it the network, or is it switched off, or has he been signed out?
  async _look() {
    const on = await this.ask(this.url).catch(() => null);
    if (this.over || this.ready) return;
    if (on === "signed_out") { this._end(on); this.onSignedOut(); }
    else if (on === false) { this._end("off"); this.onOver("off"); }
  }

  /** There is a network again, or he looks at the page: don't wait for the next try. */
  wake() { if (this._again) { clearTimeout(this._again); this.tries = 0; this._connect(); } }

  _leave() {
    const ws = this.ws;
    this.ws = null;
    clearTimeout(this._late);
    clearTimeout(this._again);
    this._again = 0;
    if (ws) { try { ws.close(); } catch {} }
  }

  _end(why) {
    this.over = this.over || why;
    this.ready = false;
    this._leave();
    this.voice.stop();
  }

  /** The microphone, at its own rate, all the time. Without a line it is lost: nothing is sent later. */
  sound(x, rate) {
    if (!this.ready || this.muted || this.taken) return;
    if (this.ws.bufferedAmount > LINE_STUCK_BYTES) { this._broken(); return; }
    if (!this.down || this.down.rate !== rate) this.down = Object.assign(new Resampler(rate), {rate});
    const y = this.down.add(x), n = 16 * PIECE_MS;
    for (let i = 0; i < y.length; i += n) this._piece(y.subarray(i, i + n));
  }

  // A room in which nothing is heard for a while costs a word a second instead of 32 KB.
  _piece(y) {
    const ms = y.length / 16;
    this.vad = vadStep(this.vad, frameDb(y), ms, {playing: this.voice.speaking, flat: frameFlatness(y, 16000), maxMs: Infinity}).st;
    if (this.vad.inSpeech || this.vad.onsetMs > 0 || !["listening", "waiting"].includes(this.state)) this.loudAt = this.now();
    if (!this.mayBeStill || this.now() - this.loudAt < LINE_STILL_MS) {
      this._still(1);
      for (const h of this.held.splice(0)) this._send(h);
      this._send(y);
      return;
    }
    this.held.push(y);
    while (this.held.reduce((s, h) => s + h.length, 0) / 16 > STILL_PREROLL_MS) this.stillMs += this.held.shift().length / 16;
    this._still(1000);
  }
  _still(least) { if (this.stillMs >= least) { this._say({type: "still", ms: Math.round(this.stillMs)}); this.stillMs = 0; } }
  _send(y) { try { this.ws.send(pcm16(y)); } catch {} }

  mute(on) { if (this.muted === on) return; this.muted = on; this.held = []; this.stillMs = 0; if (this.ready) this._say({type: "mute", on}); }

  /** The system has given the sound to something else (a call, an alarm), or it is his again. */
  interrupted(on) {
    if (this.taken === on || this.over) return;
    this.taken = on;
    this._quietAgain();
    if (on) this.voice.stop();
    if (this.ready) this._say({type: "interrupted", on});
  }

  /** Can the browser take her voice out of his microphone? If not, only a tap stops her. */
  cancels(yes) {
    if (this.echoes === !yes) return;
    this.echoes = !yes;
    if (this.ready) this._say({type: "echo", on: yes});
  }

  /** He taps: enough of this answer; or, while only her name counts, "I mean you". */
  tap() {
    if (this.taken) { this.resume(); return; }
    if (this.ready && this.state === "waiting" && !this.voice.speaking) { this._say({type: "wake"}); return; }
    this.voice.stop();
    if (this.ready) this._say({type: "stop"});
  }

  /** He ends it. What he said last still gets its answer, in the chat. */
  bye() {
    if (this.over) return;
    if (this.ready) this._say({type: "bye"});
    this._end("bye");
  }
}

/** true | false | "signed_out". Throws if nobody answers. */
export async function lineIsOn(url) {
  const r = await fetch(url, {credentials: "same-origin", cache: "no-store"});
  if (r.status === 401) return "signed_out";
  if (!r.ok) return r.status === 404 ? false : null;
  return (await r.json()).on === true;
}

/** Why it is over, for him. The others need no words. */
export const LINE_OVER = {
  elsewhere: "You went on with Alice on another device.",
  on_the_phone: "You're on the phone with Alice.",
  not_allowed: "Conversation isn't switched on for this account.",
  goodbye: "Goodbye.",
  unavailable: "Alice can't talk right now. Try again in a moment.",
  error: "The conversation broke off.",
};

// What he is saying, until it stands in the chat. Some of it never does ("can you hear me?").
// Once it is sent it is a bubble of its own (LINE_SENT) until its message is there: what he says next stands below it.
const BUBBLE = "line", BUBBLE_MS = 6000;
export const LINE_SENT = "line-sent";

/** Carry conversation ``c`` of <alice-chat> ``el`` on a line. ``held``: one that he has just ended and wants back. */
export function talkOnLine(el, c, held = null) {
  const mic = () => el._conv === c ? el._mic : null;
  const url = new URL(el._voiceUrl + "/conversation", location.href);
  const mobile = !!(navigator.connection && navigator.connection.type === "cellular");
  const wsUrl = Object.assign(new URL(url), {protocol: url.protocol === "https:" ? "wss:" : "ws:"}).href;
  let ctx = null;                                     // it outlives a microphone that is opened again
  const line = held && !held.over ? held : new EngineLine({url: url.href, socket: () => new WebSocket(wsUrl),
    voice: new HerVoice({mobile, ctx: () => ctx, onQuiet: () => line.onChange()})});
  line.voice.ctx = () => ctx;
  if (!line.words) {
    line.words = new HerWords({voice: line.voice, told: () => el._told, open: (id, text, from) => el._lineSays(id, text, from)});
    line.voice.onStop = () => line.words.hush();
  }
  line.onWords = (m) => { if (el._conv === c) line.words.coming(m); };
  line.onAnew = () => { if (el._conv === c) el._lineOver(); };
  // A message that is there, and she hasn't said all of it. Will she? If it stays quiet, it needn't wait for her.
  line.hold = (t) => {
    let since = performance.now();
    const look = () => {
      if (t.whole || el._told.get(t.key) !== t) return;
      if (line.voice.speaking || line.words.busy(t) || line.ready && line.state === "speaking") since = performance.now();
      if (performance.now() - since >= FETCH_MS) el._told.release(t.key); else setTimeout(look, 250);
    };
    look();
  };
  line.onChange = () => { if (el._conv === c) el._convPaint(); };
  line.onSignedOut = () => { if (el._conv === c) el._convStop(""); el._authCheck({force: true}); };
  line.onHeard = (text, state) => {
    if (el._conv !== c) return;
    if (!text) { el._removeLiveBubble(BUBBLE); return; }
    el._convBubble(c, {utt: BUBBLE, text, status: state});
    if (state !== "sent") return;
    el._renameLiveBubble(BUBBLE, LINE_SENT);
    clearTimeout(c.bubble);
    c.bubble = setTimeout(() => { if (el._conv === c) el._removeLiveBubble(LINE_SENT); }, BUBBLE_MS);
  };
  line.onOver = (why) => {
    if (el._conv !== c) return;
    if (!line.stood && ["off", "not_allowed", "unavailable"].includes(why)) {      // not here, or not now
      c.line = null;
      el._convArmIdle();
      el._convOwnEngine(c);
      return;
    }
    el._convStop("line");
    el._setVoiceStatus(LINE_OVER[why] || "");
  };
  // The microphone is open, for the first time or again.
  const opened = () => {
    const m = mic();
    if (!m) return;
    ctx = m.ctx;
    const [track] = m.stream.getAudioTracks();
    const look = () => { if (mic() === m) { line.interrupted(track.muted || ctx.state !== "running"); el._convPaint(); } };
    track.onmute = track.onunmute = ctx.onstatechange = look;
    // The system took it for good: a tap brings it back.
    track.onended = () => {
      if (mic() !== m) return;
      line.interrupted(true);
      el._releaseMic({keepCtx: true});
      Object.assign(c, {micPaused: true, state: "paused"});
      el._convPaint();
    };
    line.cancels((track.getSettings ? track.getSettings() : {}).echoCancellation !== false);
    line.mute(!!c.muted);
    look();
    line.start();
  };
  // The browser may only let it sound again when he taps.
  const resume = () => { if (ctx) ctx.resume().catch(() => {}); };
  return Object.assign(line, {opened, resume});
}
