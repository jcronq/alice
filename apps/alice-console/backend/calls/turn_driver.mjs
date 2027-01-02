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
//   {t: "start", at, interrupt, wait, sounds}    first of all: what stops her (TM_INTERRUPTS), and how
//        long after the last word a finished sentence ends their turn (ms). ``sounds``: her
//        listening sounds, if they are on: {people, sounds: [{id, kind, ms}]} (listening-sounds.js)
//   {t: "who", at, speaker}              whose voice their last message was, for the listening sounds
//   {t: "pcm", at, rate, b64, playing, busy, voice, talking, unsure}   int16 mono that ended at ``at``;
//        ``busy``: part of an answer is still to be said; ``voice``: while she speaks, has a
//        voice that isn't hers just begun (calls/ear.py)? ``talking``: there is one;
//        ``unsure``: it may be a noise, so she goes on as she is until there is a word
//   {t: "partial", at, id, msg}          stream_stt's partial for stream ``id``
//   {t: "heard", at, id, text}           …transcribed in a pause: how it reads as a whole
//   {t: "final", at, id, res}            the final transcript of that stream; its voice_token comes
//                                        back in the send's ``tokens`` and changes nothing here
//   {t: "sent", at, turn}                the turn's message was taken in
//   {t: "reply", at, key, kind, turn}    Alice's answer to that turn is complete
//   {t: "tts_started", at} {t: "tts_ended", at, more}
//   {t: "forget", at}                    what they have said so far was only a hello
//   {t: "unsaid", at, turn}              that message was for nobody here: no word of it is kept
//   {t: "hang_up", at, now}              the call is over: what they have said so far is all. ``now``:
//        and the final transcript of it takes too long
//   {t: "draft", at, text, from, final}  what can be said of a message that is still
//        being written? One effect: {do: "say", items: [text], next}
//
// Answer: {fx: [...], can_speak, hearing, onset, waiting}. ``onset``: a sound has
// just begun that may turn out to be the caller speaking. ``fx``: the machine's own
// send / stop_tts / duck / unduck / reply / check / cut / go_on / bubble effects, plus
//   {do: "stream_start", id, samples}    open a stream with the last ``samples``
//                                        samples received, then all that follow
//   {do: "speech", id, stop}             somebody really speaks: words that would stop her, in TM_LOOKS looks
//                                        in a row or in the final transcript. Once per stream. ``stop``: "stop",
//                                        "wait" or the like is among them; the final pass loses one now and then
//   {do: "ahead", text}                  they have paused: their message, if that was all
//   {do: "sound", id} / {do: "sound_stop"}    a listening sound; it isn't speech, nothing waits for it
//   {do: "stream_final", id} / {do: "stream_cancel", id}
//   ``agrees`` with a send: only "yeah" or the like, which a cough is taken for, too
//   ``open`` with a send after hang_up: the sentence breaks off
//   ``ids`` with a send: the streams it was said in
import {createInterface} from "node:readline";
import {pathToFileURL} from "node:url";

const SRC = new URL("../../../../web_components/alice_chat/src/", import.meta.url);
const H = await import(new URL("chat-helpers.js", SRC));
const T = await import(new URL("turn-machine.js", SRC));
const L = await import(new URL("listening-sounds.js", SRC));

// Their turn is over so long after the last word (``wait`` of the start request). Too
// soon does little harm: what they add is joined, and their first word stops her. So
// only a sentence that is plainly left open waits longer: one that ends in "uh", or in
// a word no sentence ends with, whatever the recogniser puts after it.
export const CALL_WAIT_MS = 800;
export const CALL_OPEN_MS = 1500;
export const CALL_HESITATES_MS = 2000;
const NEVER_LAST = new Set(("and but or because cause if the a an i we my your our every of from " +
  "i'm we're you're they're i'll we'll i'd gonna wanna").split(" "));
const RARELY_LAST = new Set("to with for in on at so then like when while which that is are was can could would should will just maybe also".split(" "));
export function wordEndMs(text, wait = CALL_WAIT_MS) {
  const last = text.toLowerCase().replace(/[\u2019]/g, "'").match(/([a-z0-9'-]+)[^a-z0-9]*$/)?.[1] ?? "";
  if (T.tmIsFiller(last)) return Math.max(wait, CALL_HESITATES_MS);
  const ends = /[.?!]["')\]]*$/.test(text.trim()) && !/(?:\.\.|\u2026)["')\]]*$/.test(text.trim());
  return NEVER_LAST.has(last) || (!ends && RARELY_LAST.has(last)) ? Math.max(wait, CALL_OPEN_MS) : wait;
}

// A voice gets its first word within about this long; a noise never does.
export const ONSET_MS = 1200;

// So much of a voice has gone by when it is known to be one…
const VOICE_MS = 130;
const PAUSE_MS = 160;           // …and so much silence when it is known to be over (calls/ear.py)
const VOICE_PREROLL_MS = 300;   // more would be her own words coming back

const PASS_ON = new Set(["send", "stop_tts", "duck", "unduck", "reply", "check", "cut", "go_on", "bubble"]);

// The browser's listening sounds, all of them: when, and what of them comes back as an echo. This
// is the AudioContext they play in; what they play is an effect for the session.
class Loudspeaker {
  constructor(play, stop) {
    Object.assign(this, {state: "running", currentTime: 0, outputLatency: 0, destination: null, playing: null});
    this._play = play;
    this._stop = stop;
  }
  createBufferSource() {
    const src = {connect() {}, start: () => { this.playing = {src, id: src.buffer}; this._play(src.buffer); },
                 stop: () => { if (this.playing && this.playing.src === src) this._stop(); this.playing = null; }};
    return src;
  }
  createGain() { return {connect() {}, gain: {setTargetAtTime() {}}}; }
}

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
    this.said = new Map();    // capture start → id, of the streams since the last send
    this.looks = {id: "", text: "", n: 0};   // what was heard last, and how often in a row
    this.spoke = {id: "", n: 0};             // so many looks in a row had words that stop her
    this.timers = [];
    this.seq = 0;
    this.held = 0;            // samples since the last stream ended (pre-roll)
    this.quietUntil = 0;
    this.busy = false;
    this.voiceSince = this.quietSince = null;   // they have been talking, or not, since
    this.sounds = this.speaker = null;          // listening sounds
    this.now = 0;
    this.passed = false;      // a sound over her voice that wasn't taken for his
    this.fx = [];
  }

  step(req) {
    this.fx = [];
    this.now = req.at;
    if (req.t === "draft") return {fx: [draft(req)]};
    if (!this.tm) this.tm = T.tmInit({at: req.at, words: true, windowDefaultMs: T.TM_WINDOW_CONV_MS,
                                      wordEndMs: text => wordEndMs(text, req.wait), interrupt: req.interrupt});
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
    const {st, effects} = T.tmStep(this.tm, {...ev, busy: this.busy, voice_since: this.voiceSince, quiet_since: this.quietSince});
    this.tm = st;
    for (const e of effects) {
      if (e.do === "send") {
        e.ids = (e.starts || []).map(x => this.said.get(x)).filter(Boolean);
        this.said.clear();
        e.agrees = T.tmAgrees(e.text);
      }
      if (e.do === "arm") this.timers.push(e.at);
      else if (e.do === "finalize") this._close(e.capture_start, "stream_final");
      else if (e.do === "cancel_stream") this._close(e.capture_start, "stream_cancel");
      else if (e.do === "send" && this.tm.gone) this.fx.push({...e, open: wordEndMs(e.text, 0) > 0});
      else if (PASS_ON.has(e.do)) this.fx.push(e);
    }
  }

  _close(start, how) {
    const s = this.stream;
    if (!s || s.start !== start) return;
    this.stream = null;
    this.held = Infinity;     // the next stream may reach back into this one
    this.vad = {...this.vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0};
    if (how === "stream_final") {
      this.finals.set(s.id, s.start);
      this.said.set(s.start, s.id);
    }
    this.fx.push({do: how, id: s.id});
  }

  _start({sounds}) {
    if (!sounds) return;
    this.lengths = new Map(sounds.sounds.map(s => [s.id, s.ms]));
    this.speaker = new Loudspeaker(id => { this.speakerEnds = this.now + this.lengths.get(id); this.fx.push({do: "sound", id}); },
                                   () => this.fx.push({do: "sound_stop"}));
    this.sounds = new L.ListeningSounds({people: sounds.people, sounds: sounds.sounds.map(s => ({...s, url: s.id}))},
                                        () => this.speaker, {now: () => this.now, load: async (id) => id});
  }

  _who({speaker}) { if (this.sounds) this.sounds.who(T.tmSpeakerOf({speaker})); }

  _listening(x, ms, playing) {
    const p = this.speaker.playing;
    if (p && this.now >= this.speakerEnds) { this.speaker.playing = null; p.src.onended(); }
    this.sounds.frame(this.tm, this.vad, x, ms, {talking: playing || this.busy, noisy: T.tmNoisy(this.tm)});
  }

  _pcm({at, rate, b64, playing, busy, voice, talking, unsure}) {
    this.busy = !!busy;
    if (talking) this.quietSince = null;
    else if (this.voiceSince != null) this.quietSince = at - PAUSE_MS;
    this.voiceSince = talking ? this.voiceSince ?? at : null;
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
      this._dispatch({type: "vad_start", at: start, voice, unsure: !!unsure});
    } else if (event === "end") {
      this._dispatch({type: "vad_end", at: at - st.silenceMs});
    }
    this.held += x.length;
    if (this.sounds) this._listening(x, ms, !!playing);
  }

  _partial({at, id, msg}) {
    if (!this.stream || this.stream.id !== id) return;
    if (this.sounds) msg = this.sounds.words(msg, this.stream);
    const text = String(msg.text || ""), again = this.looks.id === id && this.looks.text === text;
    this.looks = {id, text, n: again ? this.looks.n + 1 : 1};
    this._speech(id, T.tmStops(text) ? 1 : 0, text);
    const {start} = this.stream;
    this._dispatch({...T.tmPartialEvent(msg, this.stream), at});
    if (msg.settled) this._ahead(start, text);
  }

  // ``looks``: so many more that say so; 0: this one doesn't.
  _speech(id, looks, text) {
    const had = this.spoke.id === id ? this.spoke.n : 0;
    if (had >= T.TM_LOOKS) return;
    this.spoke = {id, n: looks && had + looks};
    if (this.spoke.n >= T.TM_LOOKS) {
      this.fx.push({do: "speech", id, stop: text.toLowerCase().split(/[^a-z]+/).some(w => T.TM_STOP_WORDS.has(w))});
    }
  }

  _heard({id, text}) { if (this.stream && this.stream.id === id) this._ahead(this.stream.start, text); }

  _ahead(start, text) {
    const st = this.tm, u = st.utt;
    if (!u || u.status !== "open" || st.tentative || !u.clips.some(c => c.start === start)) return;
    const all = T.tmUttLiveText({clips: u.clips.map(c => c.start === start ? {...c, partial: text} : c)});
    const owes = this.busy || st.over || Object.values(st.turns).some(t => t.status === "inflight");
    if (all && !T.tmChecksLine(all) && !(owes && T.tmAgrees(all))) this.fx.push({do: "ahead", text: all});
  }

  _final({at, id, res}) {
    const start = this.finals.get(id);
    if (start == null) return;
    this.finals.delete(id);
    let text = String((res && res.text) || "");
    if (this.sounds) text = this.sounds.final(text, id);
    // A short "Wait!" that stopped her is sometimes lost in the final pass. There was a
    // voice, and look after look had the word: then that is what he said.
    if (res && !res.noise && T.tmAgrees(text) && this.tm.over && this.looks.id === id && this.looks.n > 1
        && T.tmCutsIn(this.looks.text)) text = this.looks.text;
    const speechMs = res && res.speech_s != null ? res.speech_s * 1000 : null;
    const noise = !res || !!res.noise || !text || H.transcriptVerdict(text, {speechMs}).action === "drop"
      || (this.tm.gone && !this._wasSaid(id, start, text, speechMs));
    if (!noise && T.tmStops(text)) this._speech(id, T.TM_LOOKS, text);
    this._dispatch({type: "clip_transcribed", at, capture_start: start, text: noise ? "" : text, noise,
                    speaker: "", confidence: "none", token: (res && res.voice_token) || null});
  }

  // They hung up: a click, a breath or half a syllable is easily taken for a word then, and
  // nobody can ask. A word or two count only if they were heard while the call was still on.
  _wasSaid(id, start, text, speechMs) {
    const clip = this.tm.utt?.clips.find(c => c.start === start);
    if (clip?.lastWord != null) return true;
    if (T.tmAgrees(text)) return false;
    return H.transcriptVerdict(text, {speechMs}).action === "send" || (this.looks.id === id && T.tmCutsIn(this.looks.text));
  }

  _hang_up({at, now}) { this._dispatch({type: "hang_up", at, now: !!now}); }

  _sent({at, turn}) { this._dispatch({type: "turn_ingested", at, turn}); }

  _reply({at, key, kind, turn}) {
    this._dispatch({type: "reply_arrived", at, key, kind, ...(turn ? {turn} : {})});
    this.tm.queued = false;   // the session keeps its own queue; much of it has been said
  }

  _forget() {
    if (this.stream) this._close(this.stream.start, "stream_cancel");
    this.tm = {...this.tm, utt: null, turns: {}, alice: {state: "idle", turn: 0}};
    this.held = 0;            // the next stream doesn't hear it again
  }

  _unsaid({turn}) {
    const {[turn]: _gone, ...turns} = this.tm.turns;
    this.tm = {...this.tm, turns, alice: {state: "idle", turn: 0}};
    this.looks = {id: "", text: "", n: 0};
    if (this.sounds) this.sounds._heard = null;
  }

  _tts_started({at}) { if (this.sounds) this.sounds.answer(); this._dispatch({type: "tts_started", at}); }
  _tts_ended({at, more}) { this._dispatch({type: "tts_ended", at, more: !!more}); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const turns = new CallTurns();
  for await (const line of createInterface({input: process.stdin})) {
    if (line.trim()) process.stdout.write(JSON.stringify(turns.step(JSON.parse(line))) + "\n");
  }
}
