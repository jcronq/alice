"""llama-server KV / prompt-cache bookkeeping, from journal METADATA lines.

Fed by the same journal follower as llama_progress.py (one follower per
unit — this module only adds regexes + state). Backs
`GET /api/v1/llama/cache`, which the console's Inference-tab cache panel
reads: per-slot KV occupancy, RAM prompt-cache events, and a per-request
cached-vs-reprocessed history.

Line formats (llama.cpp build on aimax1, INFO verbosity; discovered by
grepping masked line shapes — see README):

    W srv         alloc:  - making room for prompt cache entry, removing oldest entry (size = 512.345 MiB)
    W srv         alloc:  - prompt state size 13000.123 MiB exceeds cache size limit 12288.000 MiB, skipping
    W srv  try_clear_id: purging slot 0 with 428632 tokens
    E srv          load: failed to restore state with size 123456789
    W slot  prompt_load: id  0 | task -1 | failed to load prompt from cache
    I slot update_promp: id  0 | task -1 | retrying prompt restore after clearing idle slots
    W slot create_check: id  0 | task 7 | erasing old context checkpoint (pos_min = 1, pos_max = 2, n_tokens = 3, size = 9.9 MiB)
    W srv        decode: failed to find free space in the KV cache, retrying with smaller batch size, off = 0, n_batch = 4096, ret = 1
    I srv  server_run_i: model loaded
    E srv    send_error: task id = 7, error: Context size has been exceeded.
    E srv    send_error: task id = 7, error: request (600000 tokens) exceeds the available context size (524288 tokens), try increasing it
    W srv          stop: cancel task, id_task = 7

NOT logged by this build at INFO: successful prompt-cache saves / loads,
the cache's total size, or its entry count. So RAM-cache usage is not
knowable exactly; the snapshot says so (`ram_cache.totals_exposed`).

Cached-vs-reprocessed per finished task is EXACT:
    prompt total  = release n_tokens − generated + 1   (the last sampled
                    token is never decoded into the KV)
    reprocessed   = `prompt eval time … / N tokens`
    cached        = total − reprocessed
(Backtested: a full reprocess gives reprocessed == total exactly.)

PRIVACY INVARIANT (hard, from Jason): metadata only. Each regex is fully
anchored and captures numbers only; non-matching lines are discarded
unread and no line text is stored.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

HISTORY_PER_PORT = 40
EVENTS_PER_PORT = 200
BIG_PROMPT_TOKENS = 20_000
BIG_MISS_CACHED_FRAC = 0.50
EVICT_LOOKBACK_S = 30 * 60

_P = r"^(?P<ts>\d+\.\d+) \S+ \S+: [\d.]+ "

RE_EVICT = re.compile(
    _P + r"W srv +alloc: +- making room for prompt cache entry, removing oldest entry "
    r"\(size = (?P<mib>[\d.]+) MiB\)$"
)
RE_OVERSIZE = re.compile(
    _P + r"W srv +alloc: +- prompt state size (?P<mib>[\d.]+) MiB exceeds cache size limit "
    r"(?P<limit>[\d.]+) MiB, skipping$"
)
RE_PURGE = re.compile(_P + r"W srv +try_clear_id: purging slot (?P<slot>\d+) with (?P<n>\d+) tokens$")
RE_LOAD_FAIL_SRV = re.compile(_P + r"E srv +load: failed to restore state with size (?P<bytes>\d+)$")
RE_LOAD_FAIL_SLOT = re.compile(
    _P + r"W slot +prompt_load: id +(?P<slot>\d+) \| task -?\d+ \| failed to load prompt from cache$"
)
RE_RESTORE_RETRY = re.compile(
    _P + r"I slot +update_promp: id +(?P<slot>\d+) \| task -?\d+ \| "
    r"retrying prompt restore after clearing idle slots$"
)
RE_CKPT_ERASE = re.compile(
    _P + r"W slot +create_check: id +(?P<slot>\d+) \| task \d+ \| erasing old context checkpoint "
    r"\(pos_min = -?\d+, pos_max = -?\d+, n_tokens = \d+, size = (?P<mib>[\d.]+) MiB\)$"
)
RE_KV_PRESSURE = re.compile(
    _P + r"W srv +decode: failed to find free space in the KV cache, retrying with smaller batch size, "
    r"off = \d+, n_batch = \d+, ret = -?\d+$"
)
RE_MODEL_LOADED = re.compile(_P + r"I srv +server_run_i: model loaded$")
RE_CTX_ERROR = re.compile(
    _P + r"E srv +send_error: task id = (?P<task>\d+), error: "
    r"(?:Context size has been exceeded\.|request \(\d+ tokens\) exceeds the available context size "
    r"\(\d+ tokens\), try increasing it)$"
)
RE_CANCEL = re.compile(_P + r"W srv +stop: cancel task, id_task = (?P<task>\d+)$")

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("evict", RE_EVICT),
    ("kv_pressure", RE_KV_PRESSURE),
    ("purge", RE_PURGE),
    ("oversize", RE_OVERSIZE),
    ("load_fail_slot", RE_LOAD_FAIL_SLOT),
    ("load_fail_srv", RE_LOAD_FAIL_SRV),
    ("restore_retry", RE_RESTORE_RETRY),
    ("ckpt_erase", RE_CKPT_ERASE),
    ("model_loaded", RE_MODEL_LOADED),
    ("ctx_error", RE_CTX_ERROR),
    ("cancel", RE_CANCEL),
)


def match(line: str) -> tuple[str, re.Match[str]] | None:
    """Pure: which cache metadata line is this, if any."""
    if " srv " not in line and " slot " not in line:
        return None
    for kind, rx in PATTERNS:
        m = rx.match(line)
        if m:
            return kind, m
    return None


def _port_state() -> dict[str, Any]:
    return {
        "slots": {},           # slot -> {tokens, source, ts, last_task, last_release_tokens}
        "history": deque(maxlen=HISTORY_PER_PORT),
        "events": {k: deque(maxlen=EVENTS_PER_PORT) for k, _ in PATTERNS},
        "last_ts": {},         # kind -> ts (journal replay guard)
        "pending": {},         # slot -> {"load_fail": ts, "restore_retry": ts}
        "task_flags": {},      # task -> "context exceeded" / "cancelled"
        "limit_mib": None,
    }


class LlamaCacheLog:
    """State only; the caller (LlamaProgress) holds the lock."""

    def __init__(self) -> None:
        self.ports: dict[int, dict[str, Any]] = {}

    def _p(self, port: int) -> dict[str, Any]:
        st = self.ports.get(port)
        if st is None:
            st = self.ports[port] = _port_state()
        return st

    # -- line events --

    def apply(self, port: int, kind: str, m: re.Match[str]) -> None:
        st = self._p(port)
        ts = float(m.group("ts"))
        # Journal follower restarts replay the tail; skip what we've seen.
        if ts <= st["last_ts"].get(kind, 0.0):
            return
        st["last_ts"][kind] = ts
        ev: dict[str, Any] = {"ts": ts}
        if kind in ("evict", "ckpt_erase"):
            ev["mib"] = float(m.group("mib"))
        if kind == "oversize":
            ev["mib"] = float(m.group("mib"))
            ev["limit_mib"] = st["limit_mib"] = float(m.group("limit"))
        if kind == "load_fail_srv":
            ev["mib"] = round(int(m.group("bytes")) / 1048576, 1)
        if "slot" in m.re.groupindex:
            ev["slot"] = int(m.group("slot"))
        if kind == "purge":
            ev["tokens"] = int(m.group("n"))
            self._set_slot(st, ev["slot"], 0, "purged", ts)
        if kind in ("ctx_error", "cancel"):
            ev["task"] = int(m.group("task"))
            st["task_flags"][ev["task"]] = "context exceeded" if kind == "ctx_error" else "cancelled"
            while len(st["task_flags"]) > 200:
                st["task_flags"].pop(next(iter(st["task_flags"])))
        if kind in ("load_fail_slot", "restore_retry"):
            st["pending"].setdefault(ev["slot"], {})[kind] = ts
        if kind == "model_loaded":
            # Fresh process: KV empty, RAM cache empty, slot count may differ.
            st["slots"].clear()
        st["events"][kind].append(ev)

    @staticmethod
    def _set_slot(st: dict[str, Any], slot: int, tokens: int, source: str, ts: float, **extra: Any) -> None:
        cur = st["slots"].setdefault(slot, {})
        cur.update(tokens=tokens, source=source, ts=ts, **extra)

    # -- hooks from LlamaProgress --

    def on_select(self, port: int, slot: int, sel: dict[str, Any], ts: float, lru_n: int | None) -> None:
        st = self._p(port)
        if lru_n is not None:
            self._set_slot(st, slot, lru_n, "select (LRU)", ts)

    def on_release(self, port: int, t: dict[str, Any], n_tokens: int, ts: float) -> None:
        st = self._p(port)
        self._set_slot(st, t["slot"], n_tokens, "release", ts,
                       last_task=t["task"], last_release_tokens=n_tokens)
        row = self.task_row(port, t, now=ts)
        hist: deque[dict[str, Any]] = st["history"]
        for i, old in enumerate(hist):
            if old["task"] == row["task"] and old["slot"] == row["slot"]:
                hist[i] = row
                break
        else:
            hist.append(row)

    # -- views --

    def task_row(self, port: int, t: dict[str, Any], now: float) -> dict[str, Any]:
        """Cached-vs-reprocessed summary for one task (done or in flight)."""
        st = self._p(port)
        sel = t.get("select") or {}
        done = t.get("phase") == "done"
        gen = t.get("n_gen_final")
        pe = t.get("prompt_eval_tokens")
        total = cached = reprocessed = None
        exact = False
        if done and t.get("release_n_tokens") is not None and gen is not None and pe is not None:
            total = max(pe, t["release_n_tokens"] - gen + 1)
            reprocessed = pe
            cached = total - pe
            exact = True
        elif t.get("samples"):
            # In flight: the estimator's (cache, total). Approximate.
            from llama_progress import LlamaProgress  # local: avoid import cycle
            v = LlamaProgress.task_view(t, now)
            if v.get("est_total"):
                total = int(v["est_total"])
                cached = int(v.get("cache_tokens") or 0)
                reprocessed = max(0, total - cached)
        flag = st["task_flags"].get(t["task"])
        prev = sel.get("prev_slot_tokens")
        source = None  # where the cached prefix came from — HEURISTIC
        if cached and exact:
            if sel.get("kind") == "lcp":
                source = "slot"
            elif prev == 0:
                source = "ram"  # slot was empty → prefix restored from host-RAM cache
            else:
                source = "slot-or-ram"
        big_miss = bool(
            total and total > BIG_PROMPT_TOKENS and cached is not None
            and cached < BIG_MISS_CACHED_FRAC * total
        )
        row: dict[str, Any] = {
            "port": port,
            "slot": t["slot"],
            "task": t["task"],
            "phase": t.get("phase"),
            "exact": exact,
            "total": total,
            "cached": cached,
            "reprocessed": reprocessed,
            "cached_frac": round(cached / total, 4) if total and cached is not None else None,
            "n_gen": gen if gen is not None else t.get("n_gen"),
            "prompt_ms": t.get("prompt_eval_ms"),
            "gen_ms": t.get("eval_ms"),
            "started_ts": t.get("started_ts"),
            "done_ts": t.get("done_ts"),
            "release_tokens": t.get("release_n_tokens"),
            "select_kind": sel.get("kind"),
            "f_sim_best": sel.get("f_sim_best"),
            "f_keep": sel.get("f_keep"),
            "prev_slot_tokens": sel.get("prev_slot_tokens"),
            "error": flag,
            "cache_source": source,
            "big_miss": big_miss,
            "causes": self._causes(port, t, sel, total, cached) if (big_miss or (
                total and total >= 4096 and cached is not None
                and cached < BIG_MISS_CACHED_FRAC * total)) else [],
        }
        return row

    def _causes(self, port: int, t: dict[str, Any], sel: dict[str, Any],
                total: int | None, cached: int | None) -> list[dict[str, str]]:
        """Likely reasons a prompt wasn't served from cache. HEURISTIC."""
        st = self._p(port)
        start = float(t.get("started_ts") or 0.0)
        out: list[dict[str, str]] = []

        def recent(kind: str, window: float) -> list[dict[str, Any]]:
            return [e for e in st["events"][kind] if start - window <= e["ts"] <= start + 1.0]

        if recent("model_loaded", 600.0):
            out.append({"cause": "server restart", "basis": "llama-server finished loading <10 min before this task — KV + RAM cache start empty"})
        pend = st["pending"].get(t["slot"], {})
        if pend.get("load_fail_slot") and start - 5.0 <= pend["load_fail_slot"] <= start + 1.0:
            out.append({"cause": "RAM-cache restore failed", "basis": "server logged 'failed to load prompt from cache' for this slot right before the task (no room in the KV pool)"})
        kind = sel.get("kind")
        if kind == "lcp" and sel.get("f_keep") is not None and sel["f_keep"] < 0.5:
            out.append({"cause": "new prefix", "basis": f"LCP select kept only {sel['f_keep']:.0%} of the slot's previous tokens — the prompt diverged early (e.g. compression / edited history)"})
        elif kind == "lcp":
            out.append({"cause": "checkpoint rollback / new suffix", "basis": f"LCP select kept {sel.get('f_keep', 0):.0%} of the slot, but the model can only resume from a saved context checkpoint at or before the divergence"})
        elif kind in ("lru", "id"):
            prev = sel.get("prev_slot_tokens") or 0
            ev = recent("evict", EVICT_LOOKBACK_S)
            if kind == "id":
                out.append({"cause": "pinned slot", "basis": "the client pinned this slot (id_slot); its contents didn't share the prefix and no RAM-cache entry matched"})
            elif prev > 0:
                out.append({"cause": "slot evicted (LRU)", "basis": f"no slot shared this prefix; the least-recently-used slot held {prev:,} tokens of something else"})
            else:
                out.append({"cause": "no prefix match (LRU)", "basis": "no slot shared this prefix and no RAM-cache entry matched — new conversation, or a rewritten prefix (e.g. compression)"})
            if ev:
                mib = sum(e.get("mib", 0.0) for e in ev)
                out.append({"cause": "RAM cache evicting", "basis": f"{len(ev)} RAM prompt-cache entries ({mib:,.0f} MiB) were evicted in the 30 min before — this prefix may have been one of them"})
        return out

    def snapshot(self, now: float, live_tasks: list[tuple[int, dict[str, Any]]]) -> dict[str, Any]:
        ports: dict[str, Any] = {}
        for port in sorted(self.ports):
            st = self.ports[port]
            ev = st["events"]
            hour = [e for e in ev["evict"] if now - e["ts"] <= 3600]
            live = [self.task_row(port, t, now) for p, t in live_tasks if p == port and t.get("phase") != "done"]
            hist = list(st["history"])
            restarts = [e["ts"] for e in ev["model_loaded"]]
            ports[str(port)] = {
                "slots": {str(s): dict(v) for s, v in sorted(st["slots"].items())},
                "tasks": sorted(live, key=lambda r: -(r.get("started_ts") or 0))
                + sorted(hist, key=lambda r: -(r.get("done_ts") or 0)),
                "ram_cache": {
                    "totals_exposed": False,
                    "limit_mib": st["limit_mib"],
                    "evictions": [dict(e) for e in list(ev["evict"])[-30:]],
                    "evictions_1h": len(hour),
                    "evicted_mib_1h": round(sum(e["mib"] for e in hour), 1),
                    "evictions_total_seen": len(ev["evict"]),
                    "last_eviction_ts": ev["evict"][-1]["ts"] if ev["evict"] else None,
                    "oversize_skips": [dict(e) for e in list(ev["oversize"])[-10:]],
                    "restore_failures": [dict(e) for e in list(ev["load_fail_slot"])[-10:]],
                    "restore_retries": len(ev["restore_retry"]),
                    "purges": [dict(e) for e in list(ev["purge"])[-10:]],
                },
                "kv_pressure_1h": sum(1 for e in ev["kv_pressure"] if now - e["ts"] <= 3600),
                "checkpoint_erasures_1h": sum(1 for e in ev["ckpt_erase"] if now - e["ts"] <= 3600),
                "restarts": restarts[-5:],
                "errors_1h": sum(1 for e in ev["ctx_error"] if now - e["ts"] <= 3600),
            }
        return ports
