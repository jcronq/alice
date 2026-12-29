"""Finds real people saying the wake word and similar ones: reads only the transcripts of a corpus on Hugging Face and
fetches the sound of the hits.

    python scan_words.py OUT NAME URL_PREFIX SHARD_FORMAT N [FIRST]     LibriSpeech, People's Speech

OUT/NAME/*.flac and OUT/NAME.jsonl (id, reader, text, the words found).  Every "Alice" is kept; CAP (environment) limits the
others.  For the far larger MLS see fetch_readers.py."""

from __future__ import annotations

import concurrent.futures as cf
import json
import os
import re
import sys

WORDS = ["alice", "alex", "alexa", "alexander", "alexis", "ellis", "elise", "alicia", "dallas", "palace", "police", "malice",
         "chalice", "allison", "at least", "a list", "a lease", "analyst", "callous", "alas", "alliance", "atlas", "allies", "alleys",
         "elsewhere", "always", "analysis", "wallace", "hollis", "phyllis", "solace", "please", "else", "hey"]  # fmt: skip
RX = {w: re.compile(r"(?<![a-z'])" + w + r"(?:'s)?(?![a-z'])") for w in WORDS}


def main():
    import fsspec
    import pyarrow.parquet as pq

    out, name, prefix, fmt, n = sys.argv[1:6]
    n, first, cap = int(n), int(sys.argv[6]) if len(sys.argv) > 6 else 0, int(os.environ.get("CAP", "40"))
    text = "text"
    fs = fsspec.filesystem("http", block_size=2**20)
    os.makedirs(f"{out}/{name}", exist_ok=True)

    def one(i):
        got, seen, rows = [], {}, 0
        try:
            with fs.open(prefix + fmt % i) as f:
                p = pq.ParquetFile(f)
                spk = "speaker_id" if "speaker_id" in p.schema_arrow.names else "id"
                for g in range(p.num_row_groups):
                    t = p.read_row_group(g, columns=[text, *dict.fromkeys([spk, "id"])]).to_pydict()
                    rows += len(t[text])
                    hits: dict = {}
                    for k, x in enumerate(t[text]):
                        for w in WORDS:
                            if not RX[w].search(x.lower()):
                                continue
                            seen[w] = seen.get(w, 0) + 1
                            if w == "alice" or seen[w] <= max(1, cap // n):
                                hits.setdefault(k, []).append(w)
                    if not hits:
                        continue
                    a = p.read_row_group(g, columns=["audio"]).column("audio")
                    for k, ws in hits.items():
                        u = re.sub(r"[^A-Za-z0-9_.-]", "_", str(t["id"][k]))[-120:]
                        with open(f"{out}/{name}/{u}.flac", "wb") as w:
                            w.write(a[k].as_py()["bytes"])
                        got.append(dict(id=u, src=name, shard=i, spk=str(t[spk][k]), text=t[text][k], words=ws))
            return i, rows, "", got
        except Exception as e:  # one shard that fails must not end the search
            return i, rows, repr(e)[:200], got

    with cf.ThreadPoolExecutor(6) as ex, open(f"{out}/{name}.jsonl", "a") as j:
        for i, rows, err, got in ex.map(one, range(first, first + n)):
            for g in got:
                j.write(json.dumps(g) + "\n")
            j.flush()
            print(i, rows, len(got), err, flush=True)


if __name__ == "__main__":
    main()
