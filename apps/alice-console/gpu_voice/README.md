# alice-voice-gpu — speech separation, speech emotion + laughter on the grandparents' 3070 box

Splits a 2-speaker clip into two stems on a GPU (overlap separation in
diarization), and scores arousal / valence / dominance per segment for
counselor mode's affect stage (`backend/affect.py`). Kokoro (CPU, in the console) stays the TTS
voice; this service has no TTS.

| | |
|---|---|
| Host | `grandparents-home`, `ssh aimax1 'ssh cronqj@10.200.0.2'` (WireGuard, off-site) |
| GPU | 3070 **#0** (`ALICE_VOICE_GPU`, nvidia-smi/PCI order). test ComfyUI on GPU 0 had 20 jobs in history vs 239 on GPU 1 (and prod 0 vs 570) when picked, 2026-12-20 |
| Listen | `10.200.0.2:8790` (wg-home only), user unit `alice-voice-gpu` |
| Auth | `Authorization: Bearer` + `~/.config/alice-voice/token` (600) on the box, `~/.config/alice-console/gpu-voice.token` (600) on aimax1 |
| Models | SpeechBrain `sepformer-wsj02mix` (Apache-2.0, ~0.11 GB, 8 kHz); audeering `wav2vec2-large-robust-12-ft-emotion-msp-dim` (CC-BY-NC-SA-4.0 — personal / non-commercial use only; ~1.2 GB, 16 kHz, fp16 on the card) in `~/alice-voice/models/ser` |
| Laughter | MIT `ast-finetuned-audioset-10-10-0.4593` (BSD-3-Clause, ~87 M params, fp16, ~0.35 GB download) in `~/alice-voice/models/ast` |
| Code | `~/alice-voice/app/{server.py,worker.py}`, venv `~/alice-voice/venv` (torch 2.8, speechbrain 1.1.2) |

    GET  /health                    → ok, gpu, free_mb, loaded{vram_mb, idle_s, load_s}, jobs_running
    POST /separate  multipart audio → {sr: 8000, stems: [b64 wav, b64 wav], duration_s, gen_ms, ms, cold}
    POST /emotion   multipart audio + segments (JSON [[start_s, end_s], …], ≤16; none = whole clip)
                    → {scores: [{a, v, d} | null (segment < 0.4 s)], duration_s, gen_ms, ms, cold, model}
    POST /laughter  multipart audio (≤30 s)
                    → {spans: [{s, e, p, kind: {giggle, snicker, belly, chuckle}}], max_p, speech_p, …}

- **Lazy + unload:** each model runs in its own child process (`worker.py sepformer|ser`) started
  by its first call and killed after 300 s idle (`ALICE_VOICE_IDLE_S`). Killing it returns all VRAM.
  SER needs ≥ 2500 MB free to start (`ALICE_VOICE_SER_NEED_MB`); clips ≤ 30 s.
- **SER smoke (2026-12-20, worker run once by hand, service idle):** first load 44.9 s (incl. the
  ~1.2 GB download), warm 2 segments of ~3.6 s Kokoro speech in 51 ms; "…it was humiliating"
  v 0.30 vs a calm line v 0.56. VRAM fully returned on exit.
- **Laughter (`worker.py events`):** AST AudioSet tagger over 1 s windows every 0.5 s (≤64, one batch);
  a window's laugh score is the best of Laughter / Giggle / Snicker / Belly laugh / Chuckle, vetoed when a
  cry class scores higher; windows ≥ 0.15 merge into spans. Needs ≥ 1500 MB free (`ALICE_VOICE_EVENTS_NEED_MB`).
  Offline eval (2026-12-20, scratch dir on the box, public clips only): ESC-50 laughing 31/40 caught,
  laughs spliced into TTS speech 7/10; false positives 0/120 CREMA-D emotional speech (angry / happy / sad /
  fear / disgust), 0/5 TTS speech, 2/80 ESC-50 non-speech (both crying babies → the cry veto). Warm:
  ~85 ms per 5 s clip; first load 20.7 s incl. download. The console sends the **untrimmed** clip (Silero
  cuts most of a laugh) and runs it alongside `/emotion` inside the same 2 s budget.
- **Busy:** before loading, free VRAM on the card must be ≥ 2000 MB, otherwise 503 `busy: …`.
  A CUDA OOM mid-job is also a 503 busy. One job at a time; a second caller waits ≤10 s, then busy.
- **Limits:** ≤10 MB, ≤15 s per clip; wav (stdlib) or flac/ogg (soundfile).
- **Install / update:** `apps/alice-console/gpu_voice/install.sh` (venv, files, unit, token,
  idle-gated restart, hash verify, health). Bazzite has no route to 10.200.0.2; aimax1 does.
- **Client:** `backend/gpu_voice.py` — `separate(wav) → [wav, wav]`, `emotion(wav, segs)`, `laughter(wav) → [spans]`, `health()` (+ `rtt_ms`).
  Every failure raises `GpuVoiceUnavailable` (`.busy` for 503). Per-host config:
  `ALICE_CONSOLE_GPU_VOICE_URL=http://10.200.0.2:8790` in `console.env` (unset = off).

## Measured (2026-12-20, from aimax1 over WG)

WG round trip (`/health`): 40–63 ms. Warm separation, 2-speaker mixes (Kokoro af_sarah + Qwen3 aiden):

| clip | GPU time | end-to-end from aimax1 |
|---|---|---|
| 2 s | 60–85 ms | 90–114 ms |
| 4 s | 96–108 ms | 156–164 ms |
| 6 s | 133–146 ms | 191–203 ms |
| 8 s | 177–179 ms | 241–248 ms |
| 10 s | 213–227 ms | 282–303 ms |

Cold start (first call after unload): 2.8 s end to end (2.5 s model load); 34 s the very first
time (model download). VRAM: 1184–1376 MB for the worker process after 2–10 s clips; unloading
returns all of it. Quality: SI-SNR from ~0 dB (mix) to 11–16 dB per stem
on the 10 s mix.
