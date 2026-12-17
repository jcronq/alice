"""Inference tab — KV / prompt-cache panel (GET /api/inference/cache).

Three views per llama-server:
  1. KV occupancy — the shared --kv-unified pool split by slot.
  2. RAM prompt cache — what this llama.cpp build logs about it.
  3. Per-request hit/miss strip — cached prefix vs reprocessed tokens.

Sources (numbers only — PRIVACY: no message content anywhere):
  * /slots, already scrubbed to a numeric allowlist by main._scrub_slot
    and held in main._INFERENCE_SLOTS_SNAPSHOT by the poll loop.
  * alice-hostinfo `GET :9621/api/v1/llama/cache` (journal metadata lines
    parsed by strict regexes in apps/alice-hostinfo/llama_cache.py).
    Re-filtered here to numeric / fixed-vocabulary fields.
  * LiteLLM spend-log metadata already cached by main (client IP, prompt
    tokens, end time) for owner labels.
  * OWNER HOOK: if ALICE_CONSOLE_LLM_PROXY_URL is set (alice-llm-proxy,
    e.g. http://10.20.30.177:<port>), its `/api/v1/slots` gives exact
    per-slot owners and overrides the heuristic. Unset → heuristic.

Exact vs heuristic is carried per field (`*_kind` / `exact` flags) so the
UI can label it; see the module-level notes in the frontend too.

Wired into main.py by a two-line `register(...)` hook so this panel stays
out of main.py's diff.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse, Response

HOSTINFO_PORT = 9621
REFRESH_MIN_S = 2.0
STRIP_TASKS = 30
CONFIGURED_RAM_CACHE_MIB = 12288  # --cache-ram on both servers (wrapper scripts)
PROXY_URL = os.environ.get("ALICE_CONSOLE_LLM_PROXY_URL", "").strip().rstrip("/")
OWNER_MATCH_WINDOW_S = 20.0
COMPRESSION_LOOKBACK_S = 30 * 60

_CACHE: dict[str, dict[str, Any]] = {}
_PROXY: dict[str, Any] = {"fetched_at": None, "data": None, "error": None}

# Allowlists for rows coming back from hostinfo. Strings are limited to a
# fixed vocabulary produced by hostinfo's own code (never line text).
_TASK_NUM = ("port", "slot", "task", "total", "cached", "reprocessed", "cached_frac", "n_gen",
             "prompt_ms", "gen_ms", "started_ts", "done_ts", "release_tokens", "f_sim_best",
             "f_keep", "prev_slot_tokens")
_TASK_BOOL = ("exact", "big_miss")
_TASK_ENUM = {
    "phase": {"queued", "prompt", "generating", "done"},
    "select_kind": {"lcp", "lru", "id"},
    "error": {"context exceeded", "cancelled"},
    "cache_source": {"slot", "ram", "slot-or-ram"},
}
_CAUSES = {"server restart", "RAM-cache restore failed", "new prefix",
           "checkpoint rollback / new suffix", "pinned slot", "slot evicted (LRU)",
           "no prefix match (LRU)", "RAM cache evicting"}


def _num(v: Any) -> bool:
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))


def _clean_task(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {k: raw.get(k) for k in _TASK_NUM if _num(raw.get(k))}
    out.update({k: bool(raw.get(k)) for k in _TASK_BOOL})
    for k, vocab in _TASK_ENUM.items():
        out[k] = raw.get(k) if raw.get(k) in vocab else None
    causes = []
    for c in raw.get("causes") or []:
        if isinstance(c, dict) and c.get("cause") in _CAUSES and isinstance(c.get("basis"), str):
            # basis is a hostinfo-composed sentence of fixed text + numbers.
            causes.append({"cause": c["cause"], "basis": c["basis"][:240]})
    out["causes"] = causes
    if out.get("task") is None or out.get("slot") is None:
        return None
    return out


def _clean_events(rows: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append({k: r.get(k) for k in keys if _num(r.get(k))})
    return out


def _clean_port(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    slots: dict[int, dict[str, Any]] = {}
    for sid, v in (raw.get("slots") or {}).items():
        if not isinstance(v, dict) or not str(sid).isdigit():
            continue
        src = v.get("source")
        slots[int(sid)] = {
            "tokens": v.get("tokens") if _num(v.get("tokens")) else None,
            "source": src if src in {"release", "select (LRU)", "purged"} else None,
            "ts": v.get("ts") if _num(v.get("ts")) else None,
            "last_task": v.get("last_task") if _num(v.get("last_task")) else None,
            "last_release_tokens": v.get("last_release_tokens") if _num(v.get("last_release_tokens")) else None,
        }
    rc = raw.get("ram_cache") if isinstance(raw.get("ram_cache"), dict) else {}
    ram = {
        "totals_exposed": bool(rc.get("totals_exposed")),
        "limit_mib": rc.get("limit_mib") if _num(rc.get("limit_mib")) else None,
        "evictions": _clean_events(rc.get("evictions"), ("ts", "mib")),
        "evictions_1h": rc.get("evictions_1h") if _num(rc.get("evictions_1h")) else None,
        "evicted_mib_1h": rc.get("evicted_mib_1h") if _num(rc.get("evicted_mib_1h")) else None,
        "evictions_total_seen": rc.get("evictions_total_seen") if _num(rc.get("evictions_total_seen")) else None,
        "last_eviction_ts": rc.get("last_eviction_ts") if _num(rc.get("last_eviction_ts")) else None,
        "oversize_skips": _clean_events(rc.get("oversize_skips"), ("ts", "mib", "limit_mib")),
        "restore_failures": _clean_events(rc.get("restore_failures"), ("ts", "slot")),
        "restore_retries": rc.get("restore_retries") if _num(rc.get("restore_retries")) else None,
        "purges": _clean_events(rc.get("purges"), ("ts", "slot", "tokens")),
    }
    tasks = [t for t in (_clean_task(x) for x in raw.get("tasks") or []) if t is not None]
    restarts = [x for x in raw.get("restarts") or [] if _num(x) and x is not None]
    return {
        "slots": slots,
        "ram_cache": ram,
        "tasks": tasks,
        "restarts": restarts,
        "kv_pressure_1h": raw.get("kv_pressure_1h") if _num(raw.get("kv_pressure_1h")) else None,
        "checkpoint_erasures_1h": raw.get("checkpoint_erasures_1h") if _num(raw.get("checkpoint_erasures_1h")) else None,
        "errors_1h": raw.get("errors_1h") if _num(raw.get("errors_1h")) else None,
    }


async def _refresh(m: ModuleType, now: float) -> None:
    hosts = sorted({m._llama_progress_host(s) for s in m.LLAMA_SERVERS})
    for host in hosts:
        entry = _CACHE.setdefault(host, {"ports": {}, "fetched_at": None, "error": None, "ts": 0.0})
        if now - entry["ts"] < REFRESH_MIN_S:
            continue
        entry["ts"] = now
        try:
            client = await m._get_http_client()
            r = await client.get(f"http://{host}:{HOSTINFO_PORT}/api/v1/llama/cache", timeout=2.5)
            r.raise_for_status()
            data = r.json()
            ports = {}
            for p, v in (data.get("ports") or {}).items():
                if str(p).isdigit():
                    ports[int(p)] = _clean_port(v)
            entry.update(ports=ports, fetched_at=now, error=None)
        except Exception as e:  # type name only
            entry.update(error=type(e).__name__)
    if PROXY_URL and now - (_PROXY["fetched_at"] or 0) >= REFRESH_MIN_S:
        try:
            client = await m._get_http_client()
            r = await client.get(f"{PROXY_URL}/api/v1/slots", timeout=2.0)
            r.raise_for_status()
            _PROXY.update(data=r.json(), fetched_at=now, error=None)
        except Exception as e:
            _PROXY.update(error=type(e).__name__, fetched_at=now)


def _proxy_owner(port: int, slot: int) -> dict[str, Any] | None:
    """HOOK — exact slot owner from alice-llm-proxy when it's deployed.

    Expected shape (alice-llm-proxy `/api/v1/slots`):
      {"backends": {name: {"port": 8034, "slots": [{"slot": 0, "client": "...",
                                                     "request_id": "..."}]}}}
    Only `client` / `request_id` strings are read (both are metadata the
    proxy assigns — never content). Returns None when unavailable.
    """
    data = _PROXY.get("data")
    if not PROXY_URL or not isinstance(data, dict):
        return None
    for b in (data.get("backends") or {}).values():
        if not isinstance(b, dict) or b.get("port") != port:
            continue
        for tile in b.get("slots") or []:
            if isinstance(tile, dict) and tile.get("slot") == slot:
                client = tile.get("client") or tile.get("client_name")
                rid = tile.get("request_id")
                if not client and not rid:
                    return None
                return {"kind": "exact", "client": str(client or "unknown")[:60],
                        "request_id": str(rid)[:80] if rid else None,
                        "basis": "alice-llm-proxy slot assignment"}
    return None


def _match_owner(m: ModuleType, port: int, t: dict[str, Any]) -> dict[str, Any] | None:
    """Finished task ↔ LiteLLM row: same port, prompt tokens equal (±1),
    end within OWNER_MATCH_WINDOW_S of the release. Strong but inferred."""
    if not t.get("exact") or not t.get("total") or not t.get("done_ts"):
        return None
    best, best_dt = None, None
    for r in m._SPENDLOG_CACHE.get("rows") or []:
        if r.get("port") != port or r.get("end_ts") is None or r.get("prompt_tokens") is None:
            continue
        if abs(int(r["prompt_tokens"]) - int(t["total"])) > 1:
            continue
        dt = abs(r["end_ts"] - t["done_ts"])
        if dt <= OWNER_MATCH_WINDOW_S and (best_dt is None or dt < best_dt):
            best, best_dt = r, dt
    if best is None:
        return None
    return {"kind": "matched", "client": m._row_client(best),
            "request_id": best.get("request_id"),
            "basis": f"LiteLLM request with identical prompt tokens ended {best_dt:.0f}s from release",
            "row": best}


def _compression_cause(m: ModuleType, port: int, t: dict[str, Any], owner: dict[str, Any] | None) -> dict[str, str] | None:
    """Big miss whose client's previous request on this port was much
    bigger → the prompt was rewritten (compression). HEURISTIC."""
    if not owner or not owner.get("row") or not t.get("total") or not t.get("started_ts"):
        return None
    ip = owner["row"].get("requester_ip_address")
    who = m._row_client(owner["row"])
    prev = [r for r in m._SPENDLOG_CACHE.get("rows") or []
            if r.get("port") == port and r.get("requester_ip_address") == ip
            and m._row_client(r) == who
            and r.get("end_ts") and t["started_ts"] - COMPRESSION_LOOKBACK_S <= r["end_ts"] <= t["started_ts"] + 1
            and r is not owner["row"]]
    if not prev:
        return None
    last = max(prev, key=lambda r: r["end_ts"])
    if (last.get("prompt_tokens") or 0) > 1.15 * t["total"]:
        return {"cause": "new prefix",
                "basis": f"same client's previous prompt was {int(last['prompt_tokens']):,} tokens, now {int(t['total']):,} — likely compression"}
    return None


def _slot_view(m: ModuleType, server: dict[str, Any], s: dict[str, Any], jslot: dict[str, Any] | None,
               last_task: dict[str, Any] | None, now: float) -> dict[str, Any]:
    sid = int(s["id"])
    state = m._derive_slot_state(s)
    nt = s.get("next_token") or {}
    n_dec = int(nt.get("n_decoded") or s.get("n_decoded") or 0)
    n_prompt = int(s.get("n_prompt_tokens") or 0)
    n_cache = int(s.get("n_prompt_tokens_cache") or 0)
    n_proc = int(s.get("n_prompt_tokens_processed") or 0)
    held_kind = "exact"
    if state == "generating" or state == "release_pending":
        # /slots: n_prompt_tokens = cached + processed + decoded while decoding.
        held, basis = n_prompt, "/slots n_prompt_tokens (prompt + decoded so far)"
    elif state == "prompt_processing":
        est = m._prompt_estimate_for(server, sid, s.get("id_task"), n_proc, now)
        if est is not None:
            held, basis = int(est["done_tokens"]), "cached prefix + tokens ingested so far (journal progress)"
            held_kind = "estimate" if est.get("approx") else "exact"
        else:
            held, basis = n_cache + n_proc, "/slots cached + processed so far"
    else:
        held, basis = n_prompt, "/slots n_prompt_tokens of the idle slot"
    owner = _proxy_owner(int(server["port"]), sid)
    if owner is None and state != "idle":
        tv = m._slot_task_view(server["name"], sid, now)
        a = (tv or {}).get("attribution") or {}
        if a.get("client"):
            owner = {"kind": "heuristic", "client": a["client"], "request_id": a.get("request_id"),
                     "basis": a.get("basis")}
    if owner is None and state == "idle" and held > 0 and last_task and last_task.get("owner"):
        o = last_task["owner"]
        owner = {"kind": o["kind"], "client": o["client"], "request_id": o.get("request_id"),
                 "basis": f"last task on this slot ({o['basis']})"}
    return {
        "id": sid,
        "state": state,
        "task_id": s.get("id_task"),
        "held_tokens": max(0, held),
        "held_kind": held_kind,
        "held_basis": basis,
        "n_decoded": n_dec,
        "cached_prefix_tokens": n_cache if state != "idle" else None,
        "journal_tokens": (jslot or {}).get("tokens"),
        "journal_source": (jslot or {}).get("source"),
        "last_release_tokens": (jslot or {}).get("last_release_tokens"),
        "owner": owner,
    }


def build_view(m: ModuleType, now: float) -> dict[str, Any]:
    servers = []
    for srv in m.LLAMA_SERVERS:
        host = m._llama_progress_host(srv)
        entry = _CACHE.get(host) or {}
        jp = (entry.get("ports") or {}).get(int(srv["port"])) or {}
        snap = m._INFERENCE_SLOTS_SNAPSHOT.get(srv["name"]) or {}
        slots_raw = snap.get("slots") or []
        pool = max([int(s.get("n_ctx") or 0) for s in slots_raw] or [0]) or None

        tasks = []
        for t in (jp.get("tasks") or []):
            owner = None
            if t.get("phase") != "done":
                tv = m._slot_task_view(srv["name"], int(t["slot"]), now)
                a = (tv or {}).get("attribution") or {}
                if a.get("client"):
                    owner = {"kind": "heuristic", "client": a["client"],
                             "request_id": a.get("request_id"), "basis": a.get("basis")}
            else:
                owner = _match_owner(m, int(srv["port"]), t)
            causes = list(t.get("causes") or [])
            if t.get("big_miss"):
                comp = _compression_cause(m, int(srv["port"]), t, owner)
                if comp:
                    causes.insert(0, comp)
            row = dict(t, causes=causes)
            row["owner"] = {k: v for k, v in owner.items() if k != "row"} if owner else None
            tasks.append(row)
        tasks = tasks[:STRIP_TASKS]

        last_by_slot: dict[int, dict[str, Any]] = {}
        for t in tasks:
            if t.get("phase") == "done" and int(t["slot"]) not in last_by_slot:
                last_by_slot[int(t["slot"])] = t
        slots = [
            _slot_view(m, srv, s, (jp.get("slots") or {}).get(int(s["id"])),
                       last_by_slot.get(int(s["id"])), now)
            for s in slots_raw if s.get("id") is not None
        ]
        used = sum(x["held_tokens"] for x in slots)
        # Live strip rows: /slots is exact once decoding has started.
        by_task = {(x["id"], x["task_id"]): x for x in slots if x["state"] in ("generating", "release_pending")}
        for t in tasks:
            sv = by_task.get((int(t["slot"]), t.get("task")))
            if t.get("phase") != "done" and sv is not None:
                total = max(0, sv["held_tokens"] - sv["n_decoded"])
                cached = min(total, int(sv.get("cached_prefix_tokens") or 0))
                t.update(total=total, cached=cached, reprocessed=total - cached, exact=True,
                         cached_frac=round(cached / total, 4) if total else None,
                         big_miss=bool(total > 20_000 and cached < 0.5 * total))

        ram = dict(jp.get("ram_cache") or {})
        limit = ram.get("limit_mib")
        ram["limit_source"] = "server log" if limit else "configured (--cache-ram)"
        ram["limit_mib"] = limit or CONFIGURED_RAM_CACHE_MIB
        hour = [t for t in tasks if t.get("done_ts") and now - t["done_ts"] <= 3600]
        restored = [t for t in hour if t.get("cache_source") == "ram" and t.get("cached")]
        ram["restores_inferred_1h"] = len(restored)
        ram["restored_tokens_1h"] = sum(int(t["cached"]) for t in restored)
        ram["tasks_window_1h"] = len(hour)
        servers.append({
            "name": srv["name"],
            "port": int(srv["port"]),
            "unreachable": snap.get("unreachable"),
            "pool_tokens": pool,
            "used_tokens": used,
            "free_tokens": max(0, pool - used) if pool else None,
            "slots": slots,
            "ram_cache": ram,
            "tasks": tasks,
            "restarts": jp.get("restarts") or [],
            "kv_pressure_1h": jp.get("kv_pressure_1h"),
            "checkpoint_erasures_1h": jp.get("checkpoint_erasures_1h"),
            "errors_1h": jp.get("errors_1h"),
            "hostinfo": {"host": host, "ok": entry.get("error") is None and entry.get("fetched_at") is not None,
                         "error": entry.get("error"),
                         "age_s": round(now - entry["fetched_at"], 1) if entry.get("fetched_at") else None},
        })
    return {
        "generated_at_unix": now,
        "owner_source": "alice-llm-proxy" if PROXY_URL and _PROXY.get("data") and not _PROXY.get("error") else "heuristic",
        "proxy_configured": bool(PROXY_URL),
        "big_miss_rule": {"min_prompt_tokens": 20_000, "max_cached_frac": 0.5},
        "servers": servers,
    }


def register(app: FastAPI, m: ModuleType, require_session: Callable[..., Any], frontend_dir: Path) -> None:
    """Called once from main.py."""

    @app.get("/api/inference/cache")
    async def inference_cache(_s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        now = time.time()
        await _refresh(m, now)
        return build_view(m, now)

    @app.get("/inference_cache.js", include_in_schema=False)
    async def inference_cache_js() -> Response:
        return FileResponse(frontend_dir / "inference_cache.js", media_type="application/javascript")

    @app.get("/inference_cache.css", include_in_schema=False)
    async def inference_cache_css() -> Response:
        return FileResponse(frontend_dir / "inference_cache.css", media_type="text/css")
