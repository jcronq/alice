// turn-machine.js — real-time turn-taking for the open-mic voice modes
// (conversation, table, counselor). Pure: no DOM, no timers, no audio.
// Time is injected (every event carries ``at``, ms on one monotonic clock).
//
//   const r = tmStep(st, {type: "vad_start", at: 1234}); st = r.st; run(r.effects)
//
// The UI / audio code only dispatches events and executes the effects it
// gets back; every turn-taking rule lives here.
//
// States
//   human speaker:  silent → speaking → pausing (inside their adaptive
//                   window) → done          (vad_start from pausing/done → speaking)
//   Alice:          idle → thinking (a turn in flight) → reply_queued (reply
//                   arrived, waiting for the floor) → speaking → idle
//   floor:          "" (free) | <speaker id> | "alice"
//
// Events  ({type, at, ...})
//   vad_start   {speaker?}                  speech onset (barge-in when Alice talks)
//   vad_end     {speaker?, speech_ms?}      end of a voiced run (last voiced frame = at)
//   window_elapsed                          a timer the machine asked for fired
//   unfinished_hint {unfinished}            the text so far trails off ("…kind of")
//   clip_transcribed {capture_start, speaker, confidence: high|low|none,
//                     text, token?, unfinished?, noise?, clip?}
//   reply_arrived {kind: reply|status, turn?, key?}
//   tts_started / tts_ended {more?}         playback of a chunk began / the queue drained
//   user_stop_tap / end_tap / undo
//
// Effects  ({do, ...})
//   arm {at}                      call back with window_elapsed at ``at``
//   bubble {utt, text, status}    paint his live bubble: hearing|listening|soft|committed|dropped
//   send {turn, utt, text, label, speaker, tokens, continues}
//   supersede {turn, utt}         abandon an in-flight turn (interrupt it if the backend can)
//   unsupersede {turn, utt, drop?} the superseded turn stands again: her answer
//                                 to it landed before the continuation went out
//                                 (bubble back, reply speaks), or (drop: true)
//                                 the resumed speech added no words, so the
//                                 continuation's live bubble goes and the turn
//                                 is soft-sent again
//   commit {utt, turn}            the reply started arriving: his bubble is a normal message now
//   play                          the floor is free and a reply is queued: start read-aloud
//   stop_tts {why}                stop playback now (barge-in / stop tap)
//   duck / unduck                 lower read-aloud volume while a barge-in is
//                                 tentative / restore it (the sound was noise)
//   end / resume                  mode ended (Undo window open) / Undo
//   reply {key, verdict}          what to do with an arriving Alice message:
//                                 speak | show (text only) | superseded (collapse, never speak)
//
// Tentative interruptions. A VAD onset is only loudness (+ shape): kids, the
// TV, a dropped pan all pass it. So an onset never interrupts Alice by
// itself; it opens ``st.tentative`` and the clip's transcript decides:
//   barge     (Alice talking)   → duck; words confirm → stop_tts; noise → unduck
//   supersede (Alice thinking)  → his turn stays sent; words confirm → supersede;
//                                 noise → the probe clips vanish, the reply speaks
// Confirmed = ≥ TM_CONFIRM_WORDS real words, or one stop-ish word ("stop",
// "wait", "Alice"). A stop tap / the bar still stops her at once.
//
// Word mode (``tmInit({words: true})``, conversation mode with streaming STT,
// 2026-12-20: "if no new words are being transcribed, then you're done").
// A VAD onset only opens a *stream clip*; the audio is transcribed while he
// talks and ``partial`` events carry the words so far with their times. The
// end-of-turn window is TM_WORD_END_MS after the end of the last new
// committed non-filler word (one constant: no adaptive pauses, no "trails
// off" stretch; the server commits a word once two passes agree), never
// from loudness, so breathing / a scream / room tone (no words) can't
// open, hold or reopen a turn:
//   vad_start {at}                          a stream clip opens at ``at`` (no
//                                           new clip while one is streaming)
//   partial {capture_start, text, spans: [[start, end]] (non-filler words,
//            same clock; committed words only), covered_at}
//   clip_transcribed                        the final pass on the whole clip
//   stream_lost {}                          the socket died: back to VAD clips
// Effects: finalize {capture_start}         end of turn: re-transcribe the clip
// The floor is his only once a word has been heard; VAD loudness never makes
// him "speaking". A turn is capped at TM_STREAM_MAX_MS of stream.
//
// Phone calls (``tmInit({phone: true})``, with word mode). She answers what he is
// saying, not what he said: if he speaks again while an answer is thought up or
// spoken, there is one answer, to all of it (2026-12-28).
//   * As soon as his words say so (tmCutsIn), {do: "cut"}: she is quiet and stops
//     thinking about what came before. When he is done his words go out ("send")
//     and take the place of every turn before them; the caller of this machine
//     knows what of that is unanswered and puts it in front.
//   * If nothing comes of it after all, {do: "go_on"}: she carries on.
//   * Short agreement ("mhm, okay") cuts nothing off and is no message then.
//   * "Hello? Can you hear me?" (tmChecksLine) is never a message: {do: "check"}.
// ``st.busy`` is set from outside: she still has something of an answer to say.

export const TM_WINDOW_DEFAULT_MS = 1500;   // = the old CONV_MERGE_SILENCE_MS
// Conversation mode's window before his own pauses are known: 1.5 s soft-sent
// him mid-thought live (2026-12-20). Adapts from there (TM_PAUSE_PCTL).
export const TM_WINDOW_CONV_MS = 2000;
export const TM_WINDOW_MIN_MS = 1200;
export const TM_WINDOW_MAX_MS = 3500;
export const TM_UNFINISHED_MS = 3000;       // "…my wife is kind of" waits this long
export const TM_PAUSE_PCTL = 0.9;           // his window ≈ p90 of his own pauses
export const TM_PAUSE_SAMPLES = 40;         // pauses remembered per speaker
export const TM_PAUSE_MIN_SAMPLES = 4;      // fewer than this → the default window
export const TM_PAUSE_MAX_MS = 8000;        // a longer gap isn't an intra-utterance pause
export const TM_INHERIT_MS = 5000;          // short clip after a confident one inherits it
export const TM_UNDO_MS = 4000;             // "Conversation ended · Undo"
export const TM_DEFAULT_SPEAKER = "you";    // the mic, before a clip names anyone
export const TM_CONFIRM_WORDS = 2;          // words that confirm an interruption
// A clip that came back with no words (a baby crying, a squeal, music) makes
// the room "noisy" for this long: sound on the mic then neither holds the
// floor, nor ducks Alice, nor keeps an interruption undecided. The next clip
// with real words ends it at once. (Live 2026-12-20: a crying baby held every
// barge-in undecided — on iOS ducking pauses her — for as long as it cried.)
export const TM_NOISE_HOLD_MS = 4000;
export const TM_STREAM_MAX_MS = 60000;      // word mode: a turn ends this long after its stream opened
// Word mode: end of turn waits for a partial covering audio up to this close
// to the deadline (a word starting later still reaches the final pass).
export const TM_COVER_SLACK_MS = 600;
// Word mode: his turn ends this long after the last new word (Jason,
// 2026-12-20: "no new words for ~2.5 s → done"). Deliberately not a knob.
export const TM_WORD_END_MS = 2500;
// …but a real word the server has heard and not yet committed (one more pass
// decides it) holds the end this much longer at most: a word after a 2.3 s
// pause mustn't lose to the commit lag, and flickering noise can't hold it.
export const TM_TAIL_GRACE_MS = 1000;
export const TM_WORDLESS_MAX_MS = 6000;     // a stream with no word in it this long is dropped
export const TM_WORDLESS_QUIET_MS = 300;    // …or once the transcript is this far past the VAD's end
// One of these on its own confirms too ("Stop." / "Wait!" / "Alice?").
export const TM_STOP_WORDS = new Set(["stop", "wait", "alice", "hold", "pause", "quiet", "enough",
  "hush", "shush", "shh", "hey"]);
// Fillers, plus what STT makes of a crying baby / a squeal ("Uh uh", "Wah!").
const TM_FILLERS = new Set(["uh", "um", "umm", "uhm", "hm", "hmm", "mm", "mhm", "mmm", "ah", "eh", "er",
  "erm", "oh", "huh", "wah", "waah", "wa", "aah", "ahh", "ow", "ooh", "oo", "aw", "eee"]);

// ``wordEndMs`` (word mode): how long to wait after the last new word, given
// the words so far. Left out, as in the console: always TM_WORD_END_MS.
export function tmInit({at = 0, windowDefaultMs = TM_WINDOW_DEFAULT_MS, pauses = null, words = false,
                        wordEndMs = null, phone = false} = {}) {
  return {
    at, seq: 0, turnSeq: 0, ended: null,
    words: !!words,        // word mode: streamed partials decide the end of turn
    wordEndMs,
    phone: !!phone,        // a call: see "Phone calls" above
    busy: false,           // phone: part of an answer is still to be said
    over: false,           // phone: he is speaking over an answer, and it was cut
    windowDefaultMs,
    speakers: {},          // id → {state, pauses: [ms]}
    utt: null,             // the utterance being heard / soft-sent
    alice: {state: "idle", turn: 0},
    turns: {},             // turn id → {status: inflight|answered|superseded, utt}
    lastConfident: null,   // {speaker, end, start}
    queued: false,         // a reply is waiting for the floor
    tentative: null,       // {kind: barge|supersede, start, turn?, pause?} — an unconfirmed interruption
    replyTurn: 0,          // the turn whose reply is queued / playing
    seedPauses: pauses,    // {speaker: [ms]} from a previous session (optional)
    noiseAt: null,         // last clip that came back as noise (see TM_NOISE_HOLD_MS)
  };
}

// ── helpers (exported for tests) ──

export function percentile(xs, p) {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const i = Math.min(s.length - 1, Math.max(0, Math.ceil(p * s.length) - 1));
  return s[i];
}

// The adaptive end-of-turn window for one speaker.
export function tmWindowMs(st, speaker, {unfinished = false} = {}) {
  const sp = st.speakers[speaker];
  const pauses = (sp && sp.pauses) || [];
  let w = st.windowDefaultMs;
  if (pauses.length >= TM_PAUSE_MIN_SAMPLES) {
    w = Math.round(percentile(pauses, TM_PAUSE_PCTL) + 150);   // just past his p90 pause
  }
  w = Math.min(TM_WINDOW_MAX_MS, Math.max(TM_WINDOW_MIN_MS, w));
  if (unfinished) w = Math.max(w, TM_UNFINISHED_MS);
  return w;
}

// /transcribe's speaker verdict → {speaker, confidence} for clip_transcribed.
export function tmSpeakerOf(sp) {
  const s = String((sp && sp.speaker) || "");
  if (!s) return {speaker: "", confidence: "none"};
  if (s === "short" || s === "unknown") return {speaker: s, confidence: "none"};
  if (s.startsWith("probably:")) return {speaker: s.slice(9), confidence: "low"};
  if (s.startsWith("unconfirmed:")) return {speaker: s, confidence: "low"};
  if (s === "multiple") return {speaker: s, confidence: sp.all_known ? "high" : "low"};
  return {speaker: s, confidence: "high"};
}

// A plain enrolled name (inheritance only ever passes one of these on).
function isName(s) {
  return !!s && s !== TM_DEFAULT_SPEAKER && !["unknown", "short", "multiple"].includes(s) && !s.includes(":");
}

// "Jason" / "low confidence: Jason" / "unrecognized" for one utterance.
export function tmLabel(speaker, confidence) {
  if (!speaker || speaker === TM_DEFAULT_SPEAKER || speaker === "unknown" || speaker === "short") return "unrecognized";
  if (speaker === "multiple") return "several voices";
  if (speaker.startsWith("unconfirmed:")) {
    const n = speaker.slice(12);
    return `${n.charAt(0).toUpperCase() + n.slice(1)} (unconfirmed)`;
  }
  const name = speaker.charAt(0).toUpperCase() + speaker.slice(1);
  return confidence === "high" ? name : `low confidence: ${name}`;
}

// The speaker + confidence of an utterance from its clips: the confident
// name when the clips agree, else the best guess at low confidence.
export function tmUttSpeaker(clips) {
  const high = new Set(), low = new Set();
  let other = false;
  for (const c of clips) {
    if (c.pending || !c.text) continue;
    if (c.confidence === "high" && c.speaker) high.add(c.speaker);
    else if (c.confidence === "low" && c.speaker) low.add(c.speaker);
    else other = true;
  }
  if (high.size > 1) return {speaker: "multiple", confidence: "low"};
  if (high.size === 1) {
    const [s] = high;
    const clash = [...low].some(x => x !== s);
    return {speaker: s, confidence: clash ? "low" : "high"};
  }
  if (low.size === 1) return {speaker: [...low][0], confidence: "low"};
  if (low.size > 1) return {speaker: "multiple", confidence: "low"};
  return {speaker: other ? "unknown" : TM_DEFAULT_SPEAKER, confidence: "none"};
}

// A filler ("uh", "hmm") — never a new word for endpointing.
export function tmIsFiller(word) {
  const w = String(word || "").toLowerCase().replace(/[^a-z']+/g, "").replace(/'/g, "");
  return !w || TM_FILLERS.has(w);
}

// Does a transcript confirm an interruption? Fillers don't count.
export function tmConfirms(text) {
  const words = String(text || "").toLowerCase().replace(/[^a-z' ]+/g, " ").split(/\s+/)
    .map(w => w.replace(/'/g, "")).filter(w => w && !TM_FILLERS.has(w));
  if (words.length >= TM_CONFIRM_WORDS) return true;
  return words.length === 1 && TM_STOP_WORDS.has(words[0]);
}

export function tmUttText(utt) {
  return utt.clips.filter(c => !c.pending && c.text)
    .sort((a, b) => a.start - b.start)
    .map(c => c.text.trim()).filter(Boolean).join(" ");
}

// Non-filler words of ``text`` that ``prev`` doesn't contain: what a
// continuation actually adds (a re-hearing of what was sent adds nothing).
export function tmNewWords(prev, text) {
  const words = (t) => String(t || "").toLowerCase().replace(/[^a-z0-9' ]+/g, " ").split(/\s+/)
    .map(w => w.replace(/'/g, "")).filter(w => w && !TM_FILLERS.has(w));
  const have = new Set(words(prev));
  return words(text).filter(w => !have.has(w));
}

const plainWords = (t) => String(t || "").toLowerCase().replace(/[\u2019']/g, "").replace(/[^a-z0-9]+/g, " ").trim();

// Phone: are all the words phrases from this list, one after the other? With
// ``begun`` the last phrase may be unfinished ("can you hear").
function allFrom(words, phrases, begun = false) {
  if (!words.length) return true;
  return phrases.some(p => {
    const n = Math.min(p.length, words.length);
    if (n < p.length && !begun) return false;
    return p.slice(0, n).every((w, i) => w === words[i]) && allFrom(words.slice(n), phrases, begun);
  });
}
const phrases = (...xs) => xs.map(x => x.split(" "));
const wordsOf = (text) => plainWords(text).split(" ").filter(Boolean);

// Only a check that she is still there ("Hello? Can you hear me?").
const TM_CHECK_FILL = ["um", "uh", "oh", "so", "okay", "ok", "well", "wait"];
const TM_CHECKS = phrases(...TM_CHECK_FILL, "hello", "hey", "hi", "alice",
  "can you hear me", "can you still hear me", "can you hear me now", "can you hear me okay", "can you hear me at all",
  "could you hear me", "do you hear me", "do you still hear me",
  "are you there", "are you still there", "are you here", "are you still here", "are you with me", "are you still with me",
  "are you listening", "you there", "you still there", "still there", "is anybody there", "is anyone there",
  "anybody there", "anyone there", "did you hear me", "did you hear that", "did you get me", "did you get that",
  "are we connected", "are we still connected");
export function tmChecksLine(text) {
  const words = wordsOf(text);
  return words.some(w => !TM_CHECK_FILL.includes(w)) && allFrom(words, TM_CHECKS);
}

// Agreement while she talks, and what a cough is sometimes taken for.
const TM_AGREES = phrases(...TM_FILLERS, "yeah", "yes", "yep", "yup", "okay", "ok", "right", "sure", "good", "great", "nice",
  "cool", "fine", "exactly", "true", "alright", "all right", "got it", "i see", "i know", "of course", "makes sense",
  "that makes sense", "sounds good", "no problem", "very good", "thanks", "thank you",
  "the", "a", "i", "you", "and", "so", "it", "but");
export function tmAgrees(text) { return allFrom(wordsOf(text), TM_AGREES); }

// Do his words so far cut her off? "Stop", "wait", "no" do at once; otherwise two
// words that are neither agreement nor may turn out to be a check of the line.
const TM_CUTS = new Set([...TM_STOP_WORDS, "no", "nope", "dont"].filter(w => w !== "hey" && w !== "alice"));
export function tmCutsIn(text) {
  if (tmAgrees(text)) return false;
  const words = wordsOf(text).filter(w => !TM_FILLERS.has(w));
  return words.some(w => TM_CUTS.has(w)) || (words.length >= TM_CONFIRM_WORDS && !allFrom(words, TM_CHECKS, true));
}

// What the live bubble shows: final text where there is one, else the
// stream's partial so far (word mode).
export function tmUttLiveText(utt) {
  return utt.clips.map(c => ({start: c.start, t: (c.pending ? c.partial : c.text) || ""}))
    .filter(x => x.t.trim()).sort((a, b) => a.start - b.start)
    .map(x => x.t.trim()).join(" ");
}

// Word mode: a server partial ({text, words: [[w, s, e]] seconds into the
// stream, stable: how many leading words are committed, audio_ms, stable_ms})
// → the ``partial`` event, on the stream's clock: ``t0`` is when its first
// sample was captured, ``start`` the clip's capture start. Only committed
// words (two passes agreed) count as new words; the bubble shows them all.
export function tmPartialEvent(msg, {start, t0}) {
  const all = Array.isArray(msg && msg.words) ? msg.words : [];
  const words = msg && msg.stable != null ? all.slice(0, Number(msg.stable) || 0) : all;
  const real = words.filter(w => Array.isArray(w) && w.length >= 3 && !tmIsFiller(w[0]));
  const tail = msg && msg.stable != null
    ? all.slice(Number(msg.stable) || 0).filter(w => Array.isArray(w) && !tmIsFiller(w[0])).length : 0;
  const spans = real.map(w => [t0 + Number(w[1]) * 1000, t0 + Number(w[2]) * 1000]);
  const last = real.length ? String(real[real.length - 1][0]).toLowerCase().replace(/[^a-z0-9']+/g, "") : "";
  return {type: "partial", capture_start: start, text: String((msg && msg.text) || ""), spans, last, tail,
          covered_at: t0 + (Number(msg && (msg.stable_ms != null ? msg.stable_ms : msg.audio_ms)) || 0)};
}

// Is he audibly mid-utterance? Word mode: a stream with words is open.
export function tmHearing(st) {
  if (!st.words) return Object.values(st.speakers).some(s => s.state === "speaking");
  const u = st.utt;
  return !!u && u.status === "open" && u.clips.some(c => c.streaming && !c.finalizing && c.lastWord != null);
}

// Word mode: has a word been heard in this utterance (partial or final)?
function hasWords(u) {
  return !!u && u.clips.some(c => (c.text && !c.pending) || c.lastWord != null);
}

// The text Alice gets for a continuation of a superseded turn.
export const CONTINUES_RE = /^\(continues your previous message: "([\s\S]*?)"\)\n/;
export function continuationText(prev, full) {
  return `(continues your previous message: "${prev}")\n${full}`;
}
export function parseContinuation(text) {
  const m = CONTINUES_RE.exec(String(text || ""));
  return m ? {prev: m[1], text: String(text).slice(m[0].length)} : null;
}

// The mic is hearing noise, not a person: the last clip had no words and
// none with words came since.
export function tmNoisy(st) {
  return st.noiseAt != null && st.at - st.noiseAt < TM_NOISE_HOLD_MS;
}

// Someone (a person, not noise) is talking right now.
function humanSpeaking(st) {
  return !tmNoisy(st) && Object.values(st.speakers).some(s => s.state === "speaking");
}

// Who holds the floor, derived (never stored out of sync). Sound that keeps
// coming back as noise holds nothing.
export function tmFloor(st) {
  if (st.alice.state === "speaking") return "alice";
  const noisy = tmNoisy(st);
  if (!noisy) for (const [id, sp] of Object.entries(st.speakers)) if (sp.state === "speaking") return id;
  const u = st.utt;
  if (u && u.status === "open" && u.clips.length && (st.words ? hasWords(u) : (!noisy || tmUttText(u)))) {
    return u.speaker || TM_DEFAULT_SPEAKER;   // pausing: still his (word mode: once a word was heard)
  }
  return "";
}

// May read-aloud START now? Never while anyone is talking or inside the
// endpointing window (behaviour 8).
export function tmCanSpeak(st) {
  if (st.ended) return false;
  const f = tmFloor(st);
  return f === "" || f === "alice";
}

// Which of his turns an untagged Alice message answers. A continuation the
// backend hasn't taken in yet can't have been answered: until then, replies
// belong to the turn it superseded (hidden, never spoken).
export function tmReplyTurn(st) {
  const newest = Math.max(0, ...Object.keys(st.turns).map(Number));
  const t = st.turns[newest];
  if (t && t.status === "inflight" && t.continues && !t.ingested) return t.continues;
  return newest;
}

// A one-line summary for the debug strip.
export function tmDebug(st) {
  const sp = Object.entries(st.speakers).map(([id, s]) => `${id}:${s.state}`).join(" ") || "—";
  const u = st.utt ? ` utt:${st.utt.status}${st.utt.deadline ? "@" + Math.max(0, Math.round(st.utt.deadline - st.at)) : ""}` : "";
  const t = st.tentative ? ` · tentative:${st.tentative.kind}` : "";
  return `${sp} · alice:${st.alice.state}${st.alice.turn ? "#" + st.alice.turn : ""} · floor:${tmFloor(st) || "free"}${u}${t}`;
}

// ── the transition function ──

function clone(st) {
  const speakers = {};
  for (const [k, v] of Object.entries(st.speakers)) speakers[k] = {...v, pauses: [...v.pauses]};
  const turns = {};
  for (const [k, v] of Object.entries(st.turns)) turns[k] = {...v};
  return {...st, speakers, turns, alice: {...st.alice}, tentative: st.tentative ? {...st.tentative} : null,
          utt: st.utt ? {...st.utt, clips: st.utt.clips.map(c => ({...c}))} : null};
}

function speaker(st, id) {
  id = id || TM_DEFAULT_SPEAKER;
  if (!st.speakers[id]) {
    const seed = st.seedPauses && st.seedPauses[id];
    st.speakers[id] = {state: "silent", pauses: Array.isArray(seed) ? seed.slice(-TM_PAUSE_SAMPLES) : []};
  }
  return st.speakers[id];
}

function notePause(st, id, ms) {
  if (!(ms > 0) || ms > TM_PAUSE_MAX_MS) return;
  const sp = speaker(st, id);
  sp.pauses.push(Math.round(ms));
  if (sp.pauses.length > TM_PAUSE_SAMPLES) sp.pauses.shift();
}

// Pauses carry over from the mic's default id to the person a clip names.
function adopt(st, from, to) {
  if (!from || !to || from === to) return;
  const a = st.speakers[from];
  if (!a) return;
  const b = speaker(st, to);
  b.pauses = [...b.pauses, ...a.pauses].slice(-TM_PAUSE_SAMPLES);
  if (a.state !== "silent" && b.state === "silent") b.state = a.state;
  a.pauses = [];
  a.state = "silent";
}

function bubble(st, fx) {
  const u = st.utt;
  if (!u) return;
  const text = st.words ? tmUttLiveText(u) : tmUttText(u);
  const pending = u.clips.some(c => c.pending);
  const anySpeaking = st.words ? u.clips.some(c => c.streaming && !c.finalizing)
    : Object.values(st.speakers).some(s => s.state === "speaking");
  const status = u.status === "soft" ? "soft"
    : anySpeaking ? "hearing" : "listening";
  // Word mode: a stream nobody has said a word in yet has no bubble at all.
  if (st.words && u.status === "open" && !hasWords(u)) return;
  fx.push({do: "bubble", utt: u.id, text, status, pending, continues: u.continues || 0});
}

function armWindow(st, fx) {
  const u = st.utt;
  if (!u || u.status !== "open" || u.lastEnd == null) return;
  const id = u.speaker || TM_DEFAULT_SPEAKER;
  u.deadline = u.lastEnd + (st.words ? (st.wordEndMs ? st.wordEndMs(tmUttLiveText(u)) : TM_WORD_END_MS)
    : tmWindowMs(st, id, {unfinished: !!u.unfinished}));
  if (st.words && u.streamStart != null) u.deadline = Math.min(u.deadline, u.streamStart + TM_STREAM_MAX_MS);
  fx.push({do: "arm", at: u.deadline});
}

function maybePlay(st, fx) {
  if (st.queued && st.alice.state === "reply_queued" && tmCanSpeak(st)) fx.push({do: "play"});
}

function softSend(st, fx) {
  const u = st.utt;
  const text = tmUttText(u);
  if (!text) {                       // only noise: nothing to send
    cancelStreams(u, fx);
    fx.push({do: "bubble", utt: u.id, text: "", status: "dropped"});
    st.utt = null;
    for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
    maybePlay(st, fx);
    return;
  }
  const who = tmUttSpeaker(u.clips);
  u.speaker = who.speaker === TM_DEFAULT_SPEAKER ? (u.speaker || TM_DEFAULT_SPEAKER) : who.speaker;
  if (st.phone) { phoneSend(st, fx, who); return; }
  const prev = u.continues ? st.turns[u.continues] : null;
  const prevText = prev ? prev.text : "";
  // A "continuation" that adds no words (the resumed sound was noise, or a
  // re-hearing of what was already sent) must not go out again: undo the
  // supersede, the earlier turn stands (live 2026-12-20 15:53: the whole
  // stitched message was re-sent, unchanged, as "unknown voice").
  if (prev && !tmNewWords(prevText, text).length) { unsupersede(st, fx); return; }
  const turn = ++st.turnSeq;
  const tokens = u.clips.filter(c => !c.pending && c.text && c.token).sort((a, b) => a.start - b.start)
    .map(c => ({token: c.token, inherit: c.inherited ? c.inheritFrom : null}));
  u.status = "soft";
  u.turn = turn;
  u.deadline = null;
  st.turns[turn] = {status: "inflight", utt: u.id, text, continues: u.continues || 0, ingested: false};
  // A reply still waiting for the floor (it landed while he was talking)
  // stays queued: it plays now that he's done, and the new turn is
  // "thinking" again once it ends (aliceAfterSpeech). Never dropped.
  st.alice = st.queued ? {state: "reply_queued", turn: st.replyTurn} : {state: "thinking", turn};
  for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
  const probes = u.clips.filter(c => isWordlessStream(st, c));
  if (probes.length && !st.tentative) {
    st.tentative = {kind: "supersede", turn, start: Math.min(...probes.map(c => c.start)), pause: null};
  }
  fx.push({do: "send", turn, utt: u.id, text: prev ? continuationText(prevText.split("\n").pop(), text) : text,
           shown: text, label: tmLabel(who.speaker, who.confidence),
           speaker: who.speaker, confidence: who.confidence, tokens, continues: u.continues || 0,
           starts: u.clips.filter(c => !c.pending && c.text).map(c => c.start)});
  bubble(st, fx);
  maybePlay(st, fx);
}

// Phone: is she thinking about an answer, or not done saying it?
function owesAnswer(st) {
  return st.busy || st.over || Object.values(st.turns).some(t => t.status === "inflight");
}

// Phone: his words so far cut off what she is thinking or saying.
function cutOff(st, fx) {
  const u = st.utt;
  if (!st.phone || st.over || !u || u.status !== "open" || !owesAnswer(st) || !tmCutsIn(tmUttLiveText(u))) return;
  st.over = true;
  fx.push({do: "cut"});
}

// softSend on a phone call (see "Phone calls" at the top).
function phoneSend(st, fx, who) {
  const u = st.utt;
  const text = tmUttText(u);
  const owes = owesAnswer(st);
  const check = tmChecksLine(text) && (owes || !/\bdid you\b/i.test(text));
  if (check) fx.push({do: "check"});
  if (check || (owes && tmAgrees(text))) { dropUtt(st, fx); return; }
  const turn = ++st.turnSeq;
  for (const t of Object.values(st.turns)) if (t.status === "inflight") t.status = "superseded";
  st.over = false;
  Object.assign(u, {status: "soft", turn, deadline: null});
  st.turns[turn] = {status: "inflight", utt: u.id, text, continues: 0, ingested: false};
  st.alice = {state: "thinking", turn};
  fx.push({do: "send", turn, utt: u.id, text, shown: text, label: tmLabel(who.speaker, who.confidence),
           speaker: who.speaker, confidence: who.confidence, tokens: [], continues: 0,
           starts: u.clips.filter(c => !c.pending && c.text).map(c => c.start)});
  // A sound that began after his last word is the beginning of something new.
  const rest = u.clips.filter(c => isWordlessStream(st, c));
  st.utt = null;
  if (rest.length) {
    st.utt = newUtt(st, "", rest);
    st.utt.streamStart = Math.min(...rest.map(c => c.start));
  }
}

// Alice stopped talking: back to "thinking" if one of his turns is still
// in flight (a queued older reply played first), else idle.
function aliceAfterSpeech(st) {
  const newest = Math.max(0, ...Object.keys(st.turns).map(Number));
  const t = st.turns[newest];
  st.alice = t && t.status === "inflight" ? {state: "thinking", turn: newest} : {state: "idle", turn: 0};
}

function unsupersede(st, fx) {
  const u = st.utt;
  const turn = u.continues;
  const tr = st.turns[turn];
  for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
  if (!tr || tr.status !== "superseded" || tr.replied) {   // too late: its reply is already shown
    fx.push({do: "bubble", utt: u.id, text: "", status: "dropped"});
    st.utt = null;
    maybePlay(st, fx);
    return;
  }
  tr.status = "inflight";
  u.status = "soft";
  u.turn = turn;
  u.continues = tr.continues || 0;
  u.deadline = null;
  // What he said since the resume added nothing (a re-hearing of the sent
  // words): its clips get a clip-log outcome, like a rejected probe.
  const again = u.resumeAt != null ? u.clips.filter(c => c.text && c.start >= u.resumeAt).map(c => c.start) : [];
  if (again.length) fx.push({do: "clips_dropped", starts: again, why: "no-new-words"});
  u.clips = u.clips.filter(c => c.text);
  if (st.alice.state === "idle") st.alice = {state: "thinking", turn};
  fx.push({do: "unsupersede", turn, utt: u.id, drop: true});
  bubble(st, fx);
}

function anySpeaking(st) {
  if (st.words) return false;      // loudness never holds anything in word mode
  return Object.values(st.speakers).some(s => s.state === "speaking");
}

function dropUtt(st, fx) {
  cancelStreams(st.utt, fx);
  fx.push({do: "bubble", utt: st.utt.id, text: "", status: "dropped"});
  st.utt = null;
  for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
}

function newUtt(st, speakerId, clips = []) {
  return {id: "u" + (++st.seq), clips, status: "open", speaker: speakerId || "",
          lastEnd: null, deadline: null, unfinished: false, continues: 0};
}

// The latest end among clips that have ended (null if none / one is still open).
function lastEndOf(clips) {
  if (!clips.length || clips.some(c => c.end == null)) return null;
  return Math.max(...clips.map(c => c.end));
}

// An utterance is gone: any stream still open in it must be closed too.
function cancelStreams(u, fx) {
  for (const c of (u ? u.clips : [])) {
    if (c.streaming && !c.finalizing) { c.finalizing = true; fx.push({do: "cancel_stream", capture_start: c.start, why: "dropped"}); }
  }
}

function isWordlessStream(st, c) {
  return st.words && c.streaming && !c.finalizing && c.lastWord == null;
}

function openStreams(u) {
  return u ? u.clips.filter(c => c.streaming && !c.finalizing) : [];
}

// Word mode: is the client's stream (capture start ``start``) still an open
// clip of the utterance? alice-chat feeds every frame into its open stream;
// one the machine no longer tracks would swallow all later speech.
export function tmStreamOpen(st, start) {
  return openStreams(st.utt).some(c => c.start === start);
}

// Every open stream is a streaming clip of the utterance. A transition that
// drops one (a rejected probe, an unsuperseded continuation, a committed
// turn) must tell the client to close it: otherwise the client keeps feeding
// every later word into a stream nobody reads and conversation mode goes
// deaf (live 2026-12-21 19:51: "it never started recording again").
function closeDropped(prev, st, fx) {
  const still = new Set((st.utt ? st.utt.clips : []).map(c => c.start));
  const told = new Set(fx.filter(e => e.do === "finalize" || e.do === "cancel_stream").map(e => e.capture_start));
  for (const c of openStreams(prev.utt)) {
    if (!still.has(c.start) && !told.has(c.start)) {
      fx.push({do: "cancel_stream", capture_start: c.start, why: "dropped"});
    }
  }
}

// Word mode: a probe (the sound since an interruption began) that has words
// but hasn't confirmed it ("yeah") is decided on its final pass once the
// VAD has gone quiet and the transcript caught up.
function settleProbe(st, fx, c) {
  const t = st.tentative;
  const mhm = !t && st.phone && owesAnswer(st) && tmAgrees(c.partial);    // nothing to wait for
  if ((!t && !mhm) || (t && c.start < t.start) || !c.streaming || c.finalizing || c.lastWord == null) return;
  if (c.vadEnd != null && c.covered != null && c.covered >= c.vadEnd + TM_WORDLESS_QUIET_MS) {
    c.finalizing = true;
    fx.push({do: "finalize", capture_start: c.start});
  }
}

// Word mode: the end of the latest non-filler word among clips (null: none yet).
function lastWordOf(clips) {
  const xs = clips.map(c => c.lastWord).filter(x => x != null);
  return xs.length ? Math.max(...xs) : null;
}

// Word mode: a stream that has carried no word — once the VAD went quiet
// and the transcript caught up past that, or after TM_WORDLESS_MAX_MS — was
// breath / a scream / room tone: it is dropped, and with it an utterance it
// alone made. Never a bubble, a send, a reopened turn or a stopped reply.
function dropIfWordless(st, fx, c) {
  const u = st.utt;
  if (!u || c.lastWord != null || !c.streaming || c.finalizing) return false;
  const quiet = c.vadEnd != null && c.covered != null && c.covered >= c.vadEnd + TM_WORDLESS_QUIET_MS;
  const long = st.at - c.start >= TM_WORDLESS_MAX_MS && c.covered != null;
  if (!quiet && !long) return false;
  u.clips = u.clips.filter(x => x !== c);
  fx.push({do: "cancel_stream", capture_start: c.start, why: quiet ? "quiet" : "long"});
  if (st.tentative) { resolveTentative(st, fx); return true; }
  if (u.status === "open" && !u.clips.length && !u.continues) {
    fx.push({do: "bubble", utt: u.id, text: "", status: "dropped"});
    st.utt = null;
    maybePlay(st, fx);
  } else if (u.status === "open" && u.deadline != null && st.at >= u.deadline) {
    tryFinish(st, fx);
  }
  return true;
}

// The words heard since an interruption began confirm it: carry it out.
function confirmTentative(st, fx) {
  const t = st.tentative;
  st.tentative = null;
  const u = st.utt;
  if (t.kind === "barge") {
    if (st.alice.state === "speaking" || (st.alice.state === "reply_queued" && st.playing)) {
      fx.push({do: "stop_tts", why: "barge-in"});
      aliceAfterSpeech(st);
      st.queued = false;
      st.playing = false;
      st.bargeIns = (st.bargeIns || 0) + 1;
    } else fx.push({do: "unduck"});
    return;
  }
  // supersede: he resumed while Alice was thinking — abandon that turn, the
  // same bubble grows, the stitched text goes out as a continuation.
  const tr = st.turns[t.turn];
  if (!u || u.status !== "soft" || u.turn !== t.turn || !tr || tr.status !== "inflight") return;
  const id = u.speaker || TM_DEFAULT_SPEAKER;
  if (t.pause != null) notePause(st, id, t.pause);
  tr.status = "superseded";
  fx.push({do: "supersede", turn: u.turn, utt: u.id});
  u.continues = u.turn;
  u.resumeAt = t.start;
  u.status = "open";
  u.turn = 0;
  u.deadline = null;
  u.lastEnd = st.words ? lastWordOf(u.clips.filter(c => c.start >= t.start))
    : lastEndOf(u.clips.filter(c => c.start >= t.start));
  if (st.words) armWindow(st, fx);
  if (st.alice.state === "thinking") st.alice = {state: "idle", turn: 0};
}

// The sound since the interruption began was noise (or a lone "yeah"):
// forget it, Alice carries on.
function rejectTentative(st, fx) {
  const t = st.tentative;
  st.tentative = null;
  const u = st.utt;
  // The rejected probe clips (a "yeah", a cough the recogniser made a word
  // of) get a clip-log outcome too.
  const gone = u ? u.clips.filter(c => c.start >= t.start).map(c => c.start) : [];
  if (gone.length) fx.push({do: "clips_dropped", starts: gone, why: "backchannel"});
  if (t.kind === "barge") {
    fx.push({do: "unduck"});
    if (u && u.status === "open" && !u.clips.some(c => c.start < t.start)) dropUtt(st, fx);
    else if (u) u.clips = u.clips.filter(c => c.start < t.start);
    maybePlay(st, fx);
    return;
  }
  if (u) u.clips = u.clips.filter(c => c.start < t.start);
  for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
  fx.push({do: "probe_dropped", turn: t.turn});
}

// After every clip result / onset end: has the interruption been decided?
function resolveTentative(st, fx) {
  const t = st.tentative;
  if (!t) return;
  const u = st.utt;
  if (!u) { st.tentative = null; if (t.kind === "barge") fx.push({do: "unduck"}); return; }
  const probes = u.clips.filter(c => c.start >= t.start);
  // Word mode: a stream's partial words confirm it as soon as they appear.
  const text = probes.map(c => ({start: c.start, t: (c.pending ? (st.words ? c.partial : "") : c.text) || ""}))
    .filter(x => x.t).sort((a, b) => a.start - b.start).map(x => x.t.trim()).join(" ");
  // A resume must say something new: the sent words heard again (echo,
  // pre-roll) don't abandon the turn Alice is answering.
  const sent = t.kind === "supersede" && st.turns[t.turn] ? st.turns[t.turn].text : "";
  if (st.phone) {
    if (tmCutsIn(text)) { confirmTentative(st, fx); return; }
  } else
  if (tmConfirms(text) && (t.kind !== "supersede" || tmNewWords(sent, text).length)) {
    confirmTentative(st, fx); return;
  }
  // A probe with no words at all = noise: decided now, even though the
  // sound goes on (a crying baby never ends its run of clips). Real words
  // later open a fresh interruption.
  const noise = !text && probes.some(c => !c.pending && !c.text);
  if (!noise && (probes.some(c => c.pending) || anySpeaking(st))) return;    // still listening
  if (st.phone && tmChecksLine(text)) fx.push({do: "check"});
  rejectTentative(st, fx);
}

function tryFinish(st, fx) {
  const u = st.utt;
  if (!u || u.status !== "open" || u.deadline == null || st.at < u.deadline) return;
  if (st.tentative) return;                                       // decided on its transcript first
  if (!st.words && humanSpeaking(st)) return;
  if (st.words) {
    // The transcript must have caught up to (nearly) the deadline: a word
    // still in the recogniser's queue must get its chance to extend the turn.
    const open = u.clips.filter(c => c.streaming && !c.finalizing);
    const cut = u.deadline - TM_COVER_SLACK_MS;
    const behind = open.some(c => c.start < cut && (c.covered == null || c.covered < cut));
    if (behind) { u.ready = true; return; }
    if (open.some(c => c.tail > 0) && st.at < u.deadline + TM_TAIL_GRACE_MS) { u.ready = true; return; }
    for (const c of open) {
      // A stream with no word yet (a breath after he stopped) never holds
      // the turn: it rides along as a probe (softSend) — words in it later
      // supersede, nothing in it is dropped.
      if (c.lastWord == null) continue;
      c.finalizing = true;
      fx.push({do: "finalize", capture_start: c.start});
    }
  }
  if (u.clips.some(c => c.pending && !isWordlessStream(st, c))) { u.ready = true; return; }   // send once STT lands
  softSend(st, fx);
}

export function tmStep(prev, ev) {
  const st = clone(prev);
  const fx = [];
  const at = ev.at == null ? st.at : ev.at;
  st.at = Math.max(st.at, at);

  if (st.ended && ev.type !== "undo") {
    if (ev.type === "reply_arrived") fx.push({do: "reply", key: ev.key, verdict: "show"});
    return {st, effects: fx};
  }

  switch (ev.type) {
    case "vad_start": {
      // Barge-in, tentatively: an onset over Alice ducks her; only words
      // (clip_transcribed → tmConfirms) stop her. Noise restores her volume.
      const aliceTalking = st.alice.state === "speaking" || (st.alice.state === "reply_queued" && st.playing);
      if (aliceTalking && !st.tentative) {
        if (!tmNoisy(st)) fx.push({do: "duck"});
        st.tentative = {kind: "barge", start: at, ducked: !tmNoisy(st)};
      }
      let u = st.utt;
      let id = (u && u.speaker) || ev.speaker || TM_DEFAULT_SPEAKER;
      if (st.words && u && u.clips.some(c => c.streaming && !c.finalizing)) {
        for (const c of u.clips) if (c.streaming) c.vadEnd = null;
        bubble(st, fx);              // the open stream already carries this audio
        break;
      }
      if (u && u.status === "open") {
        if (!st.words) {             // word mode: pauses come from word gaps, the deadline from words
          if (u.lastEnd != null) notePause(st, id, at - u.lastEnd);
          u.deadline = null;
        }
      } else if (!st.phone && u && u.status === "soft" && st.turns[u.turn] && st.turns[u.turn].status === "inflight"
                 && st.alice.state === "thinking" && st.alice.turn === u.turn) {
        // He may have resumed while Alice is still thinking. His turn stays
        // sent until this clip's words confirm it (then: supersede); a
        // noise onset must never drop her reply.
        if (!st.tentative) {
          st.tentative = {kind: "supersede", turn: u.turn, start: at,
                          pause: u.lastEnd != null ? at - u.lastEnd : null};
        }
      } else {
        u = st.utt = newUtt(st, ev.speaker);
        id = ev.speaker || TM_DEFAULT_SPEAKER;     // a new utterance: not the previous one's speaker
      }
      u.clips.push({start: at, end: null, pending: true, text: "", speaker: "", confidence: "none",
                    ...(st.words ? {streaming: true, partial: "", lastWord: null, covered: null} : {})});
      if (st.words) { if (u.streamStart == null || u.status !== "open") u.streamStart = at; }
      else speaker(st, id).state = "speaking";
      bubble(st, fx);
      break;
    }
    case "partial": {                // word mode: the words so far in a stream clip
      const u = st.utt;
      const c = u && u.clips.find(x => x.start === ev.capture_start);
      if (!c || !c.pending) break;
      c.partial = String(ev.text || "").trim();
      c.tail = Number(ev.tail) || 0;
      if (ev.covered_at != null) c.covered = Math.max(c.covered || 0, ev.covered_at);
      const spans = (ev.spans || []).filter(x => Array.isArray(x) && x[1] != null);
      const prevLast = c.lastWord;
      const n = spans.length;
      const last = n ? spans[n - 1][1] : null;
      // New word: more words than before, or one ending past the last one.
      const fresh = n > 0 && (prevLast == null || n > (c.nWords || 0) || last > prevLast + 50);
      if (fresh) {
        c.lastWord = prevLast == null ? last : Math.max(prevLast, last);
        c.nWords = n;
        c.lastText = ev.last || "";
      } else if (n && n === c.nWords && ev.last && ev.last === c.lastText && last < prevLast) {
        // The same last word, re-timed with more audio after it: a word at the
        // very end of the buffer gets a late end, the next partial corrects it.
        c.lastWord = last;
      }
      if (c.lastWord != null) c.end = c.lastWord;
      const moved = c.lastWord !== prevLast;
      if (u.status === "open" && c.lastWord != null) {
        // The same words can read differently one pass later ("…right now" →
        // "…right now?"), which matters when the wait depends on them.
        if (moved || u.lastEnd == null || st.wordEndMs) {
          u.lastEnd = lastWordOf(u.clips);
          armWindow(st, fx);
        }
      }
      if (st.tentative) {
        resolveTentative(st, fx);
        if (st.utt !== u) break;
      }
      if (dropIfWordless(st, fx, c)) break;
      cutOff(st, fx);
      settleProbe(st, fx, c);
      bubble(st, fx);
      if (u.status === "open" && (u.ready || (u.deadline != null && st.at >= u.deadline))) { u.ready = false; tryFinish(st, fx); }
      break;
    }
    case "stream_lost": {            // no more partials: VAD clips from here on
      st.words = false;
      const u = st.utt;
      if (u) {
        for (const c of u.clips) if (c.streaming && !c.finalizing) { c.finalizing = true; c.covered = Infinity; }
        if (u.status === "open" && u.lastEnd == null && hasWords(u)) { u.lastEnd = at; armWindow(st, fx); }
      }
      break;
    }
    case "vad_end": {
      if (st.words) {                // word mode: silence by loudness only lets a wordless stream go
        const u = st.utt;
        const c = u && u.clips.find(x => x.streaming && !x.finalizing);
        if (c) { c.vadEnd = at; if (!dropIfWordless(st, fx, c)) settleProbe(st, fx, c); }
        break;
      }
      const u = st.utt;
      const id = (u && u.speaker) || ev.speaker || TM_DEFAULT_SPEAKER;
      const sp = speaker(st, id);
      if (sp.state === "speaking") sp.state = "pausing";
      if (u && u.status === "open") {
        const c = [...u.clips].reverse().find(x => x.end == null);
        if (c) c.end = at;
        u.lastEnd = at;
        armWindow(st, fx);
        bubble(st, fx);
      } else if (u && st.tentative) {            // a probe clip on a soft-sent turn
        const c = [...u.clips].reverse().find(x => x.end == null);
        if (c) c.end = at;
      }
      break;
    }
    case "unfinished_hint": {
      const u = st.utt;
      if (u && u.status === "open") { u.unfinished = !!(ev.unfinished ?? true); armWindow(st, fx); }
      break;
    }
    case "clip_transcribed": {
      const u = st.utt;
      const c = u && u.clips.find(x => x.start === ev.capture_start);
      const words = !ev.noise && String(ev.text || "").trim();
      st.noiseAt = words ? null : at;   // (orphans too: a rejected noise run keeps the room noisy)
      if (!c) {                       // a clip from an utterance already gone (mode restarted)
        fx.push({do: "orphan", capture_start: ev.capture_start});
        break;
      }
      c.pending = false;
      c.text = words || "";
      if (c.streaming) {
        c.streaming = false;
        if (c.end == null) c.end = c.lastWord != null ? c.lastWord : at;
        if (u.status === "open" && c.text && u.lastEnd == null) u.lastEnd = c.end;
      }
      c.token = ev.token || null;
      c.clip = ev.clip || null;
      let spk = ev.speaker || "", conf = ev.confidence || "none";
      // Inheritance (behaviour 2): a short / unmatched clip starting soon
      // after a confidently identified one, with no other enrolled voice in
      // between, is that speaker at low confidence.
      const lc = st.lastConfident;
      if (conf !== "high" && c.text && lc && c.start >= lc.start && c.start - lc.end <= TM_INHERIT_MS
          && (!spk || spk === "short" || spk === "unknown" || spk === lc.speaker)) {
        spk = lc.speaker; conf = "low"; c.inherited = true; c.inheritFrom = lc.clip || null;
      }
      c.speaker = spk; c.confidence = conf;
      if (conf === "high" && c.text && isName(spk)) {
        if (!lc || c.start >= lc.start) st.lastConfident = {speaker: spk, start: c.start, end: c.end ?? at, clip: c.clip};
      } else if (conf === "high" || (lc && spk && spk !== lc.speaker && conf !== "none")) {
        // another voice in between breaks inheritance
        st.lastConfident = null;
      }
      // The utterance belongs to whoever the clips say; pauses move with it.
      const who = tmUttSpeaker(u.clips);
      if (who.speaker !== TM_DEFAULT_SPEAKER && who.speaker !== "unknown" && who.speaker !== "multiple"
          && who.speaker !== u.speaker) {
        adopt(st, u.speaker || TM_DEFAULT_SPEAKER, who.speaker);
        u.speaker = who.speaker;
      }
      // Only the newest clip (by capture start) says whether the thought is unfinished.
      const latest = u.clips.reduce((a, x) => (x.start > a.start ? x : a), u.clips[0]);
      if (latest === c && ev.unfinished != null) u.unfinished = !!ev.unfinished;
      if (st.tentative) {
        resolveTentative(st, fx);
        if (st.utt !== u) break;                  // noise over Alice: the utterance is gone
      }
      if (u.status === "open" && !c.text && !st.tentative && u.clips.includes(c)
          && u.clips.some(x => x !== c && x.text)) {
        // A wordless clip (a breath, the baby, a scream) inside his pause
        // doesn't hold his turn open: forget it, the window runs from his
        // last words again. (A probe clip that an interruption just rejected
        // is already gone; that path keeps its own timing.)
        u.clips = u.clips.filter(x => x !== c);
        const ends = u.clips.filter(x => x.end != null).map(x => x.end);
        if (ends.length) u.lastEnd = Math.max(...ends);
      }
      if (st.phone && u.status === "open" && !st.tentative && !u.clips.some(x => x.pending) && owesAnswer(st)
          && tmUttText(u) && tmAgrees(tmUttText(u))) { dropUtt(st, fx); break; }
      cutOff(st, fx);
      if (u.status === "open") {
        if (!u.clips.some(x => x.pending || x.text) && !Object.values(st.speakers).some(s => s.state === "speaking")) {
          if (!u.continues) {   // only noise was heard: no bubble, nothing sent
            fx.push({do: "bubble", utt: u.id, text: "", status: "dropped"});
            st.utt = null;
            for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
            maybePlay(st, fx);
            break;
          }
        }
        armWindow(st, fx);
        bubble(st, fx);
        if (u.ready || (u.deadline != null && st.at >= u.deadline)) { u.ready = false; tryFinish(st, fx); }
      }
      break;
    }
    case "window_elapsed": {
      tryFinish(st, fx);
      maybePlay(st, fx);
      break;
    }
    case "turn_ingested": {          // the backend took that message in (row no longer queued)
      const t = st.turns[ev.turn];
      if (t) t.ingested = true;
      break;
    }
    case "reply_arrived": {
      // Untagged (older backends): a reply only while one of his turns is open.
      const open = Object.values(st.turns).some(t => t.status === "inflight" || t.status === "superseded" && !t.replied);
      const kind = ev.kind || (open ? "reply" : "status");
      if (kind === "status") { fx.push({do: "reply", key: ev.key, verdict: "show"}); break; }
      const turn = ev.turn || tmReplyTurn(st);
      const t = st.turns[turn];
      if (st.phone) {
        if (t && t.status === "inflight") t.status = "answered";
        if (st.alice.state === "thinking" && st.alice.turn === turn) st.alice = {state: "idle", turn: 0};
        fx.push({do: "reply", key: ev.key, turn, verdict: !t ? "show" : t.status === "superseded" ? "superseded" : "speak"});
        break;
      }
      const u0 = st.utt;
      if (t && t.status === "superseded" && u0 && u0.continues === turn && u0.status === "open") {
        // Her answer landed after he resumed but before the continuation
        // went out (live 2026-12-20: every reply hidden this way). The
        // answer stands: shown and spoken once he's done; what he's saying
        // now is a new utterance, not a continuation of the answered turn.
        t.status = "answered";
        fx.push({do: "unsupersede", turn, utt: u0.id});
        u0.continues = 0;
        if (u0.resumeAt != null) u0.clips = u0.clips.filter(c => c.start >= u0.resumeAt);
        u0.resumeAt = null;
        bubble(st, fx);
        fx.push({do: "reply", key: ev.key, verdict: "speak", turn});
        st.alice = {state: "reply_queued", turn};
        st.queued = true;
        st.replyTurn = turn;
        maybePlay(st, fx);
        break;
      }
      if (t && t.status === "superseded") t.replied = true;
      // Only a reply that arrives after the continuation was sent is
      // superseded: shown (marked "not read aloud"), never spoken.
      if (t && t.status === "superseded") { fx.push({do: "reply", key: ev.key, verdict: "superseded", turn}); break; }
      if (!t) { fx.push({do: "reply", key: ev.key, verdict: "show"}); break; }   // not an answer to his turn
      if (t.status === "inflight") {
        t.status = "answered";
        const u = st.utt;
        // Her reply beat the transcript of an unconfirmed resume: the reply
        // stands (noise never drops it); his new speech, if it is speech,
        // becomes the next utterance.
        let carry = null;
        const tt = st.tentative;
        if (tt && tt.kind === "supersede" && tt.turn === turn && u) {
          carry = u.clips.filter(x => x.start >= tt.start);
          u.clips = u.clips.filter(x => x.start < tt.start);
          st.tentative = null;
        }
        if (u && u.status === "soft" && u.turn === turn) {
          fx.push({do: "commit", utt: u.id, turn});
          st.utt = null;
        } else {
          fx.push({do: "commit", utt: t.utt, turn});   // his bubble is a normal message now
        }
        if (carry && carry.length) {
          const nu = st.utt = newUtt(st, u.speaker, carry);
          nu.lastEnd = st.words ? lastWordOf(carry) : lastEndOf(carry);
          if (st.words) nu.streamStart = Math.min(...carry.map(x => x.start));
          if (!anySpeaking(st)) armWindow(st, fx);
          bubble(st, fx);
        }
      }
      // A reply to an older turn while a newer one is in flight: text only.
      if (st.alice.state === "thinking" && st.alice.turn && st.alice.turn !== turn) {
        fx.push({do: "reply", key: ev.key, verdict: "show", turn});
        break;
      }
      fx.push({do: "reply", key: ev.key, verdict: "speak", turn});
      if (st.alice.state !== "speaking") st.alice = {state: "reply_queued", turn};
      st.queued = true;
      st.replyTurn = turn;
      maybePlay(st, fx);
      break;
    }
    case "tts_started": {
      if (st.alice.state === "speaking") break;
      if (!tmCanSpeak(st)) {          // someone took the floor first: never talk over him
        fx.push({do: "stop_tts", why: "floor"});
        break;
      }
      st.alice = {state: "speaking", turn: st.replyTurn || st.alice.turn};
      st.queued = false;
      st.playing = true;
      break;
    }
    case "tts_ended": {
      st.playing = !!ev.more;
      if (ev.more) { st.alice = {state: "reply_queued", turn: st.alice.turn}; st.queued = true; maybePlay(st, fx); break; }
      if (st.alice.state === "speaking" || st.alice.state === "reply_queued") aliceAfterSpeech(st);
      st.queued = false;
      // She finished on her own while a barge-in was undecided: nothing to
      // stop any more; what he said is an ordinary utterance now.
      if (st.tentative && st.tentative.kind === "barge") {
        st.tentative = null;
        fx.push({do: "unduck"});
        const u = st.utt;
        if (u && u.status === "open") { armWindow(st, fx); tryFinish(st, fx); }
      }
      break;
    }
    case "user_stop_tap": {
      if (st.alice.state === "speaking" || st.alice.state === "reply_queued" || st.queued) {
        fx.push({do: "stop_tts", why: "tap"});
        if (st.tentative && st.tentative.kind === "barge") st.tentative = null;
        if (st.alice.state !== "thinking") aliceAfterSpeech(st);
        st.queued = false;
        st.playing = false;
      }
      break;
    }
    case "end_tap": {
      st.ended = {at, until: at + TM_UNDO_MS};
      st.tentative = null;
      if (st.alice.state === "speaking" || st.queued) fx.push({do: "stop_tts", why: "end"});
      st.queued = false;
      st.playing = false;
      fx.push({do: "end", undoUntil: st.ended.until});
      break;
    }
    case "undo": {
      if (st.ended && at <= st.ended.until) {
        st.ended = null;
        st.alice = {state: "idle", turn: 0};
        for (const s of Object.values(st.speakers)) s.state = "silent";
        st.utt = null;
        st.tentative = null;
        fx.push({do: "resume"});
      }
      break;
    }
    default:
      break;
  }
  // Phone: he was speaking over her, and nothing came of it.
  if (st.over && (!st.utt || st.utt.status !== "open")) {
    st.over = false;
    fx.push({do: "go_on"});
  }
  closeDropped(prev, st, fx);
  return {st, effects: fx};
}

// Seed pauses persisted between sessions (localStorage), per speaker.
export function tmPausesOf(st) {
  const out = {};
  for (const [id, s] of Object.entries(st.speakers)) if (id !== TM_DEFAULT_SPEAKER && s.pauses.length) out[id] = s.pauses;
  return out;
}
