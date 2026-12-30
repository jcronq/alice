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

## Words said two ways

"Everything lives behind there" and "our lives", "I read it" and "to read", "it's live" and "I live here": no list
can say which. `apps/alice-console/backend/by_context.py` decides by the neighbouring words, for some 130 words and forms
that are spelled one way and said two. It changes the phonemes of that word and nothing else; a sentence without
one goes to Kokoro as before. When it can't tell, it takes the commoner reading. An entry in the lists above goes first.

| wrong readings (2026-12-30) | eSpeak alone | rules | spaCy's tagger (misaki's) | NLTK's tagger | rules, spaCy where they are unsure |
|---|---|---|---|---|---|
| 798 spoken sentences by a writer who didn't know the rules, before anything was mended by them | 29% | **3.3%** | 7.4% | 10.9% | 3.4% |
| 709 sentences of Wikipedia, never looked at ([Google's data](https://github.com/google-research-datasets/WikipediaHomographData)) | 19% | **5.2%** | 3.9% | 6.2% | |
| added time for a sentence, median | | 0.05 ms | 1.2 ms | 0.1 ms | |
| added memory | | 1 MB | 110 MB, tagger alone | 120 MB with its package | |

The taggers had help: "used to", "supposed to" and "Polish" were given to them. In short spoken sentences they lose
against the rules, and beside the rules they add nothing; on long written ones spaCy is a little better. So there is no
tagger. Nor does Alice mark the reading herself while she writes: too little is left for it.

Those sentences and 1,300 more are `tests/fixtures/homographs.txt`. After mending what they showed, 6 of the 2,081 are still
wrong; expect about one in thirty in sentences nobody has tried. A new mistake goes in there, then into the rules.

Weak spots: a bare noun before a verb in s ("Wood contracts in winter"), two nouns with "and" before the verb ("copper and
silver conduct"), orders that begin with a rare verb ("Transfer fifty dollars"), "tear" and "lead" where only the sense
tells, "I read" with nothing that says when. "Row", "sewer", "number" and "axes" are left as they are: the other
reading hardly comes up. Pages that were read aloud before keep their old sound until they change or it expires.
