// Turn-taking for a phone call: <alice-chat>'s own conversation mode without
// the browser. Same voice detection (chat-helpers.js) and same turn machine
// (turn-machine.js, word mode); this file only does what alice-chat.js's _conv*
// methods do between them. If a rule about whose turn it is seems to belong
// here, it belongs in turn-machine.js.
//
// Runs as a child of the console (backend/calls/turns.py): one JSON request
// per line in, one JSON answer per line out, in order. It has no clock and no
// timers: every request carries ``at`` (ms), and a timer the machine asked for
// fires on the first request after it is due (audio comes every 20-40 ms).
//
//   {t: "start", at, interrupt}          first of all: what stops her (TM_INTERRUPTS)
//   {t: "pcm", at, rate, b64, playing, busy, voice}   int16 mono that ended at ``at``;
//        ``busy``: part of an answer is still to be said; ``voice``: while she speaks, has a
//        voice that isn't hers just begun (calls/ear.py)?
//   {t: "partial", at, id, msg}          stream_stt's partial for stream ``id``
//   {t: "final", at, id, res}            the final transcript of that stream; its voice_token comes
//                                        back in the send's ``tokens`` and changes nothing here
//   {t: "sent", at, turn}                the turn's message was taken in
//   {t: "reply", at, key, kind, turn}    Alice's answer to that turn is complete
//   {t: "tts_started", at} {t: "tts_ended", at, more}
//   {t: "draft", at, text, from, final}  what can be said of a message that is still
//        being written? One effect: {do: "say", items: [text], next}
//
// Answer: {fx: [...], can_speak, hearing, onset, waiting}. ``onset``: a sound has
// just begun that may turn out to be the caller speaking. ``fx``: the machine's own
// send / stop_tts / duck / unduck / reply / check / cut / go_on effects, plus
//   {do: "stream_start", id, samples}    open a stream with the last ``samples``
//                                        samples received, then all that follow
//   {do: "stream_final", id} / {do: "stream_cancel", id}
import {createInterface} from "node:readline";
import {pathToFileURL} from "node:url";

const SRC = new URL("../../../../web_components/alice_chat/src/", import.meta.url);
const H = await import(new URL("chat-helpers.js", SRC));
const T = await import(new URL("turn-machine.js", SRC));

// On the phone a pause of 2.5 s is long. A sentence that sounds finished ends
// the turn sooner; one that trails off ("and then…") waits as in the console, and
// longer after an "uh". Too soon does little harm: she begins to think, and what he
// adds is added, as nothing was said yet.
export const CALL_ASKED_MS = 600;
export const CALL_SAID_MS = 800;
export const CALL_HESITATES_MS = 3000;
const LEFT_OPEN = new Set(("and so but then or because cause like if the a an to of can could would should will " +
  "we i my your our also when while just maybe").split(" "));
export function wordEndMs(text) {
  const last = text.toLowerCase().replace(/'/g, "").match(/([a-z0-9-]+)[^a-z0-9]*$/)?.[1] ?? "";
  if (T.tmIsFiller(last)) return CALL_HESITATES_MS;
  if (/\?["')\]]*$/.test(text.trim()) && !LEFT_OPEN.has(last)) return CALL_ASKED_MS;      // "Where are you?"
  return H.awaitsMore(text) ? T.TM_WORD_END_MS : CALL_SAID_MS;
}

// A voice gets its first word within about this long; a noise never does.
export const ONSET_MS = 1200;

// So much of a voice has gone by when it is known to be one.
const VOICE_MS = 130;
const VOICE_PREROLL_MS = 300;   // more would be her own words coming back

const PASS_ON = new Set(["send", "stop_tts", "duck", "unduck", "reply", "check", "cut", "go_on"]);

// Short pieces, so that it is known what was heard, and a first word at once.
function draft({text, from, final}) {
  const {items, next} = H.draftSpeech(text, from, {final, maxChars: 90, minFirst: 3});
  return {do: "say", items: items.map(i => i.text ?? i.block), next};
}

export class CallTurns {
  constructor() {
    this.tm = null;
    this.vad = H.vadInit();
    this.stream = null;       // {id, start, t0}
    this.finals = new Map();  // id → capture start, awaiting the final transcript
    this.looks = {id: "", text: "", n: 0};   // what was heard last, and how often in a row
    this.timers = [];
    this.seq = 0;
    this.held = 0;            // samples since the last stream ended (pre-roll)
    this.quietUntil = 0;
    this.busy = false;
    this.passed = false;      // a sound over her voice that wasn't taken for his
    this.fx = [];
  }

  step(req) {
    this.fx = [];
    if (req.t === "draft") return {fx: [draft(req)]};
    if (!this.tm) this.tm = T.tmInit({at: req.at, words: true, windowDefaultMs: T.TM_WINDOW_CONV_MS,
                                      wordEndMs, interrupt: req.interrupt});
    while (this.timers.length && Math.min(...this.timers) <= req.at) {
      const due = Math.min(...this.timers);
      this.timers = this.timers.filter(x => x !== due);
      this._dispatch({type: "window_elapsed", at: req.at});
    }
    this[`_${req.t}`](req);
    return {
      fx: this.fx,
      can_speak: T.tmCanSpeak(this.tm),
      hearing: T.tmHearing(this.tm),
      onset: !!this.stream && req.at - this.stream.start < ONSET_MS,
      waiting: Object.values(this.tm.turns).some(t => t.status === "inflight"),
    };
  }

  _dispatch(ev) {
    const {st, effects} = T.tmStep(this.tm, {...ev, busy: this.busy});
    this.tm = st;
    for (const e of effects) {
      if (e.do === "arm") this.timers.push(e.at);
      else if (e.do === "finalize") this._close(e.capture_start, "stream_final");
      else if (e.do === "cancel_stream") this._close(e.capture_start, "stream_cancel");
      else if (PASS_ON.has(e.do)) this.fx.push(e);
    }
  }

  _close(start, how) {
    const s = this.stream;
    if (!s || s.start !== start) return;
    this.stream = null;
    this.held = Infinity;     // the next stream may reach back into this one
    this.vad = {...this.vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0};
    if (how === "stream_final") this.finals.set(s.id, s.start);
    this.fx.push({do: how, id: s.id});
  }

  _start() {}

  _pcm({at, rate, b64, playing, busy, voice}) {
    this.busy = !!busy;
    const raw = Buffer.from(b64, "base64");
    const x = new Float32Array(raw.length >> 1);
    for (let i = 0; i < x.length; i++) x[i] = raw.readInt16LE(i * 2) / 32768;
    const ms = x.length / rate * 1000;
    if (playing) this.quietUntil = at + H.CONV_REOPEN_GRACE_MS;
    let {st, event} = H.vadStep(this.vad, H.frameDb(x), ms, {
      playing: at < this.quietUntil || playing,
      flat: H.frameFlatness(x, rate),
      maxMs: Infinity,        // word mode: loudness never ends a turn
      endSilenceMs: this.tm.tentative ? H.CONV_TENTATIVE_END_SILENCE_MS : undefined,   // may she go on?
    });
    if (voice) {              // surer than loudness, and sooner
      if (!st.inSpeech) st = {...st, inSpeech: true, speechMs: VOICE_MS, totalMs: VOICE_MS, runMs: VOICE_MS,
                              silenceMs: 0, onsetMs: 0, onE: 0, onF: 0, onPk: -Infinity, pend: []};
      event = "start";
    } else if (voice === false && event === "start") {      // loud, but no voice, or her own
      event = null;
      this.passed = true;
    } else if (voice == null && this.passed) {              // she has finished, and it goes on
      if (st.inSpeech) event = "start";
    }
    if (event || !st.inSpeech) this.passed = false;
    this.vad = st;
    if (this.stream && !T.tmStreamOpen(this.tm, this.stream.start)) {
      this._close(this.stream.start, "stream_cancel");
    }
    if (event === "start") {
      const start = at - st.speechMs;
      if (!this.stream) {
        const want = x.length + Math.round(rate * (voice ? VOICE_PREROLL_MS : H.CONV_PREROLL_MS) / 1000);
        const samples = Math.min(want, this.held + x.length);
        this.stream = {id: `s${++this.seq}`, start, t0: at - samples / rate * 1000};
        this.fx.push({do: "stream_start", id: this.stream.id, samples});
      }
      this._dispatch({type: "vad_start", at: start, voice});
    } else if (event === "end") {
      this._dispatch({type: "vad_end", at: at - st.silenceMs});
    }
    this.held += x.length;
  }

  _partial({at, id, msg}) {
    if (!this.stream || this.stream.id !== id) return;
    const text = String(msg.text || ""), again = this.looks.id === id && this.looks.text === text;
    this.looks = {id, text, n: again ? this.looks.n + 1 : 1};
    this._dispatch({...T.tmPartialEvent(msg, this.stream), at});
  }

  _final({at, id, res}) {
    const start = this.finals.get(id);
    if (start == null) return;
    this.finals.delete(id);
    let text = String((res && res.text) || "");
    // A short "Wait!" that stopped her is sometimes lost in the final pass. There was a
    // voice, and look after look had the word: then that is what he said.
    if (res && !res.noise && T.tmAgrees(text) && this.tm.over && this.looks.id === id && this.looks.n > 1
        && T.tmCutsIn(this.looks.text)) text = this.looks.text;
    const speechMs = res && res.speech_s != null ? res.speech_s * 1000 : null;
    const noise = !res || !!res.noise || !text || H.transcriptVerdict(text, {speechMs}).action === "drop";
    this._dispatch({type: "clip_transcribed", at, capture_start: start, text: noise ? "" : text, noise,
                    speaker: "", confidence: "none", token: (res && res.voice_token) || null});
  }

  _sent({at, turn}) { this._dispatch({type: "turn_ingested", at, turn}); }

  _reply({at, key, kind, turn}) {
    this._dispatch({type: "reply_arrived", at, key, kind, ...(turn ? {turn} : {})});
    this.tm.queued = false;   // the session keeps its own queue; much of it has been said
  }

  _tts_started({at}) { this._dispatch({type: "tts_started", at}); }
  _tts_ended({at, more}) { this._dispatch({type: "tts_ended", at, more: !!more}); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const turns = new CallTurns();
  for await (const line of createInterface({input: process.stdin})) {
    if (line.trim()) process.stdout.write(JSON.stringify(turns.step(JSON.parse(line))) + "\n");
  }
}
