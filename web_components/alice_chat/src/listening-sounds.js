// listening-sounds.js — the small sounds of somebody listening, in conversation mode and on
// calls: once in a while, when he tells something long, a "mm-hm" or "mm" where he pauses on an "and".
// An experiment, off unless the console says for whom (backend/listening.py); this file is only
// loaded then.
//
// Two parts. ``lsDecide`` is pure: given what is known right now it says whether to make one, or
// why not. ``ListeningSounds`` watches the conversation for it, plays what it chose, and keeps the
// sound out of his words. <alice-chat> calls it at a few places and gets nothing back but the
// transcript.
//
// What must hold, and how:
//  - They never touch a turn. Nothing here sends an event to turn-machine.js, and no sound is
//    ever waited for. His turn ends when it would have ended anyway.
//  - In doubt, silence. A pause gets one only if it is still, and his words so far plainly go
//    on (lsGoesOn).
//  - No echo becomes his words. What the microphone hears is passed on untouched (a gate on it
//    was tried, and cost him words of his own). Instead a word the recogniser writes down while
//    a hum of hers sounds isn't his if it is a hum, or if nothing in it was nearly as loud as
//    his voice. If that happens twice there are no more sounds in this conversation. (Once may
//    have been his own "mm-hm", which means nothing to the turn machine either.)
//  - They aren't replies: no row, no text, no metric.
//  - "Mm-hm" can be heard as a yes, so only plain telling gets one. A question, a request, a
//    judgement, anything with a risk just before the pause: nothing. Something sad: nothing for SAD_MS.
//  - It has to make sense where it comes: he has joined on the next thing ("…, and") and pauses.
//    In the middle of a phrase ("having all the") it would be odd.
//  - Rare: more of them, however good, distracted the person they are for.
//  - Never before her answer. A sound of its own in front of a sentence of hers is heard as glued
//    on. So there is no "hm", "oh" or breath while she thinks, and no "mm" after a sentence that
//    may have been all. An "oh" belongs into her sentence, said by the voice itself.
//  - One known person: silent until voice ID names somebody they are for ("probably" is enough
//    to begin), and for good once it hears anybody else.

// People hum far more often: one listener every 14 s, in a pause of 400 ms after 1 s of speech
// (Truong, Poppe & Heylen 2010). From her it was too much at a quarter of that.
export const LS_PAUSE_MS = [700, 1100];   // the pause so far, when the sound reaches him
export const LS_WORDS = 30;               // he has said so many words since his turn, or her last sound, began
export const LS_SPEECH_MS = 5000;         // …and was loud for so long: about a third of the time those words take
export const LS_JUST_WORDS = 15;          // what he has just said: these must be plain telling
export const LS_GAP_MS = 60000;           // between any two sounds
export const LS_WARM_MS = 2000;           // the echo canceller needs to have heard her this long
export const LS_TAIL_MS = 350;            // the room, after a sound
export const LS_SAD_MS = 10 * 60000;
export const LS_BELOW_DB = 18;            // a word that stays so far below his voice isn't his, while a sound plays
export const LS_STILL_DB = 10;            // a pause is one while nothing is so far above the quiet of the room

const JOINS = new Set("and but because cause which plus while although".split(" "));
// Has he joined on the next thing, and not said it yet? Hardly any sentence ends on such a word.
// "So…", "or…" and a comma of the recogniser's were the end too often.
export function lsGoesOn(text) {
  const last = (/([a-z']+)[,"')]*$/i.exec(String(text || "").trim()) || [])[1];
  return !!last && JOINS.has(last.toLowerCase());
}

const re = (words) => new RegExp(`\\b(?:${words.trim().split(/\s*\n\s*|\s*\|\s*/).join("|")})\\b`, "i");
const SAD = re(`die[ds]? | buried | burial | dying | dead | death | funeral | passed away | cancer | tumou?r | stroke | hospital | surgery
  emergency | accident | miscarr\\w* | suicid\\w* | kill(?:ed|ing)? | depress\\w* | cry(?:ing)? | cried | grie[fv]\\w*
  miss (?:him|her|them|you) | scared | afraid | terrif\\w* | anxi\\w* | panic\\w* | lonely | hopeless | worthless
  hurt(?:s|ing)? | heartbroken | divorc\\w* | broke up | laid off | got fired | lost (?:my|our|his|her|the) | ashamed
  sad | upset | awful | terrible | horrible | devastat\\w* | diagnos\\w* | abus\\w* | can't (?:do|take) this`);
// Requests, questions, and what a hum shouldn't seem to allow or agree with.
const CAREFUL = re(`can (?:you|i|we) | could (?:you|i|we) | would you | will you | please | should(?:n't)? | shall | let's
  go ahead | (?:want|need|like) you to | want to | going to | gonna | do you | are you | don't you | isn't it | right | okay
  delete | remove | erase | wipe | buy | order | pay | send | transfer | sell | cancel | unlock | open the | turn (?:on|off)
  disable | shut | restart | reboot | deploy | merge | push | install | password | money | dollars | bank | invest | sign
  quit | drink\\w* | drunk | drive | gun | pills? | dose | medic\\w* | think | believe | opinion | wrong | fault | blame
  never | always | hate | stupid | idiot | lazy | crazy | unfair | agree | promise\\w* | allow\\w* | permission | secret`);
// Only plain gets a sound.
export function lsTone(text) {
  const t = String(text || "").replace(/’/g, "'");
  return SAD.test(t) ? "sad" : /\?/.test(t) || CAREFUL.test(t) ? "careful" : "plain";
}

// What to do now. ``v``:
//   now, off (why there are none at all, or ""), warmSince (when he first heard her),
//   played [{at, kind, id}], sadAt
//   talking (she is), noisy, muted
//   open (it is his turn, and he has said something)
//   text (his words so far), complete (they reach up to the pause), pauseMs, speechMs, words
// → {make: true} or {why}
export function lsDecide(v) {
  const no = (why) => ({why});
  if (v.off) return no(v.off);
  if (v.talking || v.muted || v.noisy) return no("not now");
  if (v.warmSince == null || v.now - v.warmSince < LS_WARM_MS) return no("echo canceller not ready");
  if (!v.open) return no("not his turn");
  if (v.pauseMs < LS_PAUSE_MS[0] || v.pauseMs > LS_PAUSE_MS[1]) return no("no short pause");
  if (v.speechMs < LS_SPEECH_MS || v.words < LS_WORDS) return no("he has only begun");
  if (v.played.some(p => v.now - p.at < LS_GAP_MS)) return no("too soon");
  if (!v.complete) return no("last words not known yet");
  if (v.sadAt != null && v.now - v.sadAt < LS_SAD_MS || lsTone(v.text) === "sad") return no("sad");
  if (!lsGoesOn(v.text)) return no("may be finished");
  if (lsTone(v.text.trim().split(/\s+/).slice(-LS_JUST_WORDS).join(" ")) !== "plain") return no("could mean yes");
  return {make: true};
}

const HUM = /^(?:m+|h+m+|m+h+m+|u+h+u+h|a+h+a+)$/;
const isHum = (w) => HUM.test(String(w).toLowerCase().replace(/[^a-z]/g, ""));
const dbOf = (x) => {
  let s = 0;
  for (let i = 0; i < x.length; i++) s += x[i] * x[i];
  return 10 * Math.log10(s / (x.length || 1) + 1e-12);
};

export class ListeningSounds {
  // ``set``: what GET /api/voice/listening says: people, sounds [{id, kind, ms, url}].
  // ``context`` → the open AudioContext. The microphone's: it may play without another tap
  // on an iPhone, and the browser's echo canceller hears it.
  constructor(set, context, {now = () => performance.now(), random = Math.random, load = null, decide = lsDecide} = {}) {
    this._people = new Set(set.people || []);
    this._sounds = set.sounds || [];
    this._context = context;
    this._now = now;
    this._random = random;
    this._decide = decide;
    this._load = load || (async (url) => context().decodeAudioData(
      await (await fetch(url, {credentials: "same-origin"})).arrayBuffer()));
    this._buffers = new Map();
    this._node = null;                 // what is sounding: {src, gain}
    this._window = null;               // {from, end, to}: a hum of hers, and until the room is quiet again
    this._levels = [];                 // [when, dB] of the frames in it
    this._ref = null;                  // how loud he is
    this._echoes = 0;                  // hums of hers that came back as words
    this._in = new Set();              // streams a hum fell into
    this.off = "nobody recognised yet";
    this.played = [];                  // {at, kind, id}
    this.why = "";                     // for a look from outside (debugging, tests)
    this._warmSince = null;
    this._voiceAt = null;              // his voice, last
    this._speechMs = 0;                // …and how much of it since the turn / her last sound
    this._words0 = 0;
    this._heard = null;                // {text, n, to}: words so far, and up to when
    this._utt = "";
    this._sadAt = null;
    this._loading = false;
    this._loadAll();
  }

  // Decoding needs the AudioContext, and that isn't there before the microphone is allowed:
  // then the first frame does it.
  _loadAll() {
    if (this._loading || !this._context()) return;
    this._loading = true;
    for (const s of this._sounds) this._load(s.url).then(b => this._buffers.set(s.id, b), () => {});
  }

  // ── what it is told ──

  // Whose voice was that? (tmSpeakerOf)
  who({speaker, confidence}) {
    if (this.off === "another voice" || this.off === "echo") return;
    // It is his own console, so "probably him" will do at the start. After a voice nobody knows it won't.
    if (this._people.has(speaker)) { if (confidence === "high" || this.off === "nobody recognised yet") this.off = ""; return; }
    if (!speaker || speaker === "short") return;             // too little to tell
    this.off = speaker === "unknown" ? "nobody recognised" : "another voice";
  }

  // He hears an answer of hers now.
  answer() {
    if (this._warmSince == null) this._warmSince = this._now();
    this._quiet();
  }

  // The words so far in a stream (``s``: {id, t0}). Returns them without her hums.
  words(m, s) {
    const all = Array.isArray(m.words) ? m.words : [];
    const w = this._window;
    if (w && s.t0 < w.to && s.t0 + (m.audio_ms || 0) > w.from) this._in.add(s.id);
    const hers = all.map(w => this._isHers(w[0], s.t0 + w[1] * 1000, s.t0 + w[2] * 1000));
    if (hers.includes(true)) {
      if (!w.echo) { w.echo = true; if (++this._echoes > 1) this.off = "echo"; }
      const mine = (_, i) => !hers[i], words = all.filter(mine);
      m = {...m, words, text: words.map(w => w[0]).join(" "),
        ...(m.stable == null ? {} : {stable: all.slice(0, m.stable).filter(mine).length})};
    }
    this._heard = {text: m.text || "", n: (m.words || []).length, to: s.t0 + (m.audio_ms || 0)};
    if (lsTone(this._heard.text) === "sad") this._sadAt = this._now();
    return m;
  }

  _isHers(word, from, to) {
    const w = this._window;
    if (!w || from < w.from - 100 || from > w.end) return false;
    if (isHum(word)) return true;
    // Begun before it or well after its beginning, or going on when it is over: his.
    if (from < w.from || from > (w.from + w.end) / 2 || to > w.to) return false;
    const during = this._levels.filter(([at]) => at > from - 50 && at < to + 50);
    return this._ref != null && during.length > 0 && during.every(([, db]) => db < this._ref - LS_BELOW_DB);
  }

  // The final transcript of a stream: made anew from the sound, so it is looked at again.
  final(text, id) {
    if (!this._in.delete(id)) return text;
    const ws = String(text || "").split(/\s+/);
    return ws.every(isHum) ? text : ws.filter(w => !isHum(w)).join(" ");
  }

  // Every frame, after the voice detection. ``tm``, ``vad``: the states of turn-machine.js and
  // chat-helpers.js, only read, like the ``chunk``.
  frame(tm, vad, chunk, frameMs, {talking = false, noisy = false, muted = false} = {}) {
    this._loadAll();
    const now = this._now(), u = tm.utt, db = dbOf(chunk), sounding = !!this._window && now < this._window.to;
    if (sounding) this._levels.push([now, db]);
    else this._ref = vad.ref;
    // His voice, or anything else that isn't the quiet of the room: no pause.
    const voice = vad.inSpeech && !vad.silenceMs, still = db < Math.max(vad.floor ?? -60, -70) + LS_STILL_DB;   // (noise removal can leave nothing at all)
    if (voice && !sounding) this._speechMs += frameMs;
    if ((voice || !still) && !sounding) this._voiceAt = now;
    const open = !!tm.words && !!u && u.status === "open" && u.clips.some(c => c.lastWord != null)
      && !tm.tentative && !tm.over && tm.alice.state === "idle";
    // (Without the word stream, when its socket died, nothing would keep an echo out of his words: silence.)
    if (open && u.id !== this._utt) {
      this._utt = u.id;
      this._speechMs = Math.min(this._speechMs, 1000);
      this._words0 = 0;
    }
    const h = this._heard, late = this._late();
    const d = this._decide({now, off: this.off, warmSince: this._warmSince, played: this.played, sadAt: this._sadAt,
      talking: talking || !!this._node, noisy, muted, open,
      text: h ? h.text : "", complete: !!h && this._voiceAt != null && h.to >= this._voiceAt + 60,
      pauseMs: this._voiceAt == null ? 0 : now - this._voiceAt + late, speechMs: this._speechMs,
      words: h ? h.n - this._words0 : 0});
    this.why = d.why || "";
    if (d.make && this._play()) {
      this._speechMs = 0;
      this._words0 = h ? h.n : 0;
    }
  }

  close() {
    this.off = "over";
    this._quiet();
  }

  // ── sound ──

  // From here to his ear (earbuds: up to a third of a second).
  _late() {
    const c = this._context();
    return Math.min(500, 1000 * ((c && c.outputLatency) || 0));
  }

  _play() {
    const c = this._context();
    // Not one of the last few: half of the files rest, so that none is back soon.
    const all = this._sounds.filter(s => this._buffers.has(s.id));
    const lately = this.played.slice(-Math.max(1, all.length >> 1)).map(p => p.id);
    const pick = all.filter(s => !lately.includes(s.id));
    if (!c || c.state !== "running" || !pick.length) return false;
    const s = pick[Math.floor(this._random() * pick.length) % pick.length];
    const src = c.createBufferSource(), gain = c.createGain(), now = this._now();
    src.buffer = this._buffers.get(s.id);
    src.connect(gain);
    gain.connect(c.destination);
    const node = this._node = {src, gain};
    src.onended = () => { if (this._node === node) this._node = null; };
    src.start();
    const end = now + s.ms + this._late();
    this._window = {from: now, end, to: end + LS_TAIL_MS};
    this._levels = [];
    this.played.push({at: now, kind: s.kind, id: s.id});
    return true;
  }

  // Not a moment longer: her answer is there.
  _quiet() {
    const n = this._node, c = this._context();
    this._node = null;
    if (!n || !c) return;
    try {
      n.gain.gain.setTargetAtTime(0, c.currentTime, 0.02);
      n.src.stop(c.currentTime + 0.1);
    } catch {}
  }
}
