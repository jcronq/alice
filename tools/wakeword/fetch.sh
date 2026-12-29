#!/bin/bash
# Fetches what the README's table lists.   bash fetch.sh DATA [--check: only ask whether each address answers]
# Everything here is decoded, never run.
set -u
D=${1:?a folder}; CHECK=${2:-}; H=https://huggingface.co
HERE=$(cd "$(dirname "$0")" && pwd)
get(){ # address file
  if [ -n "$CHECK" ]; then curl -sSfIL -o /dev/null "$1" && echo "ok $1" || echo "NOT THERE $1"; return; fi
  mkdir -p "$(dirname "$2")"; [ -s "$2" ] || { curl -sSfL --retry 10 --retry-delay 3 -o "$2.part" "$1" && mv "$2.part" "$2"; }; }
list(){ curl -s "$H/api/$1" | python3 -I -c "import json,sys
for s in json.load(sys.stdin)['siblings']: print(s['rfilename'])"; }

for v in en_US/libritts/high en_GB/vctk/medium en_GB/aru/medium en_US/arctic/medium en_GB/alba/medium en_GB/cori/high en_US/bryce/medium \
         en_US/joe/medium en_US/john/medium en_US/kathleen/medium en_US/kristin/medium en_US/mike/medium en_US/norman/medium en_US/ljspeech/high; do
  IFS=/ read -r l n q <<< "$v"
  for x in onnx onnx.json; do get "$H/rhasspy/piper-voices/resolve/main/en/$v/$l-$n-$q.$x" "$D/piper/$l-$n-$q.$x"; done
done
get $H/onnx-community/Kokoro-82M-v1.0-ONNX-timestamped/resolve/main/onnx/model.onnx "$D/kokoro-ts/model.onnx"
get https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin "$D/kokoro-ts/voices-v1.0.bin"
R=https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models
get $R/sherpa-onnx-pocket-tts-int8-2026-01-26.tar.bz2 "$D/pocket/pocket.tar.bz2"          # unpack both into pocket/x and supertonic/x
get $R/sherpa-onnx-supertonic-3-tts-int8-2026-05-11.tar.bz2 "$D/supertonic/s.tar.bz2"
for f in config.json vocab.txt encoder-model.int8.onnx decoder_joint-model.int8.onnx; do
  get $H/istupakov/parakeet-tdt-0.6b-v2-onnx/resolve/main/$f "$D/parakeet/$f"; done

list models/kyutai/tts-voices | grep -E '^voice-(donations|zero)/.*\.wav$' | { [ -n "$CHECK" ] && head -1 || cat; } |
  while read -r f; do get "$H/kyutai/tts-voices/resolve/main/${f// /%20}" "$D/voices/$f"; done
list datasets/huckiyang/DiPCo | grep -E 'U0[13]\.CH1' | { [ -n "$CHECK" ] && head -1 || cat; } |
  while read -r f; do get "$H/datasets/huckiyang/DiPCo/resolve/main/$f" "$D/dipco/$f"; done

L=$H/datasets/openslr/librispeech_asr/resolve/main/all
for s in test.clean test.other validation.clean validation.other; do get "$L/$s/0000.parquet" "$D/librispeech/$s.parquet"; done
for i in 0 1 2 3 4 5 6 7; do get "$L/train.clean.360/000$i.parquet" "$D/librispeech/train.clean.360-$i.parquet"; done
A=$H/datasets/diarizers-community/ami/resolve/main/sdm
for i in 0 1 2; do for s in test validation; do get "$A/$s-0000$i-of-00003.parquet" "$D/ami/$s-$i.parquet"; done; done
for i in $(seq -f %05g 0 18); do get "$A/train-$i-of-00019.parquet" "$D/ami/train-$i.parquet"; done
P=$H/datasets/MLCommons/peoples_speech/resolve/main
for i in 0 1 2 3; do get "$P/test/test-0000$i-of-00008.parquet" "$D/peoples/test-$i.parquet"; done
get "$P/validation/validation-00000-of-00005.parquet" "$D/peoples/validation-0.parquet"
for i in 200 300 400 500 600 700; do get "$P/clean/train-00$i-of-00804.parquet" "$D/peoples/train-$i.parquet"; done
get https://www.openslr.org/resources/28/rirs_noises.zip "$D/rirs/rirs_noises.zip"
get https://www.openslr.org/resources/17/musan.tar.gz "$D/musan/musan.tar.gz"
get https://www.openslr.org/resources/155/SBCSAE.tar.gz "$D/sbcsae/SBCSAE.tar.gz"
get $H/datasets/mispeech/speechocean762/resolve/main/data/test-00000-of-00001.parquet "$D/speechocean/test.parquet"
get $H/datasets/mispeech/speechocean762/resolve/main/data/train-00000-of-00001.parquet "$D/speechocean/train.parquet"
get $H/datasets/ashraq/esc50/resolve/main/data/train-00000-of-00002-2f1ab7b824ec751f.parquet "$D/esc50/0.parquet"
get $H/datasets/ashraq/esc50/resolve/main/data/train-00001-of-00002-27425e5c1846b494.parquet "$D/esc50/1.parquet"

if [ -z "$CHECK" ]; then  # real people saying the word and similar ones
  L=$H/datasets/openslr/librispeech_asr/resolve/main/all; W="python3 $HERE/scan_words.py"
  $W "$D/words" ls-test.clean $L/test.clean/ %04d.parquet 1;             $W "$D/words" ls-test.other $L/test.other/ %04d.parquet 1
  $W "$D/words" ls-validation.clean $L/validation.clean/ %04d.parquet 1; $W "$D/words" ls-validation.other $L/validation.other/ %04d.parquet 1
  $W "$D/words" ls-train.clean.100 $L/train.clean.100/ %04d.parquet 14;  $W "$D/words" ls-train.clean.360 $L/train.clean.360/ %04d.parquet 48
  $W "$D/words" ls-train.other.500 $L/train.other.500/ %04d.parquet 64
  $W "$D/words" ps-clean $P/clean/ train-%05d-of-00804.parquet 300
  for i in 0 1 2 3 4 5; do f=train-0000$i-of-00006.parquet
    get $H/datasets/parler-tts/mls-eng-10k-tags_tagged_10k_generated/resolve/main/data/$f "$D/mls10k/$f"; done
  python3 "$HERE/fetch_readers.py" "$D"
fi
