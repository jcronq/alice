# Words the voice says wrong

The voice (Kokoro) gets its phonemes from eSpeak, which spells what it doesn't know: "mm" became
"em-em", "shh" "ess-aitch-aitch". Some words it only gets wrong: "hitchhiker" with a short i. A list
puts them right, for the page, the app, calls and reading aloud, and only in the sound: the chat, the
screen and "what they heard of it" keep what was written.

```bash
apps/alice-console/scripts/say-as.sh aimax1                          # this machine's own words
apps/alice-console/scripts/say-as.sh aimax1 hitchhiker hitch-hiker   # another spelling that sounds right
apps/alice-console/scripts/say-as.sh aimax1 mm '/[m14m]/'            # or phonemes
apps/alice-console/scripts/say-as.sh aimax1 - hitchhiker             # take it out again
```

It counts from the next sentence, without a restart. The command shows the phonemes before and
after and leaves a sample, `say-as-aimax1.wav`, where you called it.

| | |
|---|---|
| `apps/alice-console/assets/say-as.json` | the words that come with the repo; no names of people |
| `say-as.json`, next to the console's `voice.json` | this machine's own; they go first |
| `apps/alice-console/backend/say_as.py` | does it; how an entry is written stands at its top |

An entry also covers the plural, "'s" and a capital. Capitals of up to three letters are left alone
("MM"). "5 mm", "a few mm of rain" and "a mm" are millimeters; "an mm" is a hum. A word that is both,
like "two mm", counts as the unit.

## How a hum is made

Kokoro opens its mouth on an "m" that stands alone: "ma", "um", "mama". Three things together
give a closed one, in one go with the sentence, so there is no seam and the melody is its own:

- **It is held.** The model works out a length for each phoneme and divides it by `speed`. Its graph
  can do that with a number for each phoneme; only the input is declared as a single one. Two bytes of
  the file are changed in memory while it is loaded, and an output with the lengths is added. The file
  on disk stays, and a sentence without such a word comes out the same to the last sample.
- **The lips are closed.** For just that word, what is over 430 Hz is taken away, as a closed mouth does.
- **It isn't alone.** If a hum is all there is to say, it is said as the beginning of a sentence, and
  the rest is cut off in the pause.

For "shh" and "pff" it says "ush" and "puff" and the vowel is left out: after a vowel it can do them.

## What was measured (2026-12-29, af_heart)

F1 is the first formant: about 250 to 350 Hz with closed lips, 700 and more with an open mouth.
Parakeet is the recogniser that also hears the people.

| | before | now | F1 in it | Parakeet writes, before "…, that smells good." |
|---|---|---|---|---|
| mm | ˌɛmˈɛm | a hum of 0.4 s | 237 to 298 Hz | "Mmm" |
| mms | ˌɛmˌɛmˈɛs | the same and a z | 265 Hz up to the z | "Mmms" |
| mm-hm, mhm | ˌɛmˈɛmˌeɪtʃˈɛm | two hums, the second higher | 226 to 332 Hz | "Mm-hmm" |
| hm, hmm | ˌeɪtʃˈɛm, həm | h and a hum | 198 to 330 Hz | "Hmm" |
| shh | ˌɛsˌeɪtʃˈeɪtʃ | ʃ | | "Shh" |
| pff, pfft | pˌiːˌɛfˈɛf | pf, pft | | "Pfft" |
| hitchhiker | hˈɪtʃhɪkɚ | hˈɪtʃhˈaɪkɚ | | "Hitchhiker" |

Weak spots: a "mm-hm" that is the whole answer is still heard as "Mahem" by Parakeet, though the lips
stay closed; in the middle of a sentence it writes "moon" or "moo" for some hums; "psst" has lost its t.

## Where the other words come from

Of 41,799 words (the most used ones of English, and those of this repo's own pages), 29,533 stand both in
CMUdict and in the dictionary Kokoro was trained with (misaki's). In 476 the two agree with each other and
eSpeak says something else; notation and accents ("marry" as "merry") are not counted. The everyday ones
are in the list, with misaki's phonemes: "handsome" with its d and "some", "species" as "spee-seez", "coup" as
"coop". Compounds were compared with their parts: "stagehand" had one syllable too many ("stage-i-hand"),
"shipowner" was "ship-ouner".

## Another way from text to phonemes: misaki (off)

Kokoro was trained with misaki, not with eSpeak. `ALICE_CONSOLE_G2P=misaki` in `console.env` switches
to it at the next start. It isn't in `requirements.txt`; in the console's venv:

```bash
pip install misaki num2words spacy espeakng-loader phonemizer-fork
pip install https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl
```

Not `misaki[en]`: that brings PyTorch, over 4 GB, for a part that isn't used. If misaki can't be loaded, eSpeak goes on.

| 2026-12-29 | eSpeak | misaki |
|---|---|---|
| Parakeet hears the word, 200 words in which eSpeak differs from two dictionaries | 122 | 167 |
| the same, 100 ordinary words | 94 | 93 |
| time for a sentence | 0.1 ms | 1.2 ms |
| memory | 11 MB | 205 MB |
| start | 0.1 s | 1.6 s |
| licence | GPL-3.0 | Apache-2.0, and eSpeak for unknown words |

It also gets "I read the book you read" and "$5.20" right, but in "$5.20, two mms" it made "two dollars" of the two. It does not get "hitchhiker" or "shh" right, and "mm"
becomes a bare "m", which Kokoro says with an open mouth: the list is needed either way. The 200 words were
picked where eSpeak is weak, so they say nothing about how often it is wrong; the everyday ones of them are in the list.
