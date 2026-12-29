"""Real people saying the wake word: up to ten clips of every reader in Multilingual LibriSpeech's English (the 10,000 hour
part) whose transcript has it.

    python fetch_readers.py DATA [--each 10]

First the transcripts alone (DATA/mls10k, 1.4 GB, from parler-tts/mls-eng-10k-tags_tagged_10k_generated, whose rows are in
the order of parler-tts/mls_eng_10k), then only the blocks of sound with a hit, and of those blocks also the clips with similar
words.  Writes DATA/words/mls10k/*.flac and mls10k.jsonl, like scan_words.py.  Slow on purpose: too many requests at once and
Hugging Face answers none for a while."""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_words import RX  # noqa: E402

URL = "https://huggingface.co/datasets/parler-tts/mls_eng_10k/resolve/main/data/train-%05d-of-00317.parquet"
SHARDS = 317


def patient(fn):
    for k in range(8):
        try:
            return fn()
        except Exception as e:
            print("waiting:", repr(e)[:120], flush=True)
            time.sleep(20 * (k + 1))
    raise RuntimeError("gave up")


def main():
    import fsspec
    import pyarrow.parquet as pq

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("data", type=Path)
    p.add_argument("--each", type=int, default=10)
    p.add_argument("--similar", type=int, default=60, help="clips of each similar word")
    a = p.parse_args()
    text, spk, path = [], [], []
    for f in sorted((a.data / "mls10k").glob("train-*.parquet")):
        t = pq.read_table(f, columns=["original_text", "speaker_id", "original_path"])
        text += t.column(0).to_pylist()
        spk += [str(s) for s in t.column(1).to_pylist()]
        path += t.column(2).to_pylist()
    by: dict = {}
    for i, x in enumerate(text):
        if RX["alice"].search(x.lower()):
            by.setdefault(spk[i], []).append(i)
    rng = random.Random(1)
    want = {i for v in by.values() for i in rng.sample(v, min(a.each, len(v)))}
    print(f"{len(text)} transcripts, {len(by)} readers, {len(want)} clips", flush=True)
    out = a.data / "words" / "mls10k"
    out.mkdir(parents=True, exist_ok=True)
    have = out.with_suffix(".jsonl")
    done = {json.loads(x)["row"] for x in open(have)} if have.exists() else set()
    fs, first, seen = fsspec.filesystem("http", block_size=2**23), 0, {}
    with open(have, "a") as j:
        for s in range(SHARDS):
            f = patient(lambda s=s: fs.open(URL % s))
            q = patient(lambda f=f: pq.ParquetFile(f))
            for g in range(q.num_row_groups):
                n = q.metadata.row_group(g).num_rows
                rows = range(first, first + n)
                hits = [i for i in rows if i in want]
                if hits and not all(i in done for i in hits):
                    t = patient(lambda q=q, g=g: q.read_row_group(g, columns=["audio", "original_path", "begin_time"]))
                    if t.column("original_path").to_pylist() != path[first : first + n]:
                        raise SystemExit("the two data sets are not in the same order")
                    keep = {i: ["alice"] for i in hits}
                    for i in rows:
                        for w, r in RX.items():
                            if w != "alice" and r.search(text[i].lower()) and (i in keep or seen.get(w, 0) < a.similar):
                                seen[w] = seen.get(w, 0) + 1
                                keep.setdefault(i, []).append(w)
                    for i, ws in keep.items():
                        if i in done or (ws[0] != "alice" and RX["alice"].search(text[i].lower())):
                            continue
                        k = i - first
                        u = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{spk[i]}_{path[i].split('/')[-1].replace('.mp3', '')}_{t['begin_time'][k].as_py() * 100:.0f}")
                        (out / f"{u}.flac").write_bytes(t["audio"][k].as_py()["bytes"])
                        j.write(json.dumps(dict(id=u, src="mls10k", row=i, spk=spk[i], text=text[i], words=ws)) + "\n")
                    j.flush()
                first += n
            print(s, first, flush=True)


if __name__ == "__main__":
    main()
