// listening-sounds.js — the small sounds of somebody listening, in conversation mode: a quiet
// "mm-hm" in a pause inside his thought, a "hm" or a breath before she answers, an "oh" for good
// news. An experiment, off unless the console says for whom (backend/listening.py); this file is
// only loaded then.
//
// Two parts. ``lsDecide`` is pure: given what is known right now it names a sound, or says why
// not. ``ListeningSounds`` watches the conversation for it, plays what it chose, and keeps the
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
//  - "Mm-hm" can be heard as a yes, so only plain telling gets one. A question, a request,
//    a judgement, anything with a risk: at most a level "mm". Something sad: nothing but the
//    breath before her answer, for SAD_MS.
//  - One known person: silent until voice ID names somebody they are for ("probably" is enough
//    to begin), and for good once it hears anybody else.

// Numbers from studies of people: a sound comes in a pause of 400 ms after 1 s of speech, and
// one listener makes one every 14 s (Truong, Poppe & Heylen 2010); most are under half a second
// (Edlund et al. 2010). People talk to her in short stretches, so she needn't wait for a long one:
// in recorded speech the pauses after 1.5 s were no more often the end than those after 4 s.
export const LS_PAUSE_MS = [500, 1100];   // the pause so far, when the sound reaches him
export const LS_SPEECH_MS = 1500;         // he has been speaking for this long since his turn, or her last sound, began
export const LS_WORDS = 4;                // …and so many words
export const LS_GAP_MS = 10000;           // between two hums while he talks
export const LS_ANY_GAP_MS = 1500;        // between any two sounds
export const LS_PER_MINUTE = 4;           // hums while he talks; and nothing before an answer if there were so many of any kind
export const LS_THINK_MS = [600, 2500];   // "hm": so long after his message went out, if there is no answer yet
export const LS_OH_GAP_MS = 5 * 60000;    // between two "oh": more often it is a habit, not surprise
export const LS_JUST_MS = 3000;           // no "hm" for a message that ended with an "mm" of hers
export const LS_WARM_MS = 2000;           // the echo canceller needs to have heard her this long
export const LS_TAIL_MS = 350;            // the room, after a sound
export const LS_SAD_MS = 10 * 60000;
export const LS_BELOW_DB = 18;            // a word that stays so far below his voice isn't his, while a sound plays
export const LS_STILL_DB = 10;            // a pause is one while nothing is so far above the quiet of the room

const GOES_ON = new Set(("and but because cause which plus while although " +
  "the a an to of with for from at into my your his her our their as than very " +
  "i i'm we we're they they're he she it's you're if when where what who whether " +
  "is are was were be been am has had just every gonna that's there's here's he's she's who's what's " +
  "i've we've you've they've i'll we'll you'll they'll he'll she'll i'd we'd they'd").split(" "));
// "On", "in" and the like end a sentence more often than not ("turn it on"), but seldom after a
// verb like "reading". Not these: "come on", "it's going on", "she is moving in", "what I was reading about".
const READING_ABOUT = /\b(?!(?:go|com|hold|hang|carry|mov|turn|switch|putt|keep|leav|bring|logg|plugg|sign|look|walk|runn|try)ing\b)[a-z]{2,}ing (?:on|in|about|by|through|around|over|under|between|without)[,"')]*$/i;
const ABOUT_THAT = /\b(?:what|which|who|that|things?|stuff|one)(?: [a-z']+){0,6}[,"')]*$/i;
// Do his words so far plainly go on? Only if the last one is a word hardly any sentence ends on.
// In recorded meetings people hum mostly after a finished sentence (three of four), but there a
// third of the pauses turned out to be the end of what he had to say. Half as often they do it
// here. "So…", "or…" and a comma of the recogniser's were the end too often as well.
export function lsGoesOn(text) {
  const t = String(text || "").trim().replace(/\u2019/g, "'");
  const last = (/([a-z']+)[,"')]*$/i.exec(t) || [])[1];
  return !!last && (GOES_ON.has(last.toLowerCase()) || (READING_ABOUT.test(t) && !ABOUT_THAT.test(t)));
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
// plain (any hum) | careful (only one with no yes in it) | sad (none)
export function lsTone(text) {
  const t = String(text || "").replace(/’/g, "'");
  return SAD.test(t) ? "sad" : /\?/.test(t) || CAREFUL.test(t) ? "careful" : "plain";
}

// ── "oh" ──
// Has he just told her good news? At the wrong moment an "oh" is worse than none, so three
// things have to be true of the whole message, and what nobody thought of gets none:
//  1. A clause of it is news of a kind on this list, with a person he belongs to where it could
//     be good news for the wrong one ("he got the job").
//  2. Before it every clause begins the way telling does. A request begins with a verb and a
//     question with a verb or a question word; neither is on that list. After it come at most the
//     few harmless things on OH_AFTER: "we got the house, it has termites" is no good news.
//  3. Nothing in it casts a doubt: lsTone finds it plain, and it has none of the words in OH_NOT.
const x = (lines) => lines.trim().replace(/\s*\n\s*/g, "");
const KIN = x(String.raw`(?:my|our) (?:\w+ )?(?:wife|husband|son|daughter|kids?|brother|sister|mom|mother|dad|father|grandma|grandpa
  |grandson|granddaughter|niece|nephew|cousin|uncle|aunt|friend|boyfriend|girlfriend|partner|roommate|boy|girl|little one)`);
const DID = "(?:'ve| have|'s| has)?(?: just| finally| actually| really| both)*";
const OURS = `(?:i|we|${KIN})${DID}`, WHO = `(?:i|we|he|she|they|${KIN})${DID}`;
const END = String.raw`(?=\s*(?:[.,!;]|$|(?:and|today|yesterday|this|last)\b))`;
const OH_NEWS = [
  // A pet only with where it was: "we found the cat" can be the worst news there is.
  x(String.raw`${WHO} found (?:the|our|my|his|her) (?:cat|kitten|dog|puppy|rabbit|bunny|hamster|turtle|tortoise|parrot)[.,!]?
    (?: (?:and )?(?:he|she|it)(?: was|'s| is))?(?: (?:just|all|hiding|asleep|sleeping|sitting|curled up|stuck|up|down|out|safe))*
    [ ](?:in|on|under|behind|inside) (?:the|my|our|a|his|her) (?:\w+(?:'s)? )?(?:attic|closet|basement|garage|shed|barn|bed|couch|sofa
    |laundry|dryer|drawer|cupboard|cabinet|box|porch|kitchen|bathroom|bathtub|bedroom|roof|tree)(?: the whole time| all along)?`),
  `(?:the|our|my) (?:missing )?(?:cat|dog|puppy|kitten)${DID} (?:came|walked) (?:back home|back in|back|home)${END}`,
  x(String.raw`(?:i|we)${DID} found (?:my|our) (?:\w+ )?(?:ring|necklace|wallet|passport)
    (?:[.,!]? it was (?:in|on|under|behind|inside) (?:the|my|our|a)(?: \w+){1,3})?`),
  `${OURS} (?:got|landed) (?:the|a new|my dream|his dream|her dream) job${END}`,
  `${OURS} got (?:promoted|(?:a|the) (?:big |huge )?(?:promotion|raise))${END}`,
  `they${DID} (?:gave|offered) (?:me|us) (?:a|the) (?:big |huge )?(?:promotion|raise|job)${END}`,
  `we${DID} got the (?:house|apartment)${END}`,
  `(?:they${DID} accepted our offer|our offer (?:just )?(?:got|was) accepted|(?:they|the bank)${DID} approved our (?:loan|mortgage))${END}`,
  String.raw`${WHO} passed (?:all (?:of )?)?(?:my|his|her|their|the) (?:\w+ )?(?:tests?|exams?|finals)${END}`,
  String.raw`${WHO} got (?:into|accepted to|accepted into|accepted at) (?:(?:my|his|her|the) )?(?:\w+ ){0,2}(?:college|school|university)${END}`,
  String.raw`${WHO} got (?:an a|straight a's|a perfect score) (?:on|in) (?:my|his|her|the) \w+`,
  "i (?:proposed|asked her to marry me)(?: last night| yesterday| today)?[.,]? (?:and )?she said yes",
  `${OURS} got engaged${END}`,
  `${KIN}(?:'s| is| are) getting married`,
  String.raw`${OURS} got married(?: \w+){0,2} (?:today|yesterday|last (?:night|weekend))`,
  `${KIN}${DID} had (?:her|the|their) (?:baby|twins)${END}`,
  `we're having (?:twins|a baby|a boy|a girl)${END}`,
  `(?:we're|i'm) going to be (?:grandparents|a (?:grandpa|grandma|dad|mom|father|mother)|an (?:uncle|aunt))${END}`,
  `(?:${WHO}|(?:the|our) baby${DID}) (?:took|said|lost|scored|hit) (?:his|her) first (?:steps?|words?|tooth|goal|home run)`,
  `(?:the|our) baby${DID} slept through the (?:whole )?night`,
  String.raw`${WHO} learned (?:how )?to (?:ride (?:his|her|a) bike|swim|walk|crawl|read)\b`,
  x(String.raw`(?:${OURS}|(?:our|my) team${DID}) won (?:the|a|our|my|his|her|first|second) (?:\w+ )?
    (?:game|match|race|championship|tournament|cup|title|final|contest|competition|lottery|raffle|award|medal|prize)`),
  String.raw`${OURS} won (?:\w+ )?(?:hundred|thousand) bucks`,
  `${WHO} (?:ran|finished) (?:a|the|my|his|her) (?:first )?(?:half )?marathon`,
  String.raw`${WHO} beat (?:my|his|her) (?:\w+ ){0,4}record${END}`,
  `(?:my|our) (?:first |new )?(?:book|article|story|paper|poem) (?:just |finally )?(?:got|was) (?:published|accepted)`,
  String.raw`${OURS} got (?:the )?tickets (?:for|to) (?:the|see)\b`,
  `you won't believe who i (?:just )?(?:ran into|met)`,
  "(?:there's|there was|i just saw) (?:a|an) (?:owl|eagle|hot air balloon|double rainbow|rainbow|shooting star)",
];
const FIRST = x(`(?:(?:um|uh|hey|so|well|oh|yeah|yes|wow|alice|and|now|just|finally|actually|really|today|tonight|yesterday|this morning
  |last night|guess what|you know what),? )*`);
const OH = new RegExp(`(?:^|[.,!;] )${FIRST}(?:${OH_NEWS.join("|")})`, "i");
const OH_BEGINS = new RegExp(`^${FIRST}(?:$|(?:${x(String.raw`i|we|he|she|it|they|that|this|there|my|our|his|her|their|the|a|an|all|both|each|everybody
  |everyone|in|on|at|after|for|with`)})\\b)`, "i");
// The rest of the clause with the news in it, and what may follow.
const OH_REST = /^(?: (?:today|tonight|yesterday|this|last|next|in|on|at|for|with|from|of|over|against|after)\b[^.,!;:]*)?$/i;
const OH_AFTER = new RegExp(`^${FIRST}(?:${x(String.raw`(?:it's |it was |it is )?a (?:\w+ )?(?:girl|boy)|(?:\w+ ){0,3}(?:pounds|ounces|hours|minutes)
  |(?:i|you|we) (?:still )?can't believe (?:it|this)|they (?:just )?(?:called|told) (?:me|us)(?: today| yesterday| this morning| last night)?
  |(?:i|he|she) starts? (?:on|in|next) \w+|my (?:\w+ ){0,2}(?:teacher|friend|roommate|coach|neighbor)
  |(?:(?:i|we|he|she|they|the kids|everybody|everyone|mom|dad|${KIN})(?:'m|'s|'re| am| is| are| was| were))?
  (?: ?(?:both|all|so|really|very|just|doing|super|pretty))* ?(?:happy|excited|proud|thrilled|healthy|great|fine|good|well|over the moon)`)})?$`, "i");
// In the news itself such words are all right.
const OH_FINE = /\blost (?:his|her) first tooth|\bgoing to be (?:a |an |grand)|\b(?:can't|won't) believe\b/gi;
const OH_NOT = re(String.raw`but | though | although | however | except | unless | if | whether | or | not | \w+n't | no | nobody | nothing | none | cannot
  without | only | even | still | again | already | told | you said | remember\w* | as you know | used to | ago | years? | months? | once | back (?:in|when|then)
  when i was | in (?:high school|nineteen|two thousand|\d{4}) | dream(?:ed|t|s)? | movie | film | novel | episode | character | pretend\w* | jok(?:e|ing)
  kidding | would | could | might | may | maybe | perhaps | probably | hop(?:e|ed|ing) | wish\w* | almost | nearly | supposed | expect\w* | imagine | time to
  \w+'(?:d|ll) | (?:i|we) (?:want|need|have to) | you can | yay | whatever | paperwork | unfortunately | sadly | worr\w* | nervous | stress\w* | cost\w*
  afford | expensive | tax\w* | debt | ex | lawyer | court | custody | jail | police | drugs? | sober | sick | ill | pain\w* | blood | fever | doctors? | nurse | clinic
  treatment | therapy | scan | intensive | early | weeks | premature | vet | limping | thin | barely | alive | body | road | street | late | bad | worse | worst
  poor | broken? | crash\w* | leak\w* | flood\w* | fires? | burn\w* | st[oe]le\w* | fight | fought | argu\w* | gone | leav(?:e|es|ing) | left | away | moving
  miss(?:ed|ing)? | problem | trouble | fail\w* | lost | lose | losing | speeding | parking | ugh | damn | shit | fuck\w*`);
const OH_WORDS = 30;                      // longer than that it is a story, and the news one part of it
export function lsGoodNews(text) {
  const t = String(text || "").replace(/’/g, "'").replace(/\s+/g, " ").trim(), m = OH.exec(t);
  if (!m || t.split(" ").length > OH_WORDS) return false;
  const known = t.replace(OH_FINE, "");
  if (lsTone(known) !== "plain" || OH_NOT.test(known)) return false;
  const clauses = (s) => s.split(/[.,!;:]+|\b(?:and|so|then|because|cause)\b/i);
  const [rest, ...after] = clauses(t.slice(m.index + m[0].length));
  return clauses(t.slice(0, m.index)).every(c => OH_BEGINS.test(c.trim() && c.trim() + " "))
    && OH_REST.test(rest.trimEnd()) && after.every(c => OH_AFTER.test(c.trim()));
}

// Made while he talks: the others come before an answer.
const inHisTalk = (p) => p.kind === "mm-hm" || p.kind === "mm";

// What to do now. ``v``:
//   now, off (why there are none at all, or ""), warmSince (when he first heard her),
//   played [{at, kind}], sadAt
//   talking (she is), noisy, muted
//   turn: open | over (sent, no answer yet) | ""   overAt, hmLast (the turn before had a "hm" or "oh")
//   said (the message that has just gone out)
//   text (his words so far), complete (they reach up to the pause), pauseMs, speechMs, words
// → {kind} or {why}
export function lsDecide(v) {
  const no = (why) => ({why});
  if (v.off) return no(v.off);
  if (v.talking || v.muted || v.noisy) return no("not now");
  if (v.warmSince == null || v.now - v.warmSince < LS_WARM_MS) return no("echo canceller not ready");
  const last = v.played[v.played.length - 1];
  if (last && v.now - last.at < LS_ANY_GAP_MS) return no("just made one");
  if (v.played.filter(p => v.now - p.at < 60000 && (v.turn === "over" || inHisTalk(p))).length >= LS_PER_MINUTE) return no("enough for this minute");
  const sad = v.sadAt != null && v.now - v.sadAt < LS_SAD_MS;
  if (v.turn === "over") {
    const t = v.now - v.overAt;
    if (sad) return no("sad");
    if (last && last.kind === "mm" && v.overAt - last.at < LS_JUST_MS) return no("just made one");
    if (v.hmLast || t < LS_THINK_MS[0] || t > LS_THINK_MS[1] || v.pauseMs < LS_THINK_MS[0]) return no("thinking");
    // An "oh" only ever takes the place of a "hm", so nothing else comes sooner or later for it.
    const oh = !v.played.some(p => p.kind === "oh" && v.now - p.at < LS_OH_GAP_MS) && lsGoodNews(v.said);
    return {kind: oh ? "oh" : "hm"};
  }
  if (v.turn !== "open") return no("nobody talks");
  if (v.pauseMs < LS_PAUSE_MS[0] || v.pauseMs > LS_PAUSE_MS[1]) return no("no short pause");
  if (v.speechMs < LS_SPEECH_MS || v.words < LS_WORDS) return no("he has only begun");
  if (v.played.some(p => v.now - p.at < LS_GAP_MS && inHisTalk(p))) return no("too soon");
  if (!v.complete) return no("last words not known yet");
  const tone = sad ? "sad" : lsTone(v.text);
  if (tone === "sad") return no("sad");
  // After a whole sentence he may be done, or not: nobody can tell from the words. An "mm" is right
  // either way, as people make one there before they answer. Only for plain telling, never the "mm-hm".
  if (!lsGoesOn(v.text)) return tone === "plain" && /[a-z0-9]\.["')]*$/i.test(v.text.trim()) ? {kind: "mm"} : no("may be finished");
  return {kind: tone === "plain" ? "mm-hm" : "mm"};
}

const HUM = /^(?:m+|h+m+|m+h+m+|u+h+u+h|a+h+a+)$/;
const isHum = (w) => HUM.test(String(w).toLowerCase().replace(/[^a-z]/g, ""));
const isOh = (w) => /^o+h+$/i.test(String(w).replace(/[^a-z]/gi, ""));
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
    this._ohs = new Set();             // …and those that begin with an "oh" of hers
    this.off = "nobody recognised yet";
    this.played = [];                  // {at, kind, id}
    this.why = "";                     // for a look from outside (debugging, tests)
    this._warmSince = null;
    this._voiceAt = null;              // his voice, last
    this._speechMs = 0;                // …and how much of it since the turn / her last sound
    this._words0 = 0;
    this._heard = null;                // {text, n, to}: words so far, and up to when
    this._turn = "";
    this._overAt = 0;
    this._utt = "";
    this._hm = [false, false];         // this turn, the one before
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

  // Its first sentence is being made into sound: that takes a moment anyway, and the breath
  // ends when it is there. People take one before about half of their answers, mostly the
  // longer ones (Torreira et al. 2015).
  answerSoon() {
    if (this.off || this._node || this._random() < 0.5 || this._warmSince == null) return;
    const now = this._now(), last = this.played[this.played.length - 1];
    if (last && now - last.at < LS_ANY_GAP_MS) return;
    if (this.played.filter(p => now - p.at < 60000).length >= LS_PER_MINUTE) return;
    this._play("breath");
  }

  // The words so far in a stream (``s``: {id, t0}). Returns them without her hums.
  words(m, s) {
    const all = Array.isArray(m.words) ? m.words : [];
    const w = this._window;
    if (w && s.t0 < w.to && s.t0 + (m.audio_ms || 0) > w.from) this._in.add(s.id);
    const hers = all.map(w => this._isHers(w[0], s.t0 + w[1] * 1000, s.t0 + w[2] * 1000));
    if (hers.includes(true)) {
      if (isOh(all[0][0]) && hers[0]) this._ohs.add(s.id);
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
    const oh = this._ohs.delete(id);
    if (!this._in.delete(id)) return text;
    const ws = String(text || "").split(/\s+/);
    if (oh && ws.length > 1 && isOh(ws[0])) return ws.slice(1).filter(w => !isHum(w)).join(" ");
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
    const voice = vad.inSpeech && !vad.silenceMs, still = db < (vad.floor == null ? -60 : vad.floor) + LS_STILL_DB;
    if (voice && !sounding) this._speechMs += frameMs;
    if ((voice || !still) && !sounding) this._voiceAt = now;
    const open = !!tm.words && !!u && u.status === "open" && u.clips.some(c => c.lastWord != null)
      && !tm.tentative && !tm.over && tm.alice.state === "idle";
    // Without the word stream (its socket died) nothing would keep an echo out of his words: silence.
    const over = !!tm.words && tm.alice.state === "thinking" && !(u && u.clips.some(c => c.lastWord != null)) && !tm.tentative;
    if (open && u.id !== this._utt) {
      this._utt = u.id;
      this._speechMs = Math.min(this._speechMs, 1000);
      this._words0 = 0;
    }
    const turn = open ? "open" : over ? "over" : "";
    if (turn === "over" && this._turn !== "over") { this._overAt = now; this._hm = [false, this._hm[0]]; }
    this._turn = turn;
    const h = this._heard, late = this._late(), sent = over && tm.turns && tm.turns[tm.alice.turn];
    const d = this._decide({now, off: this.off, warmSince: this._warmSince, played: this.played, sadAt: this._sadAt,
      talking: talking || !!this._node, noisy, muted, turn, overAt: this._overAt, hmLast: this._hm[0] || this._hm[1],
      said: sent ? sent.text : "", text: h ? h.text : "", complete: !!h && this._voiceAt != null && h.to >= this._voiceAt + 60,
      pauseMs: this._voiceAt == null ? 0 : now - this._voiceAt + late, speechMs: this._speechMs,
      words: h ? h.n - this._words0 : 0});
    this.why = d.why || "";
    if (d.kind && (this._play(d.kind) || (d.kind === "oh" && this._play("hm")))) {   // no "oh" to play: as ever
      this._speechMs = 0;
      this._words0 = h ? h.n : 0;
      if (over) this._hm[0] = true;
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

  _play(kind) {
    const c = this._context();
    const last = [...this.played].reverse().find(p => p.kind === kind);
    const pick = this._sounds.filter(s => s.kind === kind && this._buffers.has(s.id) && !(last && last.id === s.id));
    if (!c || c.state !== "running" || !pick.length) return false;
    const s = pick[Math.floor(this._random() * pick.length) % pick.length];
    const src = c.createBufferSource(), gain = c.createGain(), now = this._now();
    src.buffer = this._buffers.get(s.id);
    src.connect(gain);
    gain.connect(c.destination);
    const node = this._node = {src, gain};
    src.onended = () => { if (this._node === node) this._node = null; };
    src.start();
    if (kind !== "breath") {
      const end = now + s.ms + this._late();
      this._window = {from: now, end, to: end + LS_TAIL_MS};
      this._levels = [];
    }
    this.played.push({at: now, kind, id: s.id});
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
