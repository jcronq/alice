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
const TOLD = "On Saturday we packed the car after breakfast. It was a warm day and there was hardly anybody on the road, "
  + "so we drove up to the lake with the kids and the dog, and";
// Everything as it has to be for a sound: he pauses inside a story.
const V = {{now: 100000, off: "", warmSince: 0, played: [], sadAt: null, talking: false, noisy: false, muted: false,
  open: true, text: TOLD, complete: true, pauseMs: 800, speechMs: 6000, words: 35}};
const say = (x) => {{ const d = L.lsDecide({{...V, ...x}}); return d.make ? "sound" : "- " + d.why; }};

let clock = 0;
const plays = [], stops = [];
const context = {{state: "running", outputLatency: 0.05, get currentTime() {{ return clock / 1000; }}, destination: {{}},
  createGain: () => ({{gain: {{setTargetAtTime: () => stops.push(clock)}}, connect() {{}}}}),
  createBufferSource: () => ({{connect() {{}}, stop() {{}}, start() {{
    plays.push({{at: clock, ...this.buffer}}); setTimeout(() => this.onended()); }}}})}};
const FILES = ["mm-hm", "mm"].flatMap(kind => [1, 2, 3].map(i => ({{id: `${{kind}}-${{i}}`, kind, ms: 400, url: `${{kind}}-${{i}}`}})));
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
    assert node("out(say({}));") == "sound"


@pytest.mark.parametrize("change", [
    "off: 'another voice'", "talking: true", "noisy: true", "muted: true", "warmSince: null", "warmSince: 99000",
    "open: false", "pauseMs: 600", "pauseMs: 1200", "speechMs: 4900", "words: 29", "complete: false",
    "played: [{at: 41000, kind: 'mm'}]", "sadAt: 50000",
])
def test_in_doubt_nothing(change):
    assert node(f"out(say({{{change}}}));").startswith("- ")


@pytest.mark.parametrize("text", [
    "Can you hear me?", "Turn on the light.", "I think that was his fault.", "we drove up to the lake with the kids",
    "at the end of the day,", "it was a really long day so", "that was it or", "I told him that", "",
    "can you turn it on", "I was wondering what's going on", "she is moving in", "yes I would",
    "so that is what I was fussing about", "after lunch we finally logged in", "We drove up to the lake with the kids.",
    "we had a remote with all the", "and then I went to",
])
def test_not_where_he_may_be_finished(text):
    assert node(f"out(say({{text: {json.dumps(text)}}}));") == "- may be finished"


@pytest.mark.parametrize("text,what", [
    ("I went to the shop and got the paint, and", "sound"),
    ("we drove for nine hours and it rained and it was fun because", "sound"),
    ("can you delete the old backups on the server, and", "- could mean yes"),
    ("I want you to send Mike the whole amount, and", "- could mean yes"),
    ("she never listens to me, and", "- could mean yes"),
    ("I think it is his own fault, because", "- could mean yes"),
    ("Should I tell you? So we went to the shop on the corner in the rain and got the last can of blue paint, and", "sound"),
    ("my father died last week, and", "- sad"),
    ("My father died last week. So we went to the shop on the corner in the rain and got the last can of blue paint, and", "- sad"),
    ("I am so scared of the surgery, and", "- sad"),
    ("I can’t do this any more, and", "- sad"),
])
def test_only_where_it_fits_what_he_has_just_said(text, what):
    """No yes to a risk or a judgement, nothing to grief."""
    assert node(f"out(say({{text: {json.dumps(text)}}}));") == what


def test_after_something_sad_nothing_for_a_while():
    assert node("out([say({sadAt: 50000}), say({now: 1e6, sadAt: 50000})]);") == ["- sad", "sound"]


def test_one_in_a_pause_never_the_same_twice_and_few_a_minute():
    r = node("""
      const s = await listener();
      for (let i = 0; i < 100; i++) { told(s, TOLD, 6000, 1000, talks("u" + i)); await new Promise(r => setTimeout(r)); }
      out({ids: plays.map(p => p.id), at: plays.map(p => p.at)});""")
    assert 9 <= len(r["ids"]) <= 12
    assert all(a != b for a, b in zip(r["ids"], r["ids"][1:]))
    gaps = [b - a for a, b in zip(r["at"], r["at"][1:])]
    assert min(gaps) >= 60000


def test_none_in_short_talk():
    """Ten minutes of short things he says, each ending on an "and"."""
    assert node("""
      const s = await listener();
      for (let i = 0; i < 100; i++) { told(s, "we went to the shop and it rained, and", 4000, 2000, talks("u" + i)); await new Promise(r => setTimeout(r)); }
      out(plays.length);""") == 0


def test_none_before_an_answer():
    """He has told something long, and she thinks: whatever it was, nothing."""
    assert node("""
      const s = await listener();
      told(s, TOLD, 6000, 400);
      const said = "We found the cat, she was in the attic.";
      const tm = {...T.tmInit({words: true}), alice: {state: "thinking", turn: 1}, turns: {1: {status: "inflight", text: said}}};
      for (let i = 0; i < 200; i++) { clock += 40; s.frame(tm, {...QUIET, inSpeech: false, silenceMs: 0}, frame(-60), 40); }
      out([plays.length, s.answerSoon === undefined]);""") == [0, True]


@pytest.mark.parametrize("n,apart", [(2, 2), (3, 2), (4, 3), (5, 3), (6, 4)])
def test_a_file_rests_before_it_comes_again(n, apart):
    """With n files: how many sounds later the same one may be back. And each has its turn."""
    ids = node(f"""
      const files = Array.from({{length: {n}}}, (_, i) => ({{id: "mm-" + i, kind: "mm", ms: 400, url: "mm-" + i}}));
      let a = 7; const random = () => (a = a * 16807 % 2147483647) / 2147483647;
      const s = await listener({{random, load: async (u) => files.find(f => f.url === u)}});
      s._sounds = files; s._buffers = new Map(files.map(f => [f.id, f]));
      for (let i = 0; i < 300; i++) {{ clock += 20000; s._play(); }}
      out(s.played.map(p => p.id));""")
    assert len(ids) == 300 and set(ids) == {f"mm-{i}" for i in range(n)}
    assert min(j - i for i in range(300) for j in range(i + 1, 300) if ids[i] == ids[j] and ids[i] not in ids[i + 1:j]) == apart


def test_a_kind_without_files_or_no_files_at_all():
    """The others are used; without any there is silence, and nothing is counted."""
    r = node("""
      const got = [];
      for (const files of [FILES.filter(f => f.kind === "mm"), []]) {
        const s = await listener(), n = plays.length;
        s._sounds = files;
        clock += 60000; told(s, TOLD);
        got.push(plays.slice(n).map(p => p.kind), s.played.length, s.off);
      }
      out(got);""")
    assert r == [["mm"], 1, "", [], 0, ""]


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


def test_it_is_cut_when_an_answer_begins():
    r = node("""
      const s = await listener();
      clock += 60000;
      s._play();
      clock += 120;
      s.answer();
      out({sounds: plays.length, stopped: stops[0] - plays[0].at});""")
    assert r == {"sounds": 1, "stopped": 120}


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


def test_a_pause_with_no_sound_in_it_at_all_is_one():
    """Noise removal, or a client that sends nothing: zeros, and a floor far below any room."""
    assert node("""
      const s = await listener(), f = s.frame.bind(s);
      s.frame = (tm, v, x, ms) => f(tm, v === QUIET ? {...v, floor: -180} : v, v === QUIET ? new Float32Array(1920) : x, ms);
      clock += 60000; told(s, TOLD);
      out(plays.length);""") == 1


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
      told(s, TOLD, 6000, 1000);
      const t = plays[plays.length - 1].at / 1000;
      const m = s.words({text: TOLD + " Mm-hmm. then", words: [["Saturday,", 1, 1.3], ["Mm-hmm.", t, t + 0.3], ["then", t + 0.3, t + 1.5]], stable: 2,
                         audio_ms: clock}, {id: "s1", t0: 0});
      const once = s.off;
      clock += 60000;
      await new Promise(r => setTimeout(r));
      told(s, TOLD, 6000, 1000, talks("u2"));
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
      out(plays.length);""")
    assert r == 1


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


def test_none_without_the_word_stream():
    """The socket died, clips go through /transcribe: no guard against an echo there."""
    r = node("""
      const got = [];
      for (const words of [true, false]) {
        const s = await listener(), n = plays.length;
        clock += 60000;
        told(s, TOLD, 6000, 1000, {...talks(), words});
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
    assert r == [0, 0, 6]
