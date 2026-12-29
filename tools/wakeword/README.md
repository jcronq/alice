# "Alice" as the wake word of an old Echo

Two models of 130 KB for the Echo of [echo_speakers.md](../../docs/components/echo_speakers.md), the scripts they were made with, and how
well they do. They are made with [microWakeWord](https://github.com/OHF-Voice/micro-wake-word) and run in
[hassmic](https://github.com/Gamer92000/echo-dot-assist), the program on the Echo.

## How well it does

Two models: `models/alice.*` and `models/hey_alice.*`. The Echo can listen for both at once (hassmic has two slots). Measured on
2026-12-29, once, after model and threshold had been chosen on a separate validation part. All voices, sentences, rooms
and noises in it are new to the models.

| | "Alice", 0.90, window 4 | "Hey Alice", 0.95, window 6 | Okay Nabu, 0.97, window 5 | Alexa, 0.90, window 5 |
|---|---|---|---|---|
| missed, near, normal voice (Pocket TTS / Supertonic) | 11 % / 11 % | 16 % / 5 % | 21 % / 47 % | 24 % / 36 % |
| far | 36 % / 35 % | 39 % / 32 % | 62 % / 78 % | 72 % / 75 % |
| near, quiet voice | 22 % / 24 % | 23 % / 8 % | 34 % / 56 % | 36 % / 48 % |
| far, quiet voice | 62 % / 69 % | 60 % / 58 % | 78 % / 89 % | 83 % / 84 % |
| false alarms per hour of people talking (30.5 h) | 1.3 (0.9–1.8) | 0.9 (0.6–1.3) | 0.10 (0.02–0.3) | 0.30 (0.1–0.6) |
| per hour of everything (91 h) | 1.3 (1.1–1.6) | 0.8 (0.7–1.1) | 0.07 | 0.23 |

The last two are microWakeWord's ready models at their own settings, run over the same recordings, each with its own phrase in the same
voices. They have a handicap here: "Alice" was trained with rooms and levels made the same way as the test's. "Far" is a hard case: rooms, lecture halls
among them, in which most of the sound arrives by way of the walls. 241 voices, 1,260
sentences for "Alice". With the 119 kept back voices of Piper and Kokoro, engines that also spoke in the training, "Alice" missed 17 % near and "Hey Alice" 7 %.

**The curve for "Alice"** (synthetic voices; window 4). One can move along it on the Echo's settings page:

| threshold | missed near | far | near, quiet | far, quiet | false alarms/h, talk |
|---|---|---|---|---|---|
| 0.80 | 10 % | 28 % | 17 % | 51 % | 3.7 |
| 0.85 | 12 % | 31 % | 19 % | 55 % | 2.8 |
| **0.90** | 14 % | 36 % | 23 % | 61 % | 1.3 |
| 0.94 | 18 % | 42 % | 27 % | 67 % | 0.7 |
| 0.97 | 24 % | 50 % | 35 % | 74 % | 0.2 |

**Real people.** Nobody recorded calls to an assistant that one may use. There are people reading books aloud who come to the name. After a pause, which is
nearest to a call: 115 readers, 275 times, **48 % missed near** (42–54 %), 74 % far. In the middle of a sentence: 84 %; that is on
purpose, see below. A read "Alice" is weaker than a call, so the truth for a home lies somewhere between 11 and 48 %. Only
recordings of the people who live there can say where.

**Children.** Six real children of six and seven, six sentences, with Mandarin as their first language: none heard near. That is too few to give a rate,
and no reason for hope. Children talking (2 h) set it off 4 times an hour (2–8).

**Noise near the Echo**, 5 dB under the voice: television 48 % missed, a crying baby 49 %, a vacuum cleaner, washing machine or engine
38 %. A pump wasn't among the free recordings: open. A quarter of an hour of these noises alone never woke it, which says little.

**Similar words**, on their own, near: palace 31 of 49, Ellis 33 of 48, Allison 34 of 54, callous 13 of 53, Alex 13 of 60, malice 9 of
47, Wallace 5 of 57, a list 4 of 61, chalice 3 of 53, Dallas 3 of 44, Alexa 1 of 65; Elise, Alicia, at least, police, a lease never. "Hey" before
them helps: with "Hey Alice" 2 of 151 woke.

**Said about her.** "Alice said it would rain" wakes it in 77 % of cases, "Ask Alice about it" in 13 %: the name in the middle of a sentence was left out of the
training on purpose. A pause can't tell the two apart: the synthetic voices hardly ever make one after the name, whichever way it is meant, and people in a hurry won't either. What follows can, see next.

**The console's second look** (`wake_word` in [echo_speakers.md](../../docs/components/echo_speakers.md)), with the same recogniser, over what had woken "Alice":

- All 116 false alarms in 91 hours were turned away. (Twice more the name had really been said.)
- Of real calls it let 91 to 97 % through near, 66 to 81 % far. What it refused far away it mostly hadn't understood at all.
- Of sentences that begin with her name but are about her, about a quarter got through. Nearly all of those were "Alice can order it for you", which
  can be meant either way; of the others 6 in 400.

**What to use:** "Alice" at 0.90 with the second look on, and "Hey Alice" in the second slot for whoever isn't heard well.
Both together wake about as often by mistake as the two rates added; the second look takes "Hey Alice" too, but was measured with "Alice" only. Without the second look, "Alice"
wakes too often in a house where people talk.

## Putting it on the Echo

A `.tflite` and its `.json`. The Echo's settings page (`http://<echo>:28931/`, **Voice**) takes both; its threshold
can be changed there. `device.py` holds hassmic's limits (operators, size, manifest), and the
tests check these files against them. Then switch on the second look, see `wake_word` in the docs.

## Recording the people who will use it

Nobody has. Everything above is synthetic voices and strangers. Before you trust it:

```sh
python3 record.py --folder ~/wake-recordings     # a page on this computer only; 20 takes per person
python  measure_recordings.py --model models/alice.tflite --manifest models/alice.json --folder ~/wake-recordings
```

`record.py` needs nothing but Python. It listens on 127.0.0.1, keeps one WAV per take, sends nothing, writes no log. The
label needn't be a name. Delete the folder and the recordings are gone. Don't put them into this repository: it is public.
On another computer than the one with the microphone, a tunnel does it (`ssh -L 8799:127.0.0.1:8799 …`).

## Making it again

Python 3.12, about 60 GB of disk, no GPU. On four cores it takes a day.

```sh
pip install tensorflow-cpu==2.19.1 ai-edge-litert==2.5.0 pymicro-features==2.0.2 mmap-ninja==0.9.0 numpy==2.1.3 scipy soundfile pyarrow \
            fsspec aiohttp piper-tts==1.9.3 kokoro-onnx==0.7.0 sherpa-onnx==2.0.4 onnx-asr==0.13.0 onnxruntime==1.32.0
git clone https://github.com/OHF-Voice/micro-wake-word mww && git -C mww checkout 4665173

bash fetch.sh DATA                                              # everything in the tables below, the real readers too
python corpora.py librispeech ami peoples dipco sbcsae musan rirs words kids household --data DATA --out AUDIO
python align.py --asr DATA/parakeet AUDIO/words-{train,val,test} AUDIO/kids-test
python tts.py --engine piper --phrase Alice --data DATA --out CLIPS      # then kokoro, pocket, supertonic
python align.py --asr DATA/parakeet CLIPS/pocket-* CLIPS/supertonic-*    # the names without .bin
python features.py --long --audio AUDIO --out LONG
python features.py --phrase Alice --clips CLIPS --audio AUDIO --out FEATURES
python train.py --mww mww --features FEATURES --long LONG --out MODEL1 --steps 20000 --negative 20 --width 64
python mine.py --model MODEL1/model.tflite --long LONG --audio AUDIO --features FEATURES     # then train again, and so on
python measure.py score --model MODEL/model.tflite --clips CLIPS --audio AUDIO --split val --out SCORES_VAL
python models.py SCORES_VAL …                                   # choose here, and only here
python measure.py score --model MODEL/model.tflite --clips CLIPS --audio AUDIO --out SCORES
python check.py --scores SCORES --audio AUDIO --asr DATA/parakeet --cutoff … --window … --out check.json
python report.py --scores SCORES --cutoff … --window … --check check.json
```

The rounds of `mine.py` and `train.py` matter more than anything else: the first model woke sixty times an hour. "Alice" had eight of
them; the shipped one is `best.tflite` of `--steps 20000 --seed 9 --negative 20`, "Hey Alice" that of `--steps 20000 --seed 2 --negative 20` after
one round of its own and four of the other's. `KOKORO_VOICES` has to name Kokoro's `voices-v1.0.bin`.

Two things are left out of the training on purpose, because a model that has to learn them gets worse at everything else: the name in
the middle of a sentence, and words that hold the whole name ("palace", "malice", "callous", "Ellis").

What is kept apart: whole voices, readers, meetings, rooms and noises. Training rooms are simulated, test rooms measured. The test has its
own sentences. A reader whose synthetic voice is held out is held out in person too. Pocket TTS and Supertonic never
made a training clip.

## Sources

**In the training** (each allows passing on what is made with it):

| | licence |
|---|---|
| [microWakeWord](https://github.com/OHF-Voice/micro-wake-word) | Apache 2.0 |
| [Piper](https://github.com/OHF-Voice/piper1-gpl) (the program; GPL covers it, not the sound it makes) | GPL 3.0 |
| Piper voices `libritts-high` ([LibriTTS](https://www.openslr.org/60/)), `vctk`, `aru`, and as base of some `hifi_tts_92` ([Hi-Fi TTS](https://www.openslr.org/109/)) | CC BY 4.0 |
| Piper voices `cori`, `bryce`, `john`, `kristin`, `ljspeech` | public domain |
| Piper voices `joe`, `mike`, and as their base `rdh` | CC0 |
| Piper voice `arctic`, the seven original speakers only | CMU ARCTIC licence (any use) |
| [Kokoro 82M](https://huggingface.co/hexgrad/Kokoro-82M) | Apache 2.0 |
| [LibriSpeech](https://www.openslr.org/12), [Multilingual LibriSpeech](https://www.openslr.org/94/) (English) | CC BY 4.0 |
| [AMI meetings](https://groups.inf.ed.ac.uk/ami/corpus/) | CC BY 4.0 |
| [People's Speech](https://huggingface.co/datasets/MLCommons/peoples_speech), the part `clean` | CC BY |
| [MUSAN](https://www.openslr.org/17/) | CC BY 4.0, parts public domain |
| [Room impulse responses](https://www.openslr.org/28/) (simulated) | Apache 2.0 |

**For measuring and finding words only** (nothing of them is in the model): Piper voices `alba` (CC BY), `norman` (public domain),
`kathleen` (CC0); [Pocket TTS](https://huggingface.co/kyutai/pocket-tts) (CC BY 4.0) with donated voices of
[kyutai/tts-voices](https://huggingface.co/kyutai/tts-voices) (CC0); Supertonic (code MIT; the model OpenRAIL-M);
[Parakeet v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) (CC BY 4.0); [DiPCo](https://huggingface.co/datasets/huckiyang/DiPCo) (CDLA-Permissive);
[Santa Barbara Corpus](https://www.openslr.org/155/) (CC BY-ND); [speechocean762](https://www.openslr.org/101) (CC BY 4.0);
[ESC-50](https://github.com/karolpiczak/ESC-50) (CC BY-NC); [okay_nabu and alexa](https://github.com/esphome/micro-wake-word-models) (Apache 2.0).

Not used, though near at hand: Piper's `libritts_r`, whose base is a voice with a restricted licence (Lessac); voices without a
licence or for non-commercial use only; microWakeWord's ready-made negative sets, some of which are non-commercial.
