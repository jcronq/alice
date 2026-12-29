# Listening sounds

In conversation mode Alice says nothing until she has an answer. With this switched on she makes
the small sounds of somebody listening: a quiet "mm-hm" or "mm" in a pause inside a thought, and
sometimes a "hm" or a breath before she answers. An experiment, off for everybody by default.

```bash
apps/alice-console/scripts/listening-sounds.sh aimax1                    # for whom is it on?
apps/alice-console/scripts/listening-sounds.sh aimax1 on jason           # for him, in his own console
apps/alice-console/scripts/listening-sounds.sh aimax1 without mm-2 hm-3  # never these
apps/alice-console/scripts/listening-sounds.sh aimax1 off
```

It counts from the next conversation, without a restart. It is `"listening_sounds"` in the
console's `voice.json`. The sounds exist in one voice (af_heart) and the rules read English, so
with another voice or language there are none; the script says so.

| | |
|---|---|
| `web_components/alice_chat/src/listening-sounds.js` | when, and why not; plays them; loaded only where it is on |
| `apps/alice-console/backend/listening.py` | for whom, and the files |
| `apps/alice-console/assets/listening/` | 14 short files, made once by `scripts/make_listening_sounds.py` |
| `apps/alice-console/scripts/listening_replay.mjs` | measures it on recorded speech |

## When she makes one

While he talks, all of this has to be true: the pause has lasted half a second and the room is
still; he has been talking for 4 seconds and 8 words; the recogniser has caught up with him, and
the last word is one hardly any sentence ends on ("and", "because", "I", "the", "is"). At most
one in 15 seconds and four sounds a minute, never the same file twice running.

After his message has gone out: a "hm" if there is no answer 0.6 seconds later, not twice in a
row. When her answer is being made into sound, half of the time a breath. Nothing waits for
either; the breath fades as soon as the answer is there.

Never: before voice ID is sure it is the person it is on for; once anybody else is heard, for the
rest of that conversation (after an unrecognised voice, until it is sure again); before she has
said something in this conversation, because the echo canceller must have heard her; while a
clip without words shows that the room is noisy.

Only the browser's conversation mode has the sounds: the console hands them out for the modes
named in `MODES` (`listening.py`) and for nothing else. Signal calls, private or not, text
conversations, table and fireside mode have none, nor would a mode added later. Nor does
conversation mode while it has to do without the word stream, because the guard against the echo
needs it.

## "Mm-hm" can sound like yes

Word lists decide, on what he has said so far in this message. Plain telling gets an "mm-hm". A
question, a request, money, deleting, driving, medicine, or a judgement ("she never…", "his
fault") gets at most a level "mm". Something sad gets nothing, and for ten minutes no hum at all,
only the breath before an answer. Lists miss things: "I've had it with him" passes as plain.

## What can't go wrong, by construction

- The module gets the turn's state to read, and has no way to send the turn machine an event. The
  sounds don't use the player her answers come from.
- The microphone's sound is passed on unchanged. A first version silenced soft sound while she
  hummed, and lost 78 of 9,540 words of the test speech, without any echo.
- Instead a word the recogniser writes down while she hums is left out if it is a hum, or if it
  began with her sound and stayed far below his voice. If that happens twice, there are no more
  sounds in that conversation. A hum of his own at that very moment goes the same way.
- No row in the chat, no text, no memory, no metric.

## Measured

Real speech from the AMI meetings (CC BY 4.0) through the real voice detection, turn machine,
recogniser and this module, on a virtual clock (`listening_replay.mjs`). Rules and guards were
chosen on 329 turns; the placing below is from 154 others (50 minutes, 28 speakers). The guard
against the echo was refined once more on these 154, so for it they are not unseen.

| in 50 min of long turns | these rules | a hum in every pause of 0.4 s (first 25 min) |
|---|---|---|
| hums | 21, one in 2.4 min | 167, 6.8 a minute |
| began while he was speaking | 1 (5 %) | 21 (13 %) |
| touched his speech at some point | 6 (29 %) | 80 (48 %) |
| came at what was the end of his turn | 2 (10 %) | 24 (14 %) |

Both of those two were unfinished sentences ("…that can be in the") that he never went on with.
Of 138 "hm" after a message, 11 met him speaking again, in meetings where others answer.

Against the same turns without sounds, earbuds (no echo), 154 turns: every message word for word
the same, sent at the same moment, no interruption more or fewer.

With an echo in the microphone, 78 turns, 3,282 words. Her speech is taken to come back at about
-50 dBFS after the browser's echo cancelling, so a hum at -60.

| echo of a hum | turns with another transcript | turns whose end moved | hums of hers in his text | interruptions |
|---|---|---|---|---|
| -60 dBFS | 5 | 4 | 0 | 0 |
| -50 dBFS | 7 | 1 | 0 | +2 |
| -40 dBFS | 6 | 5 | 0 | -1 |
| no sounds, but an inaudible hiss (-70 dBFS) | 41 | 18 | - | -2 |

The last row is the yardstick: the recogniser changes its mind about unclear words for next to
nothing, more often than for her hums. The interruptions are his own words over her answers.

Not measured: a real iPhone, real AirPods, a real loudspeaker in a real room, his voice.

## What people do

- One listener makes one about every 14 seconds; 56 % fall into a pause, on average 0.7 s long
  ([Truong, Poppe and Heylen 2010](https://www.isca-archive.org/interspeech_2010/truong10_interspeech.pdf),
  Dutch; their rule: a pause of 400 ms after 1 s of speech).
- Nearly all are shorter than a second, most shorter than half of one
  ([Edlund et al. 2010](https://www.cs.columbia.edu/speech/PaperFiles/2010/edlund_fonetik2010.pdf)),
  and they are quiet. No source gave a figure for how quiet; 10 dB under her speech is our guess.
- They come about 0.7 s after a stretch of low pitch
  ([Ward](https://www.cs.utep.edu/nigel/bc)). Pitch isn't used here.
- 53 % of answers begin with a breath, longer answers more often
  ([Torreira, Bögels and Levinson 2015](https://www.frontiersin.org/articles/10.3389/fpsyg.2015.00284/full)).
- Our own count in the [AMI meetings](https://groups.inf.ed.ac.uk/ami/corpus/) (CC BY 4.0), 12,553
  hums: half are 0.35 s or shorter; of those in a pause, 75 % follow a finished sentence. That is
  the natural place, and the one place where nobody can know yet whether he has finished.

## Tests

`pytest -q web_components/alice_chat/tests/test_listening_sounds.py tests/test_alice_console_listening.py`;
in a browser with a fake microphone: `apps/alice-console/scripts/verify_listening_sounds.py`.
