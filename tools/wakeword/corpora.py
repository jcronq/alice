"""Turns the downloaded corpora into flat stores of 16 kHz mono int16, one per corpus and split.

    python corpora.py NAME [NAME ...] --data DATA --out AUDIO
    NAME: librispeech ami peoples dipco sbcsae musan rirs words kids household

A store is NAME-SPLIT.bin and NAME-SPLIT.jsonl (offset, length, recording, speaker, text).  Recordings and speakers
stay whole: what is in a test store is nowhere in a training store.  Utterances whose transcript has the wake word are
left out of the training stores and marked in the others.  The corpora are downloads, so nothing here runs a file from
them: they are only decoded."""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import words  # noqa: E402

RATE = 16000
WAKE = re.compile(r"\b(alice|alyce|alyss|alis)('s)?\b", re.I)


def pcm(b, start: int = 0, stop: int | None = None) -> np.ndarray:
    import soundfile as sf
    from scipy.signal import resample_poly

    x, r = sf.read(io.BytesIO(b) if isinstance(b, bytes) else b, dtype="float32", always_2d=True, start=start, stop=stop)
    x = x.mean(1)
    if r != RATE:
        g = np.gcd(r, RATE)
        x = resample_poly(x, RATE // g, r // g)
    return np.clip(np.rint(x * 32767), -32768, 32767).astype(np.int16)


class Store:
    def __init__(self, out: Path, name: str):
        self.b, self.j = open(out / f"{name}.bin", "wb"), open(out / f"{name}.jsonl", "w")
        self.off, self.name = 0, name

    def add(self, x: np.ndarray, **meta):
        x.tofile(self.b)
        self.j.write(json.dumps(dict(off=self.off, n=len(x), **meta)) + "\n")
        self.off += len(x)

    def close(self):
        self.b.close()
        self.j.close()
        print(f"{self.name}: {self.off / RATE / 3600:.1f} h", flush=True)


def share(key: str, n: int = 100) -> int:
    """0..n-1, always the same for a key."""
    return zlib.crc32(key.encode()) % n


def rows(path: Path, cols: list[str]):
    import pyarrow.parquet as pq

    p = pq.ParquetFile(path)
    for b in p.iter_batches(batch_size=16, columns=cols):
        yield from b.to_pylist()


def held_out_libri(data: Path) -> set[str]:
    """LibriTTS readers whose synthetic voice is held out: their own recordings stay out of the training too."""
    m = "en_US-libritts-high"
    c = json.loads((data / "piper" / f"{m}.onnx.json").read_text())
    return {n.lstrip("p") for n, i in c["speaker_id_map"].items() if words.piper_split(m, i, c["num_speakers"]) != "train"}


def librispeech(data: Path, out: Path):
    held = held_out_libri(data)
    for split, files in (("train", "train.clean.360-*"), ("val", "validation.clean"), ("test", "test.*")):
        s = Store(out, f"librispeech-{split}")
        for f in sorted((data / "librispeech").glob(f"{files}.parquet")):
            for r in rows(f, ["audio", "text", "speaker_id"]):
                wake, spk = bool(WAKE.search(r["text"])), str(r["speaker_id"])
                if split == "train" and (wake or spk in held):
                    continue
                s.add(pcm(r["audio"]["bytes"]), rec=spk, wake=wake, text=r["text"].lower())
        s.close()


def ami(data: Path, out: Path):
    """The corpus's own split into meetings with separate people.  One microphone on the table, whole meetings."""
    for split, files in (("train", "train-*"), ("val", "validation-*"), ("test", "test-*")):
        s = Store(out, f"ami-{split}")
        for f in sorted((data / "ami").glob(f"{files}.parquet")):
            import pyarrow.parquet as pq

            p = pq.ParquetFile(f)
            for g in range(p.num_row_groups):
                c = p.read_row_group(g, columns=["audio"]).column("audio")
                for a in c:
                    a = a.as_py()
                    x = pcm(a["bytes"])
                    s.add(x, rec=(a.get("path") or f"{f.stem}-{g}"))
        s.close()


def peoples(data: Path, out: Path):
    seen: set[str] = set()
    for split, files in (("train", "train-*"), ("val", "validation-*"), ("test", "test-*")):
        s = Store(out, f"peoples-{split}")
        for f in sorted((data / "peoples").glob(f"{files}.parquet")):
            for r in rows(f, ["audio", "text", "id"]):
                rec = re.split(r"_(?:DOT|SLASH)_|/", r["id"])[0]
                wake = bool(WAKE.search(r["text"]))
                if split == "train":
                    seen.add(rec)
                if (split == "train" and wake) or (split != "train" and rec in seen):
                    continue
                s.add(pcm(r["audio"]["bytes"]), rec=rec, wake=wake, text=r["text"].lower())
        s.close()


def dipco(data: Path, out: Path):
    """Test only.  U01 and U03: the first microphone of two of the five arrays in the room."""
    for u in ("U01", "U03"):
        s = Store(out, f"dipco{u[1:]}-test")
        for f in sorted((data / "dipco").rglob(f"*_{u}.CH1.wav")):
            s.add(pcm(f), rec=f.stem)
        s.close()


def sbcsae(data: Path, out: Path):
    """Test only: its licence (CC BY-ND) does not matter for measuring, nothing derived from it is passed on."""
    s = Store(out, "sbcsae-test")
    with tarfile.open(data / "sbcsae" / "SBCSAE.tar.gz", "r|gz") as t:
        for m in t:
            if m.isfile() and m.name.lower().endswith((".wav", ".flac")) and "/._" not in m.name:
                s.add(pcm(t.extractfile(m).read()), rec=Path(m.name).stem)
    s.close()


def musan(data: Path, out: Path):
    """Files are held out whole: 80 in 100 train, 5 validation, 15 test."""
    st = {(k, s): Store(out, f"musan_{k}-{s}") for k in ("noise", "music", "speech") for s in words.SPLITS}
    with tarfile.open(data / "musan" / "musan.tar.gz", "r|gz") as t:
        for m in t:
            p = Path(m.name)
            if m.isfile() and p.suffix == ".wav" and not p.name.startswith("._"):
                k, h = p.parts[1], share(p.stem)
                x = pcm(t.extractfile(m).read())
                st[k, "train" if h < 80 else "val" if h < 85 else "test"].add(x, rec=p.stem)
    for s in st.values():
        s.close()


def rirs(data: Path, out: Path):
    """Simulated rooms for training and validation, measured ones for the test."""
    st = {s: Store(out, f"rirs-{s}") for s in words.SPLITS}
    with zipfile.ZipFile(data / "rirs" / "rirs_noises.zip") as z:
        for n in sorted(z.namelist()):
            if not n.endswith(".wav"):
                continue
            if "simulated_rirs/" in n:
                h = share(n, 1000)  # 60,000 of them: a sixth is plenty; whole rooms go to one side
                if h < 160:
                    r = share("/".join(n.split("/")[-3:-1]) + n.split("/")[-1].split("-")[0])
                    x = pcm(z.read(n))[: RATE * 2]
                    st["val" if r < 5 else "train"].add(x, rec=n)
            elif "real_rirs_isotropic_noises/" in n and "noise" not in n.split("/")[-1].lower():
                x = pcm(z.read(n))
                d = int(np.argmax(np.abs(x)))
                st["test"].add(x[max(0, d - 16) : d + RATE * 2], rec=n)
    for s in st.values():
        s.close()


def spoken(data: Path, out: Path):
    """The utterances that scan_words.py and fetch_readers.py found: real people saying the wake word and the similar ones.
    Readers are LibriVox readers with the same numbers in LibriSpeech and MLS.  Training: LibriSpeech's train.clean.360,
    and three in five MLS readers.  Everybody else is validation or test."""
    held, tr360 = held_out_libri(data), set()
    items = []
    for f in sorted((data / "words").glob("*.jsonl")):
        items += [json.loads(x) for x in open(f)]
    for f in sorted((data / "librispeech").glob("train.clean.360-*.parquet")):
        import pyarrow.parquet as pq

        tr360 |= {str(v) for v in pq.read_table(f, columns=["speaker_id"]).column("speaker_id").to_pylist()}
    tr360 |= {i["spk"] for i in items if i["src"] == "ls-train.clean.360"}
    fixed = {i["spk"]: "test" for i in items if i["src"].startswith("ls-") and "360" not in i["src"]}
    fixed |= {i["spk"]: "val" for i in items if i["src"] in ("ls-train.clean.100", "ls-validation.clean", "ls-validation.other")}
    st, seen = {s: Store(out, f"words-{s}") for s in words.SPLITS}, set()
    for i in items:
        spk, h = i["spk"], share("spk" + i["spk"])
        split = fixed.get(spk) or ("train" if spk in tr360 or h < 60 else "val" if h < 70 else "test")
        if split == "train" and spk in held or i["id"] in seen:
            continue
        seen.add(i["id"])
        st[split].add(pcm(data / "words" / i["src"] / f"{i['id']}.flac"), rec=spk, src=i["src"], words=i["words"], text=i["text"].lower())
    for s in st.values():
        s.close()


def kids(data: Path, out: Path):
    """Test only.  speechocean762 (CC BY 4.0): children of up to 12 reading English, all with Mandarin as their first
    language."""
    s = Store(out, "kids-test")
    for f in sorted((data / "speechocean").glob("*.parquet")):
        for r in rows(f, ["audio", "text", "speaker", "age"]):
            if int(r["age"]) <= 12:
                wake = bool(WAKE.search(r["text"]))
                s.add(pcm(r["audio"]["bytes"]), rec=f"kid{r['speaker']}", wake=wake, age=int(r["age"]), src="kids",
                      words=["alice"] if wake else [], text=r["text"].lower())  # fmt: skip
    s.close()


def household(data: Path, out: Path):
    """Test only.  From ESC-50 (CC BY-NC, used for measuring and nothing else): crying babies, and things with a motor."""
    st = {"cry": ("crying_baby",), "motor": ("vacuum_cleaner", "washing_machine", "engine")}
    st = {Store(out, f"{k}-test"): v for k, v in st.items()}
    for f in sorted((data / "esc50").glob("*.parquet")):
        for r in rows(f, ["audio", "category", "filename"]):
            for s, v in st.items():
                if r["category"] in v:
                    x = pcm(r["audio"]["bytes"])
                    if np.abs(x).max() > 300:
                        s.add(x, rec=r["filename"])
    for s in st:
        s.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("names", nargs="+")
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    for n in a.names:
        {"librispeech": librispeech, "ami": ami, "peoples": peoples, "dipco": dipco, "sbcsae": sbcsae, "musan": musan,
         "rirs": rirs, "words": spoken, "kids": kids, "household": household}[n](a.data, a.out)  # fmt: skip
