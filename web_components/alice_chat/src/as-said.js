// as-said.js — in a conversation her words stand on the screen when she says them, like a
// transcript, and not before (docs/components/words_as_spoken.md).
//
// The clock is the sound that is playing (``audio.currentTime``). When each word is said comes from
// the console with that sound (X-Voice-Words). Nothing depends on it to be seen: a sound that fails,
// or gets stuck, shows its text without it.
//
// The page tells ``AsSaid`` what is to be said (``add``), what is playing (``begin``, ``end``), and that she
// was silenced (``hush``); it calls ``draw`` for a message whose visible part has changed.

/** Nothing is heard for so long although it should be: go on without the sound, at her pace. */
export const LATE_MS = 1500;
/** …and so long for a sound that is still being made or fetched. */
export const FETCH_MS = 4000;
/** A word is there this much earlier than the clock says: until the frame is drawn takes about as long. */
export const AHEAD_MS = 50;
/** Letters a second: about hers. */
export const PACE = 15;

/** The words of ``text`` between two places, as the console counts them: at white space. */
export function wordsOf(text, from = 0, to = text.length) {
  return [...text.slice(from, to).matchAll(/\S+/g)].map(m => from + m.index + m[0].length);
}

/** "0,120,340" → [0, 120, 340]; anything else: none. */
export function parseWords(header) {
  const at = String(header || "").split(",").filter(Boolean).map(Number);
  return at.every(x => Number.isFinite(x) && x >= 0) ? at : [];
}

/** Up to where in the text it is said after ``ms`` of the sound. ``ends``: of its words. */
export function saidAt({from, to, ends, at}, ms) {
  if (at.length !== ends.length) return to;       // a console that says nothing about it: with its first sound
  let n = 0;
  while (n < at.length && at[n] <= ms) n++;
  return n === ends.length ? to : n ? ends[n - 1] : from;
}

const LINK = /!?\[[^\]\n]*\]\([^)\n]*\)/g;
const TABLE = /(?:^[ \t]*\|.*(?:\n|$))+/gm;
const FENCE = /^[ \t]*```[^]*?(?:^[ \t]*```[ \t]*$|$(?![^]))/gm;

/** The beginning of a message up to ``n``, so that it can be drawn: a link, a table and a code block come as
 *  one, and bold that has only begun is closed. */
export function visible(text, n) {
  if (n >= text.length) return text;
  if (n <= 0) return "";
  for (const re of [FENCE, TABLE, LINK]) {
    for (const m of text.matchAll(re)) {
      if (m.index >= n) break;
      if (n < m.index + m[0].length) n = m.index + m[0].length;
    }
  }
  const s = text.slice(0, n).trimEnd();
  const here = s.slice(s.lastIndexOf("\n\n") + 1).replace(FENCE, "").replace(LINK, "");
  const code = (here.match(/`/g) || []).length % 2 ? "`" : "";
  const plain = here.replace(/`[^`]*`/g, "").replace(/^[ \t]*[*+-][ \t]/gm, "");
  const open = [];
  for (const [mark] of plain.matchAll(/\*\*|__|~~|(?<![\w*])\*(?=\S)|(?<=\S)\*(?![\w*])|(?<!\w)_(?=\S)|(?<=\S)_(?!\w)/g)) {
    if (open[open.length - 1] === mark) open.pop(); else open.push(mark);
  }
  return s + code + open.reverse().join("");
}

/** The place ``n`` of ``old`` in ``text``. As it is stored, a text differs from its draft as a rule only in the
 *  spaces: so the letters before it are counted. */
export function placeIn(text, old, n) {
  if (text.startsWith(old.slice(0, n))) return n;
  let ink = old.slice(0, n).replace(/\s+/g, "").length, i = 0;
  for (; ink > 0 && i < text.length; i++) if (/\S/.test(text[i])) ink--;
  return i;
}

export class AsSaid {
  /** ``draw(t)``: the visible part of ``t`` has changed. ``line(text)``: she begins this sentence. ``frame``: requestAnimationFrame.
   *  ``held()``: we have silenced her ourselves for a moment. */
  constructor({draw, line = () => {}, now = () => performance.now(), frame = f => requestAnimationFrame(f), calm = () => false, held = () => false}) {
    Object.assign(this, {draw, line, now, frame, calm, held});
    this.all = new Map();        // key of a message → what is known of it
    this.cur = null;             // what is being said
    this._on = false;
  }

  get(key) { return this.all.get(key); }

  /** From now on this message of hers comes as she says it. */
  open(key, text) {
    let t = this.all.get(key);
    if (!t) {
      t = {key, text, upto: 0, next: 0, waiting: 0, parts: [], final: false, stopped: false};
      this.all.set(key, t);
    }
    return t;
  }

  /** The same message, as it is written now. */
  retext(t, text) {
    const old = t.text;
    if (text === old) return;
    t.text = text;
    for (const x of t.parts) {
      if (x.done) continue;
      for (const k of ["from", "to", "asked"]) if (x[k] != null) x[k] = placeIn(text, old, x[k]);
      if (x.sound) x.ends = wordsOf(text, x.from, x.asked ?? x.to);
    }
    t.next = placeIn(text, old, t.next);
    t.upto = placeIn(text, old, t.upto);
  }
  write(t, text, final = false) { this.retext(t, text); t.final = t.final || final; this._over(t); }

  /** A piece of it is going to be said, up to ``to``. What isn't said in between comes with it. */
  add(t, to) {
    const part = {t, from: t.next, to: Math.max(t.next, Math.min(to, t.text.length)), ends: [], at: [], sound: null, since: 0};
    t.next = part.to;
    t.waiting++;
    t.parts.push(part);
    return part;
  }
  /** What stands on the screen for it: that is what the console is asked about. */
  shown(part) { part.asked = part.to; return part.t.text.slice(part.from, part.to); }

  /** It is next, but there is no sound of it yet. */
  wait(part) { this.cur = part; part.sound = null; part.since = this.now(); part.last = part.since; this._run(); }

  /** Its sound begins. ``sound``: {currentTime}. ``at``: when its words are said (ms). */
  begin(part, sound, at) {
    const {t} = part;
    this.cur = part;
    t.stopped = false;
    Object.assign(part, {sound, at, ends: wordsOf(t.text, part.from, part.asked ?? part.to), heard: -1, since: this.now(), last: this.now()});
    const line = t.text.slice(part.from, part.to).trim();
    if (line && !part.told) { part.told = true; this.line(line); }
    this._show(t, this.calm() ? part.to : saidAt(part, AHEAD_MS));
    this._run();
  }

  /** It was said, or can't be: either way it stands there. */
  end(part) {
    if (this.cur === part) this.cur = null;
    if (part.done) return;
    part.done = true;
    part.t.waiting--;
    this._show(part.t, part.to);
    this._over(part.t);
  }

  /** She was silenced: what stands there now is what was heard. If she goes on after
   *  all, ``begin`` comes again. */
  hush() {
    if (this.cur) this.step();
    for (const t of this.all.values()) t.stopped = true;
    this.cur = null;
  }

  /** All of it, now. */
  release(key) {
    const t = this.all.get(key);
    if (!t) return;
    this.all.delete(key);
    if (this.cur && this.cur.t === t) this.cur = null;
    t.whole = true;
    t.upto = t.text.length;
    this.draw(t);
  }
  releaseAll() { for (const k of [...this.all.keys()]) this.release(k); }

  _show(t, n) {
    if (n <= t.upto || t.whole) return;
    t.upto = n;
    this.draw(t);
  }

  /** Nothing more of it will be said: the rest, which isn't for the ear, comes too. */
  _over(t) { if (t.final && !t.waiting && !t.stopped && !t.loading) this.release(t.key); }

  _run() {
    if (this._on) return;
    this._on = true;
    const tick = () => {
      if (!this.cur) { this._on = false; return; }
      this.step();
      this.frame(tick);
    };
    this.frame(tick);
  }

  step() {
    const p = this.cur, now = this.now();
    if (!p) return;
    const dt = Math.min(now - p.last, 1000);
    p.last = now;
    if (p.sound) {
      const ms = p.sound.currentTime * 1000;
      if (this.held() || ms !== p.heard) p.since = now;
      p.heard = ms;
      if (!this.calm()) this._show(p.t, saidAt(p, ms + AHEAD_MS));
    }
    if (now - p.since < (p.sound ? LATE_MS : FETCH_MS)) { p.pace = null; return; }
    p.pace = (p.pace ?? p.t.upto) + dt * PACE / 1000;
    const ends = wordsOf(p.t.text).filter(e => e <= p.pace);
    if (ends.length) this._show(p.t, ends[ends.length - 1]);
    if (p.t.final && p.pace >= p.t.text.length) this.release(p.t.key);      // should its sound come after all, it is only heard
  }
}
