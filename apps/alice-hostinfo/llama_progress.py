"""llama-server prompt-processing progress, from journal METADATA lines.

llama.cpp build 13262's `/slots` only exposes tokens *queued so far*
during prompt processing, so a UI reading it sees the "total" grow in
n_batch chunks. The server does log enough to recover the real total:

    slot       select: id  0 | task -1 | selected slot by LCP similarity, f_sim_best = 0.997 (> 0.100 thold), f_keep = 1.000
    slot launch_slot_: id  0 | task 270938 | processing task, is_child = 0
    slot print_timing: id  0 | task 270938 | prompt processing, n_tokens =  13914, progress = 0.03, t =  19.72 s / 705.54 tokens per second
    slot print_timing: id  0 | task 270938 | n_gen =  23626, tg =  47.27 t/s, tg_3s =  46.60 t/s
    slot print_timing: id  0 | task 270938 |        eval time =  505398.47 ms / 23887 tokens (...)
    slot      release: id  0 | task 270938 | stop processing: n_tokens = 92687, truncated = 0

Observed semantics (backtested against finished tasks on aimax1):
  * `n_tokens` on the prompt-processing line counts tokens evaluated by
    THIS task — the cached prefix is excluded.
  * `progress` = (cached + n_tokens) / total, rounded to 2 decimals.
  * exact prompt total = release `n_tokens` − generated (`eval time` N).
  * LCP select: cached ≈ f_keep × the slot's previous size (last release
    n_tokens on that slot). LRU selects can still restore a large prefix
    from the host-RAM prompt cache, so the cache is NOT assumed zero —
    `estimate_total` solves for (cache, total) jointly.

PRIVACY INVARIANT (hard, from Jason): metadata only. Every journal line
is matched against the strict, fully-anchored regexes below; a line that
doesn't match is dropped without being stored, logged, or inspected
further. Only integers / floats extracted by those regexes are kept.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Iterable

import llama_cache

# `progress` is printed with 2 decimals → true value within ±0.005.
# A hair of slack for float noise in the printf.
PROGRESS_HALF_STEP = 0.0055
MAX_TASKS = 64
MAX_SAMPLES_PER_TASK = 400
DONE_TTL_S = 15 * 60
# ~20k lines ≈ 6-8 h of a busy server — enough for the cache panel's
# 30-task history + 1 h eviction counts after a hostinfo restart.
JOURNAL_BACKFILL_LINES = int(os.environ.get("ALICE_HOSTINFO_LLAMA_BACKFILL", "20000"))
RESTART_BACKOFF_S = 5.0


def _units_from_env() -> list[tuple[int, str]]:
    raw = os.environ.get(
        "ALICE_HOSTINFO_LLAMA_UNITS",
        "8033=llama-server.service,8034=llama-server-q4base.service",
    )
    out: list[tuple[int, str]] = []
    for part in raw.split(","):
        port, _, unit = part.strip().partition("=")
        if port.isdigit() and re.fullmatch(r"[A-Za-z0-9@._-]+", unit or ""):
            out.append((int(port), unit))
    return out


# ─── strict line regexes (journalctl -o short-unix) ───
#
# `<unix_ts> <host> <ident>[pid]: <llama_ts> I slot <fn>: id N | task T | ...`
_PFX = r"^(?P<ts>\d+\.\d+) \S+ \S+: [\d.]+ I slot +"
_ID = r": id +(?P<slot>\d+) \| task "

RE_SELECT = re.compile(
    _PFX + r"select" + _ID + r"-?\d+ \| selected slot by "
    r"(?:LCP similarity, f_sim_best = (?P<fsim>[\d.]+) \(> [\d.]+ thold\), f_keep = (?P<fkeep>[\d.]+)"
    r"|LRU, n_tokens = (?P<lru_n>\d+), t_last = -?\d+"
    r"|id \(\d+\))$"
)
RE_LAUNCH = re.compile(
    _PFX + r"launch_slot_" + _ID + r"(?P<task>\d+) \| processing task, is_child = \d+$"
)
RE_PP = re.compile(
    _PFX + r"print_timing" + _ID + r"(?P<task>\d+) \| prompt processing, "
    r"n_tokens = +(?P<n>\d+), progress = (?P<p>[\d.]+), "
    r"t = +(?P<t>[\d.]+) s / +(?P<tps>[\d.]+) tokens per second$"
)
RE_GEN = re.compile(
    _PFX + r"print_timing" + _ID + r"(?P<task>\d+) \| n_gen = +(?P<n_gen>\d+), "
    r"tg = +(?P<tg>[\d.]+) t/s(?:, tg_3s = +[\d.]+ t/s)?$"
)
RE_EVAL = re.compile(
    _PFX + r"print_timing" + _ID + r"(?P<task>\d+) \| +(?P<kind>prompt eval|eval) time = +(?P<ms>[\d.]+) ms / +(?P<n>\d+) tokens "
    r"\( *[\d.]+ ms per token, +[\d.]+ tokens per second\)$"
)
RE_RELEASE = re.compile(
    _PFX + r"release" + _ID + r"(?P<task>\d+) \| stop processing: n_tokens = (?P<n>\d+), truncated = \d+$"
)


# ─── estimator (pure) ───


def _interval_for_cache(samples: list[tuple[int, float]], c: float) -> tuple[float, float]:
    """Total-token interval consistent with every sample given cache c."""
    d = PROGRESS_HALF_STEP
    n_last = max(n for n, _ in samples)
    lo = float(n_last + c)
    hi = math.inf
    for n, p in samples:
        lo = max(lo, (c + n) / (p + d))
        if p > d:
            hi = min(hi, (c + n) / (p - d))
    return lo, hi


def _interval_joint(samples: list[tuple[int, float]]) -> tuple[float, float]:
    """Total-token interval with the cache c ≥ 0 unknown.

    Feasible iff for all i, j:  (p_i−d)·T − n_i ≤ (p_j+d)·T − n_j  and
    (p_j+d)·T − n_j ≥ 0. Each is linear in T, so the result is a range.
    """
    d = PROGRESS_HALF_STEP
    lo = float(max(n for n, _ in samples))
    hi = math.inf
    # Thin to keep the pairwise pass cheap on 400-sample tasks.
    pts = samples if len(samples) <= 60 else samples[:: max(1, len(samples) // 60)] + [samples[-1]]
    for n_j, p_j in pts:
        lo = max(lo, n_j / (p_j + d))
    for n_i, p_i in pts:
        for n_j, p_j in pts:
            a = p_i - p_j - 2 * d
            b = n_i - n_j
            if a > 0:
                hi = min(hi, b / a)
            elif a < 0:
                lo = max(lo, b / a)
            elif b < 0:
                return (1.0, 0.0)
    return lo, hi


def _cache_at(samples: list[tuple[int, float]], total: float) -> float:
    d = PROGRESS_HALF_STEP
    c_lo = max([0.0] + [(p - d) * total - n for n, p in samples])
    c_hi = min((p + d) * total - n for n, p in samples)
    return max(0.0, (c_lo + max(c_lo, c_hi)) / 2)


def estimate_total(
    samples: Iterable[tuple[int, float]], cache_hint: int | None = None
) -> dict[str, Any] | None:
    """Estimate the prompt's total token count from (n_tokens, progress)
    samples. Returns {total, lo, hi, cache, method} or None.

    `lo`/`hi` are always the cache-agnostic (joint) bounds — the honest
    uncertainty. The point estimate uses the LCP cache hint when it is
    consistent with every sample (it can be consistent-but-wrong when the
    prefix was restored from the RAM cache, hence the joint bounds), else
    the joint midpoint. None until bounded (typically the 2nd sample).
    """
    pts = [(int(n), float(p)) for n, p in samples if 0 < float(p) <= 1.0 and int(n) >= 0]
    if not pts:
        return None
    jlo, jhi = _interval_joint(pts)
    if jlo > jhi:
        return None  # samples inconsistent with the model — say nothing
    if cache_hint is not None and cache_hint >= 0:
        lo, hi = _interval_for_cache(pts, float(cache_hint))
        if lo <= hi and math.isfinite(hi):
            total = (lo + hi) / 2
            return {
                "total": int(round(total)),
                "lo": int(math.floor(jlo)),
                "hi": int(math.ceil(jhi)) if math.isfinite(jhi) else None,
                "cache": int(cache_hint),
                "method": "cache-hint",
            }
    if not math.isfinite(jhi):
        return None
    total = (jlo + jhi) / 2
    return {
        "total": int(round(total)),
        "lo": int(math.floor(jlo)),
        "hi": int(math.ceil(jhi)),
        "cache": int(round(_cache_at(pts, total))),
        "method": "joint",
    }


def eta_seconds(samples: list[tuple[int, float, float, float]], cache: int, total: int) -> float | None:
    """Seconds of prompt processing left.

    Prompt eval slows as the context grows (attention cost ∝ position), so
    model per-token time as τ(pos) = α + β·pos, i.e. elapsed
    t(n) = t0 + α·n + β·(cache·n + n²/2), least-squares over the task's
    samples, then integrate τ from the current position to `total`. Falls
    back to the recent flat rate when the fit is unusable."""
    if not samples:
        return None
    last = samples[-1]
    cur = cache + last[0]
    remaining = max(0, total - cur)
    pts = samples[1:] if len(samples) > 4 else samples  # 1st chunk carries setup time
    if len(pts) >= 4 and pts[-1][0] > pts[0][0]:
        fit = _lstsq3([(1.0, float(n), cache * n + n * n / 2.0) for n, *_ in pts], [s[2] for s in pts])
        if fit is not None:
            _, alpha, beta = fit
            tau_now = alpha + beta * cur
            if alpha > 0 and beta >= 0 and tau_now > 0:
                return remaining * (alpha + beta * (cur + total) / 2.0)
            # Fit unusable (noise) — fall through to flat rate.
    win = [s for s in samples if s[2] >= last[2] - 30.0]
    if len(win) >= 2 and win[-1][2] > win[0][2] and win[-1][0] > win[0][0]:
        return remaining * (win[-1][2] - win[0][2]) / (win[-1][0] - win[0][0])
    return remaining / last[3] if last[3] > 0 else None


def _lstsq3(X: list[tuple[float, float, float]], y: list[float]) -> tuple[float, float, float] | None:
    """Tiny 3-parameter least squares via normal equations (scaled)."""
    sx = [max(1e-12, max(abs(r[i]) for r in X)) for i in range(3)]
    Xs = [tuple(r[i] / sx[i] for i in range(3)) for r in X]
    A = [[sum(r[i] * r[j] for r in Xs) for j in range(3)] for i in range(3)]
    bv = [sum(r[i] * yy for r, yy in zip(Xs, y)) for i in range(3)]
    M = [A[i] + [bv[i]] for i in range(3)]
    for c in range(3):
        piv = max(range(c, 3), key=lambda r: abs(M[r][c]))
        if abs(M[piv][c]) < 1e-12:
            return None
        M[c], M[piv] = M[piv], M[c]
        for r in range(3):
            if r != c:
                f = M[r][c] / M[c][c]
                M[r] = [M[r][k] - f * M[c][k] for k in range(4)]
    return tuple(M[i][3] / M[i][i] / sx[i] for i in range(3))  # type: ignore[return-value]


# ─── tracker ───


class LlamaProgress:
    """Per-(port, slot, task) state built from journal metadata lines."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._tasks: OrderedDict[tuple[int, int, int], dict[str, Any]] = OrderedDict()
        self._pending_select: dict[tuple[int, int], dict[str, Any]] = {}
        self._slot_size: dict[tuple[int, int], int] = {}
        self.units: dict[int, dict[str, Any]] = {}
        # KV / prompt-cache bookkeeping (llama_cache.py) rides this follower.
        self.cache = llama_cache.LlamaCacheLog()

    # -- ingest --

    def feed(self, port: int, line: str) -> bool:
        """Parse one journal line. Returns True when it was a known
        metadata line. Anything else is discarded unread."""
        line = line.rstrip("\n")
        hit = llama_cache.match(line)
        if hit is not None:
            with self._lock:
                self.cache.apply(port, hit[0], hit[1])
                self.units.setdefault(port, {})["last_line_ts"] = float(hit[1].group("ts"))
            return True
        if " I slot " not in line:
            return False
        for rx, fn in (
            (RE_PP, self._on_pp),
            (RE_GEN, self._on_gen),
            (RE_SELECT, self._on_select),
            (RE_LAUNCH, self._on_launch),
            (RE_EVAL, self._on_eval),
            (RE_RELEASE, self._on_release),
        ):
            m = rx.match(line)
            if m:
                with self._lock:
                    fn(port, m)
                    u = self.units.setdefault(port, {})
                    u["last_line_ts"] = float(m.group("ts"))
                return True
        return False

    def _task(self, port: int, m: re.Match[str], create: bool = True) -> dict[str, Any] | None:
        key = (port, int(m.group("slot")), int(m.group("task")))
        t = self._tasks.get(key)
        if t is None and create:
            t = self._tasks[key] = {
                "port": port,
                "slot": key[1],
                "task": key[2],
                "phase": "queued",
                "started_ts": float(m.group("ts")),
                "samples": [],
                "select": None,
            }
            while len(self._tasks) > MAX_TASKS:
                self._tasks.popitem(last=False)
        if t is not None:
            t["updated_ts"] = float(m.group("ts"))
        return t

    def _on_select(self, port: int, m: re.Match[str]) -> None:
        slot = int(m.group("slot"))
        prev = self._slot_size.get((port, slot))
        sel: dict[str, Any] = {"prev_slot_tokens": prev}
        if m.group("fkeep") is not None:
            sel.update(kind="lcp", f_sim_best=float(m.group("fsim")), f_keep=float(m.group("fkeep")))
            if prev:
                # Observed: cached prefix = f_keep·prev − 1 (the slot's
                # last token is re-evaluated).
                sel["cache_hint"] = max(0, int(round(sel["f_keep"] * prev)) - 1)
        elif m.group("lru_n") is not None:
            sel.update(kind="lru", f_sim_best=None, f_keep=None)
            lru_n = int(m.group("lru_n"))
            sel["prev_slot_tokens"] = lru_n  # what the slot actually held
            if lru_n:
                self._slot_size[(port, slot)] = lru_n
        else:
            sel.update(kind="id", f_sim_best=None, f_keep=None)
        self._pending_select[(port, slot)] = sel
        self.cache.on_select(port, slot, sel, float(m.group("ts")),
                             int(m.group("lru_n")) if m.group("lru_n") is not None else None)

    def _on_launch(self, port: int, m: re.Match[str]) -> None:
        t = self._task(port, m)
        assert t is not None
        t["select"] = self._pending_select.pop((port, t["slot"]), None)
        if t["phase"] == "queued":
            t["phase"] = "prompt"

    def _on_pp(self, port: int, m: re.Match[str]) -> None:
        t = self._task(port, m)
        assert t is not None
        sample = (int(m.group("n")), float(m.group("p")), float(m.group("t")), float(m.group("tps")))
        # Journal restarts replay backfill — keep samples monotonic in t.
        if t["samples"] and sample[2] <= t["samples"][-1][2]:
            return
        t["samples"].append(sample)
        if t["phase"] != "done":
            t["phase"] = "prompt"
        if len(t["samples"]) > MAX_SAMPLES_PER_TASK:
            del t["samples"][1 : len(t["samples"]) - MAX_SAMPLES_PER_TASK + 1]
        t["pp_last_ts"] = float(m.group("ts"))

    def _on_gen(self, port: int, m: re.Match[str]) -> None:
        t = self._task(port, m)
        assert t is not None
        if t["phase"] != "done":
            t["phase"] = "generating"
        t["n_gen"] = int(m.group("n_gen"))
        t["tg_tps"] = float(m.group("tg"))

    def _on_eval(self, port: int, m: re.Match[str]) -> None:
        t = self._task(port, m)
        assert t is not None
        if m.group("kind") == "eval":
            t["n_gen_final"] = int(m.group("n"))
            t["eval_ms"] = float(m.group("ms"))
        else:
            t["prompt_eval_tokens"] = int(m.group("n"))
            t["prompt_eval_ms"] = float(m.group("ms"))

    def _on_release(self, port: int, m: re.Match[str]) -> None:
        n = int(m.group("n"))
        self._slot_size[(port, int(m.group("slot")))] = n
        t = self._task(port, m)
        assert t is not None
        t["phase"] = "done"
        t["release_n_tokens"] = n
        t["done_ts"] = float(m.group("ts"))
        gen = t.get("n_gen_final")
        if gen is not None:
            t["prompt_total_exact"] = n - gen
        self.cache.on_release(port, t, n, t["done_ts"])

    # -- view --

    @staticmethod
    def task_view(t: dict[str, Any], now: float) -> dict[str, Any]:
        sel = t.get("select") or {}
        samples = t["samples"]
        last = samples[-1] if samples else None
        est = estimate_total([(s[0], s[1]) for s in samples], sel.get("cache_hint")) if samples else None
        exact = t.get("prompt_total_exact")
        total = exact if exact is not None else (est["total"] if est else None)
        cache = None
        if est is not None:
            cache = est["cache"]
        elif exact is not None and t.get("prompt_eval_tokens") is not None:
            cache = max(0, exact - t["prompt_eval_tokens"] + 1)
        done_tokens = None
        tps_recent = None
        eta_s = None
        if last is not None:
            done_tokens = last[0] + (cache or 0)
            if total:
                done_tokens = min(total, done_tokens)
            win = [s for s in samples if s[2] >= last[2] - 30.0]
            if len(win) >= 2 and win[-1][2] > win[0][2]:
                tps_recent = (win[-1][0] - win[0][0]) / (win[-1][2] - win[0][2])
            elif last[3] > 0:
                tps_recent = last[3]
            if t["phase"] == "prompt" and total:
                eta = eta_seconds(samples, cache or 0, total)
                if eta is not None:
                    # The newest line is (now − its ts) old; count that in.
                    eta_s = max(0.0, eta - max(0.0, now - t.get("pp_last_ts", now)))
        progress = last[1] if last else None
        approx = exact is None and (
            est is None or (progress or 0) < 0.10 or est["hi"] is None
            or (est["hi"] - est["lo"]) > 0.05 * max(1, est["total"])
        )
        return {
            "port": t["port"],
            "slot": t["slot"],
            "task": t["task"],
            "phase": t["phase"],
            "n_tokens": last[0] if last else None,
            "progress": progress,
            "done_tokens": done_tokens,
            "est_total": total,
            "est_total_lo": exact if exact is not None else (est["lo"] if est else None),
            "est_total_hi": exact if exact is not None else (est["hi"] if est else None),
            "est_method": "exact" if exact is not None else (est["method"] if est else None),
            "est_approx": approx,
            "cache_tokens": cache,
            "pp_tps_avg": last[3] if last else None,
            "pp_tps_recent": round(tps_recent, 1) if tps_recent else None,
            "eta_s": round(eta_s, 1) if eta_s is not None else None,
            "pp_elapsed_s": last[2] if last else None,
            "n_samples": len(samples),
            "select_kind": sel.get("kind"),
            "cache_f_sim": sel.get("f_sim_best"),
            "cache_f_keep": sel.get("f_keep"),
            "n_gen": t.get("n_gen_final", t.get("n_gen")),
            "tg_tps": t.get("tg_tps"),
            "started_ts": t.get("started_ts"),
            "updated_ts": t.get("updated_ts"),
            "age_s": round(now - t.get("updated_ts", now), 1),
        }

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = self._clock() if now is None else now
        with self._lock:
            for key in [k for k, t in self._tasks.items()
                        if t["phase"] == "done" and now - t.get("done_ts", now) > DONE_TTL_S]:
                del self._tasks[key]
            tasks = [self.task_view(t, now) for t in self._tasks.values()]
            units = {
                str(p): {
                    "unit": u.get("unit"),
                    "following": bool(u.get("following")),
                    "last_line_age_s": round(now - u["last_line_ts"], 1) if u.get("last_line_ts") else None,
                    "restarts": u.get("restarts", 0),
                }
                for p, u in sorted(self.units.items())
            }
        tasks.sort(key=lambda x: (x["phase"] == "done", -(x["updated_ts"] or 0)))
        return {"ok": True, "now": now, "units": units, "tasks": tasks}

    def cache_snapshot(self, now: float | None = None) -> dict[str, Any]:
        """KV occupancy / RAM prompt-cache events / per-task cache hits
        (llama_cache.py). Numbers only."""
        now = self._clock() if now is None else now
        with self._lock:
            live = [(p, t) for (p, _s, _t), t in self._tasks.items()]
            ports = self.cache.snapshot(now, live)
            for p in self.units:
                ports.setdefault(str(p), None)
        return {"ok": True, "now": now, "ports": {k: v for k, v in ports.items() if v is not None},
                "following": {str(p): bool(u.get("following")) for p, u in sorted(self.units.items())}}

    # -- journal followers --

    def _follow(self, port: int, unit: str, stop: threading.Event) -> None:
        first = True
        while not stop.is_set():
            cmd = ["journalctl", "-u", unit, "-f", "-o", "short-unix", "--no-pager",
                   "-n", str(JOURNAL_BACKFILL_LINES if first else 200)]
            first = False
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        text=True, errors="replace", bufsize=1)
            except Exception:
                proc = None
            if proc is not None and proc.stdout is not None:
                with self._lock:
                    self.units[port]["following"] = True
                for line in proc.stdout:
                    if stop.is_set():
                        break
                    self.feed(port, line)
                    line = ""  # drop the reference; nothing else keeps it
                proc.kill()
                proc.wait()
            with self._lock:
                self.units[port]["following"] = False
                self.units[port]["restarts"] = self.units[port].get("restarts", 0) + 1
            stop.wait(RESTART_BACKOFF_S)

    def start(self, units: list[tuple[int, str]] | None = None) -> threading.Event:
        stop = threading.Event()
        for port, unit in units if units is not None else _units_from_env():
            with self._lock:
                self.units.setdefault(port, {})["unit"] = unit
            threading.Thread(target=self._follow, args=(port, unit, stop),
                             name=f"llama-journal-{port}", daemon=True).start()
        return stop
