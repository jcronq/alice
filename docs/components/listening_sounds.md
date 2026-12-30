# Listening sounds

In conversation mode and on calls Alice says nothing until she has an answer. With this switched
on she makes, once in a while, the small sound of somebody listening: a "mm-hm" or "mm" where he
pauses on an "and" in the middle of something long. An experiment, off for everybody by default.

```bash
apps/alice-console/scripts/listening-sounds.sh aimax1                    # for whom is it on?
apps/alice-console/scripts/listening-sounds.sh aimax1 on jason           # for him, in his own console
apps/alice-console/scripts/listening-sounds.sh aimax1 without mm-2 mm-7  # never these
apps/alice-console/scripts/listening-sounds.sh aimax1 off
```

It counts from the next conversation, without a restart. It is `"listening_sounds"` in the
console's `voice.json`. The sounds exist in one voice (af_heart) and the rules read English, so
with another voice or language there are none; the script says so.

| | |
|---|---|
| `web_components/alice_chat/src/listening-sounds.js` | when, and why not; plays them; loaded only where it is on |
| `apps/alice-console/backend/listening.py` | for whom, and the files |
| `apps/alice-console/assets/listening/` | 25 short files, five of them played (`USED` in `listening.py`), made once by `scripts/make_listening_sounds.py`; `sources.json` names the recording behind each, or the words of hers |
| `apps/alice-console/scripts/listening_replay.mjs` | measures it on recorded speech |

## When she makes one

The person they are for heard the first versions in real conversations. His words: "pretty
distracting, I think it's too much", and they may come back only "if they come back rare, and if
they make sense, and sound good". So all of this has to be true:

- He has said 30 words since his turn began or since her last sound, and has been speaking for
  five seconds as the voice detection counts them (it counts only the loud parts, about a third).
  So there are none in short talk.
- The last word is one that joins on the next thing: "and", "but", "because", "while" and a few
  more. After "having all the" a hum is odd, and after a whole sentence he may be done.
- The pause has lasted 0.7 seconds, the room is still, and the recogniser has caught up with him.
- His last 15 words are plain telling (below).
- The last sound was a minute ago or more. Half of the files rest after they were played, so with
  five the same one is back after two others at the earliest.

**Never before an answer of hers.** In a blind comparison he heard at once that a recorded "oh" in
front of a sentence of hers was glued on. So there is no "hm", no "oh" and no breath while she
thinks or before she speaks. An "oh" for good news belongs into her sentence, said by the voice
itself; that isn't this module's work. A hum can still turn out to be followed by her answer, when
he breaks off after an "and" and says no more.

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

## "Mm-hm" can sound like yes

Word lists decide. If the last 15 words have a question, a request, money, deleting, driving,
medicine or a judgement in them ("she never…", "his fault"), there is no sound. Something sad
anywhere in the message, and there is none for ten minutes. Lists miss things: "I've had it with
him" passes as plain.

## As loud as her speech

At 10 dB under her speech they were "far too quiet" next to it. Now each file is made 1 dB
under a sentence of hers, both measured over the 50 ms windows that can be heard (`level()` in the
make script); a breath 8 dB below that. That was 6 to 9 dB more for each. Nothing changes the
level on the way: the page plays them through the microphone's `AudioContext` at gain 1 and her
speech in an audio element at volume 1; on calls and in the engine both are written into the same
stream as they are, and `CallAudio.level` tells the ear on a call how loud the sound is, as it does
for her speech. Whether an iPhone plays the two ways out of the page equally loud isn't known.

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
recogniser and this module, on a virtual clock (`listening_replay.mjs --where page|call`): 154 long
turns of 28 speakers, 50 minutes. The rules were chosen on 193 other turns. Each turn is a
conversation of its own.

| in 50 min of long turns | page before | page now | call before | call now |
|---|---|---|---|---|
| sounds of any kind | 280 | 3 | 337 | 0 |
| in 10 minutes | 56 | 0.6 | 67 | 0 |
| of them while he talks | 89 | 3 | 27 | 0 |
| turns with at least one | 145 | 3 | 150 | 0 |

"Before" are the rules he found distracting. On a call his turn ends sooner after his last word, so
long talk is cut into more messages, and hardly any has 30 words before a pause on an "and".

The three now: "…that's just too big because", "…trigger ideas and", "…in one year which". None
began while he spoke. After two of them he said nothing for 2.5 seconds, so to her that was the end of his
turn, and her answer would have come a few seconds later. On the turns the rules were chosen on, it was
one of four. Too few to give a rate.

Every message was the same as without sounds, and sent at the same moment. With three sounds that says little
about an echo. For that there is the test of the earlier rules, which made far more: with their hums
coming back at -50 dBFS (as loud as her speech is taken to come back, so what to expect of the
louder files now) and at -40 dBFS, on 78 turns with 3,282 words: no hum of hers in his text; another transcript in 7 and
6 turns, against 41 with nothing but an inaudible hiss; two interruptions more, and one fewer.

Not measured: a real iPhone, real AirPods, a real loudspeaker in a real room, and whether he likes them.

## Where the sounds come from

**Only what he kept.** The person they are for heard 68, one by one: the 48 files of that time and 20
made of her own voice. 26 he kept, 39 were "robotic", 3 "not me". The rejected ones are gone and their
numbers are not used again. One he kept, mm-hm-5, went as well: louder, on a call, it had "a grit to
it, like sandpaper".

| kind | files | of them her own voice | played |
|---|---|---|---|
| mm-hm | 1, 4, 9, 10 | - | 1, 10 |
| mm | 2, 4, 7, 9 | - | 2, 4, 7 |
| hm | 2, 3, 6 | - | - |
| oh | 2, 8, 10 to 13 | 12, 13 | - |
| oh.surprised | 5 to 9 | 8, 9 | - |
| oh.soft | 9, 10 | 9, 10 | - |
| breath | 2 | - | - |

**What the grit is.** Neither the gain nor the phone: louder, and after Opus at 32 and 16 kbit/s, the
noise between the harmonics is the same within 2 dB. It is uneven beats of the voice, and it is in
the recording already (table). mm-9 has as much of it; mm-hm-4 and mm-hm-9 have somewhat more than the
other two "mm-hm". Those three stay out for that. It is a cautious choice, no proof: oh-2, which he
liked, has nearly as much, and a prediction of his verdicts from measurements was worse than always saying "robotic".

| | jitter: recording, file, file after Opus | shimmer: the same |
|---|---|---|
| mm-hm-5 (gone) | 2.4, 1.8, 1.8 % | 6.7, 6.4, 6.8 % |
| mm-9 (not played) | 2.2, 2.3, 2.3 % | 6.5, 6.3, 6.3 % |
| mm-hm-4 (not played) | 2.1, 1.6, 1.6 % | 4.2, 5.2, 4.4 % |
| mm-hm-9 (not played) | 1.6, 1.5, 1.4 % | 5.9, 6.1, 6.4 % |
| mm-hm-1 | 2.5, 1.2, 1.1 % | 6.4, 4.8, 5.2 % |
| mm-hm-10 | 1.8, 1.3, 1.2 % | 4.0, 3.1, 3.4 % |
| mm-2, 4, 7 | 0.9 to 1.5, then 0.8 to 1.0, then 0.7 to 1.0 % | 3.0 to 5.3, then 2.6 to 3.9, then 3.1 to 4.1 % |

**Clicks.** mm-2, mm-4, mm-7 and hm-6 had a tiny click 15 to 30 ms before their end, 38 to 48 dB under
the loudest moment for the three that are played. Louder files make it louder, so the last 32 ms have nothing over 1.5 kHz now
(`soft_end`); the rest is what he heard and kept.

Where clicks came from, in the sounds he rejected with a remark, looked up step by step from the original:

| remark | file | what is there | from |
|---|---|---|---|
| "Click" | mm-1 | a burst 30 ms before the end, 22 dB under the loudest | the converter, out of noise after the voice in the recording |
| "clicking" at the end | oh-3 | a burst 26 ms before the end, 40 dB under, and one before the voice | the same |
| "sounds just at the end" | hm-4 | 0.13 s of noise after the hum | noise in the recording, made louder by fitting the colour |
| "leak at end" | hm-5 | a scratch 90 ms before the end | the recording |
| "Click at the end" | an "oh" of her own | hiss at the end | cut too late, into the next word ("that's") |
| "Click" | mm-5 | a burst over 5 kHz near the beginning | the recording; whether he meant it isn't known |
| "Click at the end" | mm-6 | nothing that stands out | not found |
| "scratchy sounds in background" | mm-hm-7 | noise all through | the recording |

And a fault in the make script: a recording was cut while the voice still sounded, with silence put
behind it, which is a jump. It made the small clicks in mm-2, mm-7, hm-6 and, among the rejected ones,
mm-8 and hm-7. The script fades the cut now. Every file ends at zero, so none makes a jump when it is over.
That he heard these faults as the clicks is likely, not proven: mm-4, hm-6 and mm-2 had a click, too, and he kept them.

The numbers further down were measured on the sets of their time, with the files that are gone.

The first set was made out of her own voice: a hum of Kokoro's, stretched and given a melody, and
noise for the breaths. The person they were for heard "the most disinterested sounds ever" and
"white noise". Now real people make them, and only the colour is hers.

- **Hums and "oh"**: women in the [AMI meetings](https://groups.inf.ed.ac.uk/ami/corpus/), The AMI
  Consortium, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). 3,402 were measured
  and ranked from flat to lively; the melody is the one that person made. Pitch is moved to
  her height and, for the hums, the average spectrum fitted to her own closed-lips "m". Five of
  the hums and every recorded "oh" went through the voice converter
  [Seed-VC](https://github.com/Plachtaa/seed-vc) first (GPL-3.0, used as a tool, not included).
- **Six "oh" of her own** (`"corpus": "kokoro"`): the first word of a sentence such as "Oh, lovely.",
  said by [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M) (Apache 2.0) at 0.7 of its speed and
  cut out. Nothing done to pitch, length or colour. None of her own seven hums was kept.
- **Breaths**: women reading aloud, from [LJ Speech](https://keithito.com/LJ-Speech-Dataset/)
  (public domain); a rejected one was from [Hi-Fi TTS](https://www.openslr.org/109/). Cleaned of the room, cut, and made shorter, to just under
  0.3 s: the longer ones dragged for the person they are for. No converter.

**The second batch** (mm-hm-6 to 10, mm-5 to 9, hm-4 to 8, breath-5 to 7, every "oh" from oh-8 on)
is there so that a long talk doesn't repeat itself. The same recordings and the same steps; of
these only the "oh" went through the converter. Eleven of the 29 were kept. Two kinds of "oh" are new, `oh.surprised` and
`oh.soft` (something went wrong). Nothing plays them.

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
and in eight of the sounds, nearly always less clearly; three or four recordings were mumbles as well. So every recorded "oh" goes through
the converter now, and `lips()` in the make script measures the middle of the voice: an "oh" below
the limits stops the script and fails a test. The limits were set on the files in this table.

| | 350-700 Hz over 80-350 | 700-1400 Hz over 80-350 | Whisper: "oh" over "mm" |
|---|---|---|---|
| oh-1 to 3, approved | 4.4 to 6.5 dB | 0.8 to 6.8 dB | 10.0 to 10.8 |
| the twelve that are gone | -6.7 to 6.0 | -8.8 to 4.0 | -6.2 to 8.2 |
| the eleven now | 1.6 to 6.2 | 1.9 to 8.9 | 9.7 to 11.6 |
| her "mm" and "hm" | -13.4 to -4.3 | -16.7 to -12.7 | -8.4 to -3.9 |

All twelve fail the check, as do 345 real "mm" and "hm", 90 of them also when moved up to 380 Hz. It
is strict: of 117 real "oh", 8 pass, and none of her own six, which he kept; so they are not held to it. It says that the mouth is open, not that it sounds right.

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
  and they are quiet. No source gave a figure for how quiet; 10 dB under her speech was our guess, and he found it far too quiet.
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
