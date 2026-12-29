# "Alice" as the wake word of an old Echo

A model of 60 KB for the Echo of [echo_speakers.md](../../docs/components/echo_speakers.md), the scripts it was made with, and how
well it does. It is made with [microWakeWord](https://github.com/OHF-Voice/micro-wake-word) and runs in
[hassmic](https://github.com/Gamer92000/echo-dot-assist), the program on the Echo.

@@NUMBERS@@

## Putting it on the Echo

Two files: `alice.tflite` and `alice.json`. The Echo's settings page (`http://<echo>:28931/`, **Voice**) takes both; its threshold
can be changed there. `device.py` holds hassmic's limits (operators, size, manifest), and the
tests check these files against them. Then switch on the second look, see `wake_word` in the docs.

## Recording the people who will use it

Nobody has. Everything above is synthetic voices and strangers. Before you trust it:

```sh
python3 record.py --folder ~/wake-recordings     # a page on this computer only; 20 takes per person
python  measure_recordings.py --model alice.tflite --manifest alice.json --folder ~/wake-recordings
```

`record.py` needs nothing but Python. It listens on 127.0.0.1, keeps one WAV per take, sends nothing, writes no log. The
label needn't be a name. Delete the folder and the recordings are gone. Don't put them into this repository: it is public.
On another computer than the one with the microphone, a tunnel does it (`ssh -L 8799:127.0.0.1:8799 …`).

## Making it again

Python 3.12, about 60 GB of disk, no GPU. On four cores it takes a morning.

```sh
pip install tensorflow-cpu==2.19.1 ai-edge-litert==2.5.0 pymicro-features==2.0.2 mmap-ninja==0.9.0 numpy==2.1.3 scipy soundfile pyarrow \
            fsspec aiohttp piper-tts==1.9.3 kokoro-onnx==0.7.0 sherpa-onnx==2.0.4 onnx-asr==0.13.0 onnxruntime==1.32.0
git clone https://github.com/OHF-Voice/micro-wake-word mww && git -C mww checkout 4665173

bash fetch.sh DATA                                              # everything in the table below, 15 GB and more
python corpora.py librispeech ami peoples dipco sbcsae musan rirs words kids household --data DATA --out AUDIO
python align.py --asr DATA/parakeet AUDIO/words-{train,val,test} AUDIO/kids-test
python tts.py --engine piper --phrase Alice --data DATA --out CLIPS      # then kokoro, pocket, supertonic
python align.py --asr DATA/parakeet CLIPS/pocket-* CLIPS/supertonic-*    # the names without .bin
python features.py --long --audio AUDIO --out LONG
python features.py --phrase Alice --clips CLIPS --audio AUDIO --out FEATURES
python train.py --mww mww --features FEATURES --long LONG --out MODEL    # --seed, --near, --negative for variants
python measure.py score --model MODEL/model.tflite --clips CLIPS --audio AUDIO --split val --out SCORES_VAL
python models.py SCORES_VAL …                                   # choose here, and only here
python measure.py score --model MODEL/model.tflite --clips CLIPS --audio AUDIO --out SCORES
python check.py --scores SCORES --audio AUDIO --asr DATA/parakeet --cutoff … --window … --out check.json
python report.py --scores SCORES --cutoff … --window … --check check.json
```

`KOKORO_VOICES` has to name Kokoro's `voices-v1.0.bin`.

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
