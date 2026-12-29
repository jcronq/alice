"""listening-sounds.js: when a small sound comes, when it doesn't, and that nothing of it gets
back in through the microphone. Pure Node, a made-up clock and loudspeaker."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

PRELUDE = f"""
const L = await import({json.dumps((SRC / 'listening-sounds.js').as_uri())});
const T = await import({json.dumps((SRC / 'turn-machine.js').as_uri())});
const out = (x) => console.log(JSON.stringify(x));
const TOLD = "we drove up to the lake with the kids on Saturday, and";
// Everything as it has to be for a sound: he pauses inside a story.
const V = {{now: 100000, off: "", warmSince: 0, played: [], sadAt: null, talking: false, noisy: false, muted: false,
  turn: "open", overAt: 0, hmLast: false, text: TOLD, complete: true, pauseMs: 600, speechMs: 6000, words: 14}};
const say = (x) => {{ const d = L.lsDecide({{...V, ...x}}); return d.kind || "- " + d.why; }};

let clock = 0;
const plays = [], stops = [];
const context = {{state: "running", outputLatency: 0.05, get currentTime() {{ return clock / 1000; }}, destination: {{}},
  createGain: () => ({{gain: {{setTargetAtTime: () => stops.push(clock)}}, connect() {{}}}}),
  createBufferSource: () => ({{connect() {{}}, stop() {{}}, start() {{
    plays.push({{at: clock, ...this.buffer}}); setTimeout(() => this.onended()); }}}})}};
const FILES = ["mm-hm", "mm", "hm", "oh", "breath"].flatMap(kind => [1, 2, 3].map(i => ({{id: `${{kind}}-${{i}}`, kind, ms: 400, url: `${{kind}}-${{i}}`}})));
async function listener(opts = {{}}) {{
  const s = new L.ListeningSounds({{people: ["jason"], sounds: FILES}}, () => context,
    {{now: () => clock, random: () => 0.7, load: async (u) => FILES.find(f => f.url === u), ...opts}});
  await new Promise(r => setTimeout(r));
  s.who({{speaker: "jason", confidence: "high"}});
  s.answer();
  return s;
}}
// Conversation states as turn-machine.js has them.
const talks = (id = "u1") => ({{...T.tmInit({{words: true}}), utt: {{id, status: "open", clips: [{{lastWord: 1}}]}}}});
const thinks = (text = "") => ({{...T.tmInit({{words: true}}), alice: {{state: "thinking", turn: 1}}, turns: {{1: {{status: "inflight", text}}}}}});
// She thinks for 2 s about what he said.
async function waits(s, text) {{
  const n = plays.length;
  s.frame(talks("u" + clock), VOICE, frame(-24), 40);
  for (let i = 0; i < 50; i++) {{ clock += 40; s.frame(thinks(text), {{...QUIET, inSpeech: false, silenceMs: 0}}, frame(-60), 40); }}
  await new Promise(r => setTimeout(r));
  return plays.slice(n).map(p => p.kind).join(" ");
}}
const VOICE = {{inSpeech: true, silenceMs: 0, floor: -62, ref: -20}}, QUIET = {{...VOICE, silenceMs: 300}};
const frame = (db) => new Float32Array(1920).fill(10 ** (db / 20));
// He speaks for ``ms`` and pauses; the words reach up to the pause. Then 40 ms steps until ``till``.
function told(s, text, ms = 6000, till = 1000, tm = talks()) {{
  for (let t = 0; t < ms; t += 40) {{ clock += 40; s.frame(tm, VOICE, frame(-24), 40); }}
  const words = text.split(" ").map((w, i) => [w, i * 0.1, i * 0.1 + 0.1]);
  const at = clock;
  for (let t = 0; t < till; t += 40) {{
    clock += 40;
    if (t === 200) s.words({{text, words, stable: words.length, audio_ms: clock}}, {{id: "s1", t0: 0}});
    s.frame(tm, QUIET, frame(-60), 40);
  }}
  return at;
}}
"""


def node(js: str):
    r = subprocess.run(["node", "--input-type=module", "-e", PRELUDE + js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_a_pause_inside_a_story_gets_one():
    assert node("out(say({}));") == "mm-hm"


@pytest.mark.parametrize("change", [
    "off: 'another voice'", "talking: true", "noisy: true", "muted: true", "warmSince: null", "warmSince: 99000",
    "turn: ''", "pauseMs: 400", "pauseMs: 1200", "speechMs: 1400", "words: 3", "complete: false",
    "played: [{at: 91000, kind: 'mm'}]",
    "played: [45000, 55000, 65000, 75000].map(at => ({at, kind: 'mm'}))",
])
def test_in_doubt_nothing(change):
    assert node(f"out(say({{{change}}}));").startswith("- ")


@pytest.mark.parametrize("text", [
    "Can you hear me?", "Turn on the light.", "I think that was his fault.", "we drove up to the lake with the kids",
    "at the end of the day,", "it was a really long day so", "that was it or", "I told him that", "",
    "can you turn it on", "I was wondering what's going on", "she is moving in", "yes I would",
    "so that is what I was fussing about", "after lunch we finally logged in",
])
def test_not_where_he_may_be_finished(text):
    assert node(f"out(say({{text: {json.dumps(text)}}}));") == "- may be finished"


def test_after_a_whole_sentence_only_an_mm():
    """He may go on or not. If that was all, the "mm" was the sound before her answer: no "hm" as well."""
    assert node("""const whole = "We drove up to the lake with the kids on Saturday.";
        const over = {turn: 'over', overAt: 99300, pauseMs: 1400};
        out([say({text: whole}), say({text: "We buried my father on Saturday."}), say(over),
             say({...over, played: [{at: 97500, kind: 'mm'}]}), say({...over, played: [{at: 95000, kind: 'mm'}]})]);""") \
        == ["mm", "- sad", "hm", "- just made one", "hm"]


@pytest.mark.parametrize("text,kind", [
    ("I went to the shop and got the paint, and", "mm-hm"),
    ("we drove for nine hours and in the end it was", "mm-hm"),
    ("can you delete the old backups on the server, and", "mm"),
    ("I want you to send Mike the whole amount, and", "mm"),
    ("she never listens to me, and", "mm"),
    ("we had lunch and I was fussing about", "mm-hm"), ("then the neighbour told us that he's", "mm-hm"),
    ("so I drove there with every", "mm-hm"),
    ("I think it is his own fault, because", "mm"),
    ("my father died last week, and", "- sad"),
    ("I am so scared of the surgery, and", "- sad"),
    ("I can’t do this any more, and", "- sad"),
])
def test_no_yes_to_a_risk_a_judgement_or_grief(text, kind):
    assert node(f"out(say({{text: {json.dumps(text)}}}));") == kind


def test_short_talk_gets_one_too():
    """1.5 s of speech and four words are enough, and what came before her last answer doesn't count as a hum."""
    assert node("""out([say({text: "and I was fussing with", speechMs: 1600, words: 5}), say({played: [{at: 89000, kind: 'mm'}]}),
                say({played: [{at: 95000, kind: 'hm'}, {at: 97000, kind: 'breath'}]}),
                say({played: [50000, 60000, 70000, 80000].map(at => ({at, kind: 'hm'}))}),
                say({turn: 'over', overAt: 99000, pauseMs: 3500, played: [50000, 60000, 70000, 80000].map(at => ({at, kind: 'mm'}))})]);""") \
        == ["mm-hm", "mm-hm", "mm-hm", "mm-hm", "- enough for this minute"]


def test_after_something_sad_only_the_breath_for_a_while():
    assert node("out([say({sadAt: 50000}), say({sadAt: 50000, turn: 'over', overAt: 99000}),"
                " say({now: 1e6, sadAt: 50000})]);") == ["- sad", "- sad", "mm-hm"]


def test_hm_only_while_she_thinks_and_not_every_time():
    assert node("out([say({turn: 'over', overAt: 99000, pauseMs: 3500}), say({turn: 'over', overAt: 99000, pauseMs: 100}),"
                " say({turn: 'over', overAt: 99900, pauseMs: 3000}), say({turn: 'over', overAt: 90000, pauseMs: 9000}),"
                " say({turn: 'over', overAt: 99000, pauseMs: 3500, hmLast: true})]);") \
        == ["hm", "- thinking", "- thinking", "- thinking", "- thinking"]


def test_one_in_a_pause_never_the_same_twice_and_few_a_minute():
    r = node("""
      const s = await listener();
      for (let i = 0; i < 30; i++) { told(s, TOLD, 6000, 1000, talks("u" + i)); await new Promise(r => setTimeout(r)); }
      out({ids: plays.map(p => p.id), at: plays.map(p => p.at)});""")
    assert len(r["ids"]) > 5 and {i[:5] for i in r["ids"]} == {"mm-hm"}
    assert all(a != b for a, b in zip(r["ids"], r["ids"][1:]))
    gaps = [b - a for a, b in zip(r["at"], r["at"][1:])]
    assert min(gaps) >= 10000


def test_silent_until_he_is_probably_known_and_after_anybody_else():
    r = node("""
      const got = [];
      const run = async (whos) => {
        const s = await listener();
        s.off = "nobody recognised yet";
        for (const w of whos) s.who(w);
        const n = plays.length;
        clock += 60000; told(s, TOLD);
        got.push(plays.length - n);
      };
      const J = {speaker: "jason", confidence: "high"}, low = {speaker: "jason", confidence: "low"};
      await run([]); await run([low]); await run([J]); await run([J, {speaker: "short", confidence: "none"}]);
      await run([J, {speaker: "unknown", confidence: "none"}]); await run([J, {speaker: "unknown", confidence: "none"}, J]);
      await run([J, {speaker: "katie", confidence: "low"}, J]); await run([J, {speaker: "multiple", confidence: "high"}, J]);
      const unknown = {speaker: "unknown", confidence: "none"};
      await run([low, unknown]); await run([unknown, low]); await run([low, unknown, low]); await run([low, {speaker: "katie", confidence: "low"}, J]);
      await run([{speaker: "short", confidence: "none"}, low]);
      out(got);""")
    assert r == [0, 1, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 1]


def test_breath_is_cut_when_the_answer_is_there_and_nobody_waits_for_it():
    r = node("""
      const s = await listener();
      clock += 60000;
      const ret = s.answerSoon();
      clock += 120;
      s.answer();
      out({ids: plays.map(p => p.kind), stopped: stops[0] - plays[0].at, ret: ret === undefined});""")
    assert r == {"ids": ["breath"], "stopped": 120, "ret": True}


def test_a_sound_in_the_pause_that_is_no_voice_yet_is_no_pause():
    """He goes on softly, or a chair creaks: the voice detection says silence, but it isn't still."""
    r = node("""
      const s = await listener();
      clock += 60000; const n = plays.length;
      const f = s.frame.bind(s);
      s.frame = (tm, v, x, ms) => f(tm, v, v === QUIET ? frame(-45) : x, ms);
      told(s, TOLD);
      out(plays.length - n);""")
    assert r == 0


# While her hum sounds (begins at 0 here, 0.4 s): what the recogniser wrote, how loud it was at
# the microphone, and whether it is taken for his.
@pytest.mark.parametrize("word,at,until,db,his", [
    ("Mm-hmm.", 0.05, 0.4, -45, False), ("Mhm", 0.05, 0.4, -24, False), ("From", 0.05, 0.4, -45, False),
    ("then", 0.1, 0.4, -24, True), ("then", 0.1, 0.4, -36, True), ("yesterday", 0.3, 1.2, -45, True), ("two", 0.35, 0.6, -45, True),
    ("Saturday,", -0.6, 0.05, -45, True), ("Mm-hmm.", 3.0, 3.4, -45, True),
])
def test_whose_word_was_that(word, at, until, db, his):
    r = node(f"""
      const s = await listener();
      clock += 60000;
      const tm = talks();
      told(s, TOLD, 6000, 520);
      while (!s.played.length) {{ clock += 40; s.frame(tm, QUIET, frame(-60), 40); }}
      const t = s.played[0].at / 1000;
      for (let i = 0; i < 90; i++) {{ clock += 40; s.frame(tm, QUIET, frame({db}), 40); }}
      const m = s.words({{text: "we {word}", words: [["we", 1, 1.2], ["{word}", t + {at}, t + {until}]], stable: 2, audio_ms: clock}}, {{id: "s1", t0: 0}});
      out({{text: m.text, stable: m.stable, off: s.off}});""")
    assert r == ({"text": f"we {word}", "stable": 2, "off": ""} if his else {"text": "we", "stable": 1, "off": ""})


def test_a_hum_written_down_all_the_same_is_taken_out_and_the_second_ends_them():
    r = node("""
      const s = await listener();
      clock += 60000;
      told(s, TOLD, 6000, 560);
      const t = plays[plays.length - 1].at / 1000;
      const m = s.words({text: TOLD + " Mm-hmm. then", words: [["Saturday,", 1, 1.3], ["Mm-hmm.", t, t + 0.3], ["then", t + 0.3, t + 1.5]], stable: 2,
                         audio_ms: clock}, {id: "s1", t0: 0});
      const once = s.off;
      clock += 20000;
      await new Promise(r => setTimeout(r));
      told(s, TOLD, 6000, 600, talks("u2"));
      const t2 = plays[plays.length - 1].at / 1000;
      for (let i = 0; i < 2; i++) s.words({text: "Mhm", words: [["Mhm", t2, t2 + 0.3]], stable: 1, audio_ms: clock}, {id: "s1", t0: 0});
      out({text: m.text, stable: m.stable, once, off: s.off, hums: t2 > t, final: s.final("We drove up. Mm-hmm. And then we swam.", "s1"),
           other: s.final("Mm-hmm. That's what he said.", "s2")});""")
    assert r == {"text": "Saturday, then", "stable": 1, "once": "", "off": "echo", "hums": True, "final": "We drove up. And then we swam.",
                 "other": "Mm-hmm. That's what he said."}


def test_it_only_reads_the_turn():
    """Frozen states: the module may not write to them, and has nothing to send events with."""
    r = node("""
      const deep = (x) => { if (x && typeof x === "object") { Object.values(x).forEach(deep); Object.freeze(x); } return x; };
      const s = await listener();
      clock += 60000;
      told(s, TOLD, 6000, 1000, deep(talks()));
      await new Promise(r => setTimeout(r, 5));
      for (let i = 0; i < 40; i++) { clock += 40; s.frame(deep(thinks()), deep({inSpeech: false, silenceMs: 0, floor: -62, ref: -20}), frame(-60), 40); }
      out(plays.map(p => p.kind));""")
    assert r == ["mm-hm", "hm"]


def test_no_sound_over_a_noisy_room_while_she_talks_or_from_a_sleeping_loudspeaker():
    r = node("""
      const got = [];
      for (const o of [{noisy: true}, {talking: true}, {muted: true}]) {
        const s = await listener(), f = s.frame.bind(s), n = plays.length;
        s.frame = (tm, v, x, ms) => f(tm, v, x, ms, o);
        clock += 60000; told(s, TOLD); got.push(plays.length - n);
      }
      context.state = "suspended";
      const s = await listener(), n = plays.length;
      clock += 60000; told(s, TOLD); got.push(plays.length - n);
      out(got);""")
    assert r == [0, 0, 0, 0]


def test_no_hm_without_the_word_stream():
    """The socket died, clips go through /transcribe: no guard against an echo there."""
    r = node("""
      const got = [];
      for (const words of [true, false]) {
        const s = await listener(), n = plays.length;
        clock += 60000;
        const tm = {...thinks(), words};
        s.frame(tm, VOICE, frame(-24), 40);
        for (let i = 0; i < 40; i++) { clock += 40; s.frame(tm, {...QUIET, inSpeech: false, silenceMs: 0}, frame(-60), 40); }
        got.push(plays.length - n);
        await new Promise(r => setTimeout(r));
      }
      out(got);""")
    assert r == [1, 0]


def test_files_are_loaded_once_the_microphone_is_there():
    r = node("""
      let ctx = null, n = 0;
      const s = new L.ListeningSounds({people: ["jason"], sounds: FILES}, () => ctx, {now: () => clock, load: async () => { n += 1; return {}; }});
      const before = n;
      s.frame(talks(), QUIET, frame(-60), 40);
      const still = n;
      ctx = context;
      for (let i = 0; i < 3; i++) s.frame(talks(), QUIET, frame(-60), 40);
      out([before, still, n]);""")
    assert r == [0, 0, 15]


# ── "oh" ──

NEWS = "We found the cat, she was in the attic."
SAID = [line.split("\t") for line in (Path(__file__).parent / "listening_oh.tsv").read_text().splitlines() if line[0] != "#"]


def test_oh_for_good_news_and_for_nothing_else():
    """The labelled messages: made up and labelled by whoever wrote the rule."""
    r = node(f"out({json.dumps([s[3] for s in SAID])}.map(L.lsGoodNews));")
    assert [s[3] for s, oh in zip(SAID, r) if oh and s[1] != "oh"] == []
    assert sum(r) >= 55


@pytest.mark.parametrize("before,after", [
    ("", " It has termites."), ("", " Put the kettle on."), ("", " What now"), ("", " But I'm not sure."),
    ("My father died. ", ""), ("As I told you, ", ""), ("I dreamed that ", ""), ("Did you know that ", ""), ("I hope ", ""),
    ("So we were at the bank all day, and it was hot, and there was a man with a parrot, and he sang to us, and in the end, ", ""),
])
def test_what_is_said_around_the_news_can_spoil_it(before, after):
    assert node(f"out([L.lsGoodNews('We got the house.'), L.lsGoodNews({json.dumps(before + 'we got the house.' + after)})]);") == [True, False]


def test_oh_only_where_a_hm_would_come_and_once_in_five_minutes():
    over = "turn: 'over', overAt: 99000, pauseMs: 3500, said: NEWS"
    r = node(f"""const NEWS = {json.dumps(NEWS)};
      out([say({{{over}}}), say({{{over}, said: 'we are out of milk'}}), say({{{over}, said: undefined}}), say({{{over}, hmLast: true}}),
           say({{{over}, sadAt: 50000}}), say({{{over}, talking: true}}), say({{{over}, overAt: 99900}}), say({{said: NEWS}}),
           say({{{over}, now: 400000, overAt: 399000, played: [{{at: 101000, kind: 'oh'}}]}}),
           say({{{over}, now: 400000, overAt: 399000, played: [{{at: 99000, kind: 'oh'}}]}})]);""")
    assert r == ["oh", "hm", "hm", "- thinking", "- sad", "- not now", "- thinking", "mm-hm", "hm", "oh"]


def test_with_oh_or_without_the_other_sounds_come_when_they_did():
    r = node(f"""const got = [];
      for (const files of [FILES, FILES.filter(f => f.kind !== "oh")]) {{
        clock += 600000;
        const s = await listener({{}}), t0 = clock, n = plays.length;
        s._sounds = files; s._buffers = new Map(files.map(f => [f.id, f]));
        const heard = [];
        for (const said of [{json.dumps(NEWS)}, "we are out of milk", {json.dumps(NEWS)}, "I got the job.", "it rained"]) {{ clock += 20000; heard.push(await waits(s, said)); }}
        got.push([heard, plays.slice(n).map(p => p.at - t0)]);
      }}
      out(got);""")
    assert r[0][0] == ["oh", "", "hm", "", "hm"] and r[1][0] == ["hm", "", "hm", "", "hm"]
    assert r[0][1] == r[1][1]


@pytest.mark.parametrize("db,his", [(-45, False), (-24, True)])
def test_her_oh_stays_out_of_his_words_and_his_own_stays_in(db, his):
    r = node(f"""
      const s = await listener();
      clock += 60000;
      await waits(s, "we are out of milk"); await waits(s, "it rained");
      clock += 20000;
      const from = clock;
      for (let i = 0; i < 50 && !(s.played.at(-1).kind === "oh"); i++) {{
        if (!i) s.frame(talks("n"), VOICE, frame(-24), 40);
        clock += 40; s.frame(thinks({json.dumps(NEWS)}), {{...QUIET, inSpeech: false, silenceMs: 0}}, frame(-60), 40);
      }}
      const t = s.played.at(-1).at / 1000;
      for (let i = 0; i < 40; i++) {{ clock += 40; s.frame(thinks(), QUIET, frame({db}), 40); }}
      const m = s.words({{text: "Oh. and she", words: [["Oh.", t + 0.1, t + 0.4], ["and", t + 0.9, t + 1], ["she", t + 1, t + 1.2]], stable: 3,
                         audio_ms: clock}}, {{id: "s9", t0: 0}});
      out([s.played.at(-1).kind, m.text, s.final("Oh. And she had kittens.", "s9"), s.final("Oh. And she had kittens.", "s10")]);""")
    assert r == ["oh", "Oh. and she" if his else "and she", "Oh. And she had kittens." if his else "And she had kittens.", "Oh. And she had kittens."]
