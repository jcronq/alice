# Listening sounds

In conversation mode Alice says nothing until she has an answer. With this switched on she makes
the small sounds of somebody listening: a quiet "mm-hm" or "mm" in a pause inside a thought, and
sometimes a "hm" or a breath before she answers, or an "oh" for good news. An experiment, off for
everybody by default.

```bash
apps/alice-console/scripts/listening-sounds.sh aimax1                    # for whom is it on?
apps/alice-console/scripts/listening-sounds.sh aimax1 on jason           # for him, in his own console
apps/alice-console/scripts/listening-sounds.sh aimax1 without mm-2 hm-3  # never these
apps/alice-console/scripts/listening-sounds.sh aimax1 without oh-{1..3} oh-{8..11}   # no "oh"; a "hm" as before
apps/alice-console/scripts/listening-sounds.sh aimax1 off
```

It counts from the next conversation, without a restart. It is `"listening_sounds"` in the
console's `voice.json`. The sounds exist in one voice (af_heart) and the rules read English, so
with another voice or language there are none; the script says so.

| | |
|---|---|
| `web_components/alice_chat/src/listening-sounds.js` | when, and why not; plays them; loaded only where it is on |
| `apps/alice-console/backend/listening.py` | for whom, and the files |
| `apps/alice-console/assets/listening/` | 48 short files, made once by `scripts/make_listening_sounds.py`; `sources.json` names the recording behind each |
| `apps/alice-console/scripts/listening_replay.mjs` | measures it on recorded speech |

## When she makes one

While he talks, all of this has to be true: the pause has lasted half a second and the room is
still; he has been talking for 1.5 seconds and 4 words; the recogniser has caught up with him, and
the last word is one hardly any sentence ends on ("and", "because", "I", "the", "is", "we've"), or
"on", "about" and the like after a verb such as "reading". After a whole sentence of plain telling
there is an "mm", never an "mm-hm": he may be done or not, and an "mm" is right either way. If he
was done, no "hm" comes on top of it. At most one in 10 seconds and four a
minute, never the same file twice running. A "hm" or a breath before her last answer doesn't
count against them.

After his message has gone out: a "hm" if there is no answer 0.6 seconds later, not twice in a
row. When her answer is being made into sound, half of the time a breath. Neither if there were
four sounds of any kind in the last minute. Nothing waits for either; the breath fades as soon
as the answer is there.

Never: before voice ID has named the person it is on for (at the start "probably" is enough, it is
his own console; voice ID speaks when a message ends, so there are none in the first one); once
anybody else is heard, for the rest of that conversation (after an unrecognised voice, until it is
sure of him); before she has said something in this conversation, because the echo canceller must
have heard her; while a clip without words shows that the room is noisy.

Conversation mode has them, in the browser and by [the engine on the server](conversation.md), which runs
this same file (`calls/turn_driver.mjs`) and puts the sound into what the client plays. Their own Signal calls
have them too, private or not; calls with other people don't. How a phone's
echo cancelling takes the sounds hasn't been measured. Text conversations, table and fireside mode have none, nor
would a mode added later. Nor does
conversation mode while it has to do without the word stream, because the guard against the echo
needs it.

## "Oh" for good news

"We found the cat, she was in the attic" gets an "oh" where a "hm" would have come: same moment,
same limits, so nothing else comes sooner or later for it. At most one in five minutes. At the
wrong moment it says she wasn't listening, or is pleased about something bad, so in doubt it
stays a "hm". `lsGoodNews` looks at the whole message that went out, at most 30 words, and wants
all of this:

- One clause is news on a short list: a pet found (and where), a ring found, a job, a raise, an
  exam, a house, an engagement, a wedding, a baby, a child's first step or word, something won, a
  marathon, a book out, somebody he ran into, a rainbow. Where it could be good news for the wrong
  person ("he got the job"), it has to be him or somebody he calls "my" or "our".
- Before it every clause begins as telling does. Requests and questions begin otherwise. After it
  come at most a few harmless things ("it's a girl", "I'm so happy"): "we got the house, it has
  termites" gets none.
- No word in it casts a doubt: anything sad or careful (below), "but", "not", "again", "I told
  you", "years ago", "hope", "dreamed", doctors, money trouble and more. So news he says she
  already has gets none. Whether she knows it from elsewhere isn't looked at.

**Why no model.** The one local chat model the console reaches has two places, shared with Alice's
thinking and others. A place holds a long conversation that can take minutes to read again, and a
short question can push it out, or wait seconds for a place. One short check took 1.5 s with
nobody in the way; the "hm" is due after 0.6 s and pointless after 2.5 s. So this was decided from how
the model is shared (`apps/alice-llm-proxy/README.md`); the two were not compared on the messages.

**Measured** on made-up messages (`tests/listening_oh.tsv` in `web_components/alice_chat`), written
and labelled by the author of the rule, so they show what he thought of and no more:

| | messages | "oh" | wrong | good or surprising news missed |
|---|---|---|---|---|
| first rule, on the half it had not seen | 153 | 16 | 0 | 26 of 42 |
| stricter rule, on a fresh set it had not seen | 122 | 25 | 2 | 13 of 36 |
| the rule now, on that half | 153 | 10 | 0 | 32 of 42 |
| the rule now, on the fresh set | 122 | 23 | 0 | 13 of 36 |

The two wrong ones were "I found my glasses." and "I found my keys, they were in the door all
night." Keys and glasses came off the list then, so the last two rows are not unseen. Before that,
49 mean cases ("I got the raise, two cents an hour") had made the rule stricter about what comes after
the news. Surprises that are no good news ("it's snowing, in April") are nearly all missed.

In ordinary talk: none in 870 messages (25,567 words) the recogniser made of the AMI meetings, nor
in 3,592 single sentences and pairs of them. That shows it doesn't go off by mistake. Meetings
have little family news in them, so how often it comes at home isn't known.

In the replay below the other sounds came at the very same moments as before, and every message was
the same. With an "oh" put wherever a "hm" came and its echo at -50 dBFS, 78 turns: 69 of them
played, 5 turns with another transcript, 4 whose end moved, none of hers in his text, no
interruption more or fewer. That is like the hums.

What it can still get wrong: news that is good only on the face of it ("my brother got the job",
and he wanted it himself) and irony without a sign of it.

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

| in 50 min of long turns | these rules | the first ones (4 s, 8 words, 15 s apart) | a hum in every pause of 0.4 s (first 25 min) |
|---|---|---|---|
| hums | 53, 1.1 a minute | 21, 0.4 a minute | 167, 6.8 a minute |
| began while he was speaking | 3 (6 %) | 1 (5 %) | 21 (13 %) |
| touched his speech at some point | 25 (47 %) | 4 (19 %) | 80 (48 %) |
| came at what was the end of his turn | 3 (6 %) | 2 (10 %) | 24 (14 %) |

Half of the hums still sound when he goes on: after an unfinished sentence people soon do. Two of
the three at an end were unfinished sentences ("…that can be in the") that he never went on with.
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

The table is from the first rules (4 s, 8 words). Now at -50 dBFS, the same 78 turns with 27 hums:
7 with another transcript, 5 whose end moved (in 2 of them the number of messages changed), no hum
in his text, no interruption more. In one of them the echo hid a word of his and the message went
out 2.6 s early, before he had gone on.

**In short talk with her** the words help little. In 92 messages of one person who talks to her
(12 minutes) there were 109 pauses of half a second; after 40 he went on. In 33 of those 40 the
recogniser had written a full stop, as it had in 61 of the 69 where he was done. So nothing in the words
tells the two apart, and these rules made 2 hums there, one of them at an end; the first ones none.
A hum after a full stop as well came to about 39 in the 12 minutes, 21 of them at the end of his message.
She makes them all the same, as an "mm": people do that before they answer, too. The tables above
are without them. To tell the two apart needs another sign than words, such as the melody of the voice.

People hum after "um" half as often as after another unfinished sentence, so she doesn't. A last word
that could end a sentence, without a full stop, was the end in half of his pauses.

Not measured: a real iPhone, real AirPods, a real loudspeaker in a real room.

## Where the sounds come from

The first set was made out of her own voice: a hum of Kokoro's, stretched and given a melody, and
noise for the breaths. The person they were for heard "the most disinterested sounds ever" and
"white noise". Now real people make them, and only the colour is hers.

- **Hums and "oh"**: women in the [AMI meetings](https://groups.inf.ed.ac.uk/ami/corpus/), The AMI
  Consortium, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). 3,402 were measured
  and ranked from flat to lively; the melody is the one that person made. Pitch is moved to
  her height and, for the hums, the average spectrum fitted to her own closed-lips "m". Five of
  the hums and every "oh" went through the voice converter
  [Seed-VC](https://github.com/Plachtaa/seed-vc) first (GPL-3.0, used as a tool, not included).
- **Breaths**: women reading aloud, from [LJ Speech](https://keithito.com/LJ-Speech-Dataset/)
  (public domain) and reader 92 of [Hi-Fi TTS](https://www.openslr.org/109/) (Bakhturina et al.,
  CC BY 4.0). Cleaned of the room, cut, and made shorter, to just under
  0.3 s: the longer ones dragged for the person they are for. No converter.

**The second batch** (mm-hm-6 to 10, mm-5 to 9, hm-4 to 8, breath-5 to 7, every "oh" from oh-8 on)
is there so that a long talk doesn't repeat itself. The same recordings and the same steps; of
these only the "oh" went through the converter. Two kinds of "oh" are new, `oh.surprised` and
`oh.soft` (something went wrong). They are not in `USED`, so nothing plays them yet.

| middle values | first 19 | second batch |
|---|---|---|
| "mm-hm": rating (below); pitch range | 1.15; 6.4 | 1.11; 6.5 |
| "mm": rating | 0.91 | 0.93 |
| "hm": rating | 1.10 | 1.05 |
| "oh": rating | 1.29 | 1.23; surprised 1.15, soft 0.93 |

115 real "oh" have a middle rating of 0.93. A soft one is meant to be calm, so its mark says little.

**"Oh" with closed lips.** The numbers oh-4 to 7, oh-soft-1 to 4 and oh-surprised-1 to 4 are gone:
to the person they were for, most were an "mm". They had been fitted to the average spectrum of her
own "oh" instead of being converted. Whisper large-v3, asked how much likelier "oh" is than "mm"
(it tells 117 real "oh" from 254 real "mm" in 99 % of pairs), heard an "oh" in all twelve recordings
and in eight of the sounds, nearly always less clearly; three or four recordings were mumbles as well. So every "oh" goes through
the converter now, and `lips()` in the make script measures the middle of the voice: an "oh" below
the limits stops the script and fails a test. The limits were set on the files in this table.

| | 350-700 Hz over 80-350 | 700-1400 Hz over 80-350 | Whisper: "oh" over "mm" |
|---|---|---|---|
| oh-1 to 3, approved | 4.4 to 6.5 dB | 0.8 to 6.8 dB | 10.0 to 10.8 |
| the twelve that are gone | -6.7 to 6.0 | -8.8 to 4.0 | -6.2 to 8.2 |
| the eleven now | 1.6 to 6.2 | 1.9 to 8.9 | 9.7 to 11.6 |
| her "mm" and "hm" | -13.4 to -4.3 | -16.7 to -12.7 | -8.4 to -3.9 |

All twelve fail the check, as do 345 real "mm" and "hm", 90 of them also when moved up to 380 Hz. It
is strict: of 117 real "oh", 8 pass. It says that the mouth is open, not that it sounds right.

What was changed in each is in `sources.json`; the authors of the recordings don't endorse it.

What makes a listener sound interested: two syllables, the louder one rising; with less interest
the pitch falls, gets flatter and lower, and the sound quieter
([Gustafson and Neiberg 2010](https://www.speech.kth.se/~jocke/publications/2010/diss2010.pdf),
Swedish radio). Level ones are heard as negative, rising or falling ones as polite (Wehrle et al.
2018, German, cited in
[Böttcher and Rossi 2025](https://www.frontiersin.org/articles/10.3389/fcomm.2025.1655049/full)).
In American English backchannels are higher, louder and steeper in pitch than the same words
used otherwise ([Benus, Gravano and Hirschberg 2007](https://www.cs.columbia.edu/nlp/papers/2007/benus_al_07b.pdf)).

| middle values | first set | now | real, flattest quarter | real, liveliest quarter |
|---|---|---|---|---|
| "mm-hm": pitch range, semitones | 3.0 | 6.4 | 3.9 | 6.1 |
| "mm-hm": rating by an emotion model | 0.76 | 1.15 | 0.86 | 1.14 |
| "mm": rating | 0.68 | 0.91 | 0.67 | 0.76 |
| "hm": rating | 0.72 | 1.09 | 0.80 | 0.91 |
| breath: a sound tagger hears breathing / noise | 0.04 / 0.16 | 0.64 / 0.00 | | |

The rating is "awake" plus "positive" of audeering's wav2vec2 model. It tells real lively from real
flat "mm-hm" in 88 % of pairs, "mm" in 73 %, and it helped to choose the new ones, so their good
marks prove little; the poor marks of the first set do count. Nothing here can say whether it is
the same person: the speaker model finds no likeness to her speech even in hums made of her own
voice (0.13 of 1). Only ears decide that.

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
