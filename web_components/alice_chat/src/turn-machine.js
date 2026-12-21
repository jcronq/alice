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
//   unsupersede {turn, utt}       her answer to it landed before the continuation
//                                 went out: the turn stands (bubble back, reply speaks)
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

export const TM_WINDOW_DEFAULT_MS = 1500;   // = the old CONV_MERGE_SILENCE_MS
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
// One of these on its own confirms too ("Stop." / "Wait!" / "Alice?").
export const TM_STOP_WORDS = new Set(["stop", "wait", "alice", "hold", "pause", "quiet", "enough",
  "hush", "shush", "shh", "hey"]);
// Fillers, plus what STT makes of a crying baby / a squeal ("Uh uh", "Wah!").
const TM_FILLERS = new Set(["uh", "um", "umm", "uhm", "hm", "hmm", "mm", "mhm", "mmm", "ah", "eh", "er",
  "erm", "oh", "huh", "wah", "waah", "wa", "aah", "ahh", "ow", "ooh", "oo", "aw", "eee"]);

export function tmInit({at = 0, windowDefaultMs = TM_WINDOW_DEFAULT_MS, pauses = null} = {}) {
  return {
    at, seq: 0, turnSeq: 0, ended: null,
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
  if (u && u.status === "open" && u.clips.length && (!noisy || tmUttText(u))) {
    return u.speaker || TM_DEFAULT_SPEAKER;   // pausing: still his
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
  const text = tmUttText(u);
  const pending = u.clips.some(c => c.pending);
  const anySpeaking = Object.values(st.speakers).some(s => s.state === "speaking");
  const status = u.status === "soft" ? "soft"
    : anySpeaking ? "hearing" : "listening";
  fx.push({do: "bubble", utt: u.id, text, status, pending, continues: u.continues || 0});
}

function armWindow(st, fx) {
  const u = st.utt;
  if (!u || u.status !== "open" || u.lastEnd == null) return;
  const id = u.speaker || TM_DEFAULT_SPEAKER;
  u.deadline = u.lastEnd + tmWindowMs(st, id, {unfinished: !!u.unfinished});
  fx.push({do: "arm", at: u.deadline});
}

function maybePlay(st, fx) {
  if (st.queued && st.alice.state === "reply_queued" && tmCanSpeak(st)) fx.push({do: "play"});
}

function softSend(st, fx) {
  const u = st.utt;
  const text = tmUttText(u);
  if (!text) {                       // only noise: nothing to send
    fx.push({do: "bubble", utt: u.id, text: "", status: "dropped"});
    st.utt = null;
    for (const s of Object.values(st.speakers)) if (s.state === "pausing") s.state = "done";
    maybePlay(st, fx);
    return;
  }
  const who = tmUttSpeaker(u.clips);
  u.speaker = who.speaker === TM_DEFAULT_SPEAKER ? (u.speaker || TM_DEFAULT_SPEAKER) : who.speaker;
  const turn = ++st.turnSeq;
  const prev = u.continues ? st.turns[u.continues] : null;
  const prevText = prev ? prev.text : "";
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
  fx.push({do: "send", turn, utt: u.id, text: prev ? continuationText(prevText.split("\n").pop(), text) : text,
           shown: text, label: tmLabel(who.speaker, who.confidence),
           speaker: who.speaker, confidence: who.confidence, tokens, continues: u.continues || 0,
           starts: u.clips.filter(c => !c.pending && c.text).map(c => c.start)});
  bubble(st, fx);
  maybePlay(st, fx);
}

// Alice stopped talking: back to "thinking" if one of his turns is still
// in flight (a queued older reply played first), else idle.
function aliceAfterSpeech(st) {
  const newest = Math.max(0, ...Object.keys(st.turns).map(Number));
  const t = st.turns[newest];
  st.alice = t && t.status === "inflight" ? {state: "thinking", turn: newest} : {state: "idle", turn: 0};
}

function anySpeaking(st) {
  return Object.values(st.speakers).some(s => s.state === "speaking");
}

function dropUtt(st, fx) {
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
  u.lastEnd = lastEndOf(u.clips.filter(c => c.start >= t.start));
  if (st.alice.state === "thinking") st.alice = {state: "idle", turn: 0};
}

// The sound since the interruption began was noise (or a lone "yeah"):
// forget it, Alice carries on.
function rejectTentative(st, fx) {
  const t = st.tentative;
  st.tentative = null;
  const u = st.utt;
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
  const text = probes.filter(c => !c.pending && c.text).sort((a, b) => a.start - b.start)
    .map(c => c.text.trim()).join(" ");
  if (tmConfirms(text)) { confirmTentative(st, fx); return; }
  // A probe with no words at all = noise: decided now, even though the
  // sound goes on (a crying baby never ends its run of clips). Real words
  // later open a fresh interruption.
  const noise = !text && probes.some(c => !c.pending && !c.text);
  if (!noise && (probes.some(c => c.pending) || anySpeaking(st))) return;    // still listening
  rejectTentative(st, fx);
}

function tryFinish(st, fx) {
  const u = st.utt;
  if (!u || u.status !== "open" || u.deadline == null || st.at < u.deadline) return;
  if (st.tentative) return;                                       // decided on its transcript first
  if (humanSpeaking(st)) return;
  if (u.clips.some(c => c.pending)) { u.ready = true; return; }   // send once STT lands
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
      if (u && u.status === "open") {
        if (u.lastEnd != null) notePause(st, id, at - u.lastEnd);
        u.deadline = null;
      } else if (u && u.status === "soft" && st.turns[u.turn] && st.turns[u.turn].status === "inflight"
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
      u.clips.push({start: at, end: null, pending: true, text: "", speaker: "", confidence: "none"});
      speaker(st, id).state = "speaking";
      bubble(st, fx);
      break;
    }
    case "vad_end": {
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
          nu.lastEnd = lastEndOf(carry);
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
  return {st, effects: fx};
}

// Seed pauses persisted between sessions (localStorage), per speaker.
export function tmPausesOf(st) {
  const out = {};
  for (const [id, s] of Object.entries(st.speakers)) if (id !== TM_DEFAULT_SPEAKER && s.pauses.length) out[id] = s.pauses;
  return out;
}
