"""Slot affinity for llama-server backends (--parallel N, id_slot).

llama.cpp keeps one prompt cache per slot. Left to itself the server
assigns a request to the slot with the most similar cached prompt, else
the least-recently-used one — so a small auxiliary call (title, summary,
classifier) arriving while a long conversation sits idle lands on the
LRU slot, which is often the long conversation's, and evicts a 100k+
token prefix that then has to be re-prefilled.

Here every conversation gets a stable key (hash of the system prompt +
first user message, computed in memory, never logged or stored) and a
sticky slot. New conversations go to the free slot whose current cache
is *cheapest* to lose, so auxiliary calls end up evicting each other
instead of the big one.

All of this is only a guess about what the server holds. When the server
restarts, its caches and running requests are gone, so the pool forgets
them too (`backend_down`, `backend_report`); and a slot the server reports
idle is never held back for longer than a few seconds.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("alice_llm_proxy")

ProbeFn = Callable[[], Awaitable[list[bool] | None]]

KEY_MAP_MAX = 4096
# Caches up to this size are cheap enough to rebuild that any request may
# evict them; bigger ones are protected from smaller requests.
PROTECT_MIN_TOKENS = 8192


def estimate_tokens(body: dict[str, Any]) -> int:
    """Rough prompt size (text chars / 4) for slot cost accounting. Images
    and other non-text parts count a flat 1000 tokens, so base64 payloads
    don't inflate the estimate."""
    chars = 0

    def walk(content: Any) -> None:
        nonlocal chars
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") not in (None, "text"):
                    chars += 4000
                elif isinstance(part, dict):
                    chars += len(str(part.get("text") or ""))
                else:
                    walk(part)

    msgs = body.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if isinstance(m, dict):
                walk(m.get("content"))
                if m.get("tool_calls"):
                    chars += len(json.dumps(m["tool_calls"], default=str))
        if body.get("tools"):
            chars += len(json.dumps(body["tools"], default=str))
    else:
        walk(body.get("prompt"))
    return chars // 4


def conversation_key(alias: str, body: dict[str, Any]) -> str | None:
    """Stable per-conversation key. In-memory only; never persisted."""
    msgs = body.get("messages")
    parts: list[Any] = [alias]
    if isinstance(msgs, list) and msgs:
        system = [
            m.get("content")
            for m in msgs
            if isinstance(m, dict) and m.get("role") in ("system", "developer")
        ]
        first_user = next(
            (
                m.get("content")
                for m in msgs
                if isinstance(m, dict) and m.get("role") == "user"
            ),
            None,
        )
        parts += [system, first_user]
    elif isinstance(body.get("prompt"), str):
        parts.append(body["prompt"][:4096])
    else:
        return None
    raw = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass(frozen=True, eq=False)
class Lease:
    """One request's hold on a slot. Compared by identity, so releasing it
    twice, or after the pool was reset, does nothing."""

    slot: int
    decision: str
    key: str | None = None


class SlotPool:
    """Sticky key→slot assignment for one backend."""

    def __init__(
        self,
        n_slots: int,
        probe: ProbeFn,
        wait_s: float = 3.0,
        poll_s: float = 0.25,
        protect_wait_s: float = 10.0,
        max_wait_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
        name: str = "backend",
    ):
        self.n = n_slots
        self.probe = probe
        self.wait_s = wait_s
        self.poll_s = poll_s
        self.protect_wait_s = protect_wait_s
        self.max_wait_s = max_wait_s
        self.clock = clock
        self.name = name
        self.owner: list[str | None] = [None] * n_slots
        self.value: list[int] = [0] * n_slots  # tokens cached for owner (est.)
        self.last_used: list[float] = [0.0] * n_slots
        self.leases: list[set[Lease]] = [set() for _ in range(n_slots)]
        self.key_slot: OrderedDict[str, int] = OrderedDict()
        self.stats: dict[str, int] = {}
        self.down = False
        self.last_task: int | None = None  # highest llama task id seen

    @property
    def inflight(self) -> list[int]:
        return [len(x) for x in self.leases]

    # -- backend restarts --
    def reset(self, reason: str, quiet: bool = False) -> None:
        """Forget owners, cache sizes and running requests: the server
        that held them is gone. Logs numbers only."""
        owned = sum(o is not None for o in self.owner)
        held = sum(self.inflight)
        if (owned or held) and not quiet:
            log.warning(
                "slot state reset for %s: %s (forgot %d owned slots, "
                "%d cached tokens, %d in flight)",
                self.name,
                reason,
                owned,
                sum(self.value),
                held,
            )
        self.owner = [None] * self.n
        self.value = [0] * self.n
        self.last_used = [0.0] * self.n
        self.leases = [set() for _ in range(self.n)]
        self.key_slot.clear()
        self.last_task = None

    def backend_down(self, reason: str) -> None:
        """The server refuses connections or is still loading its model."""
        self.reset(reason, quiet=self.down)  # one line per outage
        self.down = True

    def backend_report(self, task_ids: list[int | None]) -> None:
        """The server answered /slots. Its task ids only ever go up, so
        lower ones than before (or none) mean a new server process."""
        ids = [t for t in task_ids if isinstance(t, int)]
        newest = max(ids, default=-1)
        if self.down:
            self.reset("backend is back", quiet=True)
            self.down = False
        elif self.last_task is not None and newest < self.last_task:
            self.reset("backend restarted")
        self.last_task = newest

    # -- helpers --
    def _busy(self, ext: list[bool] | None) -> list[bool]:
        out = []
        for i in range(self.n):
            b = self.inflight[i] > 0
            if ext is not None and i < len(ext) and ext[i]:
                b = True
            out.append(b)
        return out

    def _cost(self, i: int) -> tuple[int, float]:
        return (self.value[i] if self.owner[i] is not None else 0, self.last_used[i])

    def _take(
        self, slot: int, key: str | None, decision: str, est_tokens: int = 0
    ) -> Lease:
        if key is not None:
            if self.owner[slot] != key:
                self.value[slot] = est_tokens
            else:
                self.value[slot] = max(self.value[slot], est_tokens)
            self.owner[slot] = key
            self.key_slot[key] = slot
            self.key_slot.move_to_end(key)
            while len(self.key_slot) > KEY_MAP_MAX:
                self.key_slot.popitem(last=False)
        lease = Lease(slot, decision, key)
        self.leases[slot].add(lease)
        self.last_used[slot] = self.clock()
        self.stats[decision] = self.stats.get(decision, 0) + 1
        return lease

    def sticky_slot(self, key: str | None) -> int | None:
        if key is None:
            return None
        s = self.key_slot.get(key)
        if s is not None and self.owner[s] == key:
            return s
        return None

    def _cheap(self, i: int, est_tokens: int) -> bool:
        """Can a request of `est_tokens` take slot i without evicting a
        cache that is meaningfully bigger than itself?"""
        if self.owner[i] is None:
            return True
        # 2x margin: est_tokens is chars/4, which undercounts real tokens.
        return self.value[i] <= max(2 * est_tokens, PROTECT_MIN_TOKENS)

    # -- API --
    async def acquire(self, key: str | None, est_tokens: int = 0) -> Lease:
        """Pick a slot. The lease's decision:
        hit    — the conversation's own slot
        new    — a free slot whose cache is cheap to lose
        moved  — sticky slot stayed busy past wait_s; took another free one
        evict  — only slots with expensive caches free; took the cheapest
                 one that sat idle for wait_s (so not between two turns of
                 a running conversation), or any after protect_wait_s
        queued — everything busy for max_wait_s; queued in llama on the
                 cheapest slot
        """
        t0 = self.clock()
        idle_since: dict[int, float] = {}
        while True:
            ext = await self.probe()
            now = self.clock()
            waited = now - t0
            self._drop_finished(ext, idle_since, now)
            busy = self._busy(ext)
            free = [i for i in range(self.n) if not busy[i]]
            sticky = self.sticky_slot(key)
            if sticky is not None and sticky in free:
                return self._take(sticky, key, "hit", est_tokens)
            if sticky is None or waited >= self.wait_s:
                cheap = [i for i in free if self._cheap(i, est_tokens)]
                if cheap:
                    d = "new" if sticky is None else "moved"
                    return self._take(min(cheap, key=self._cost), key, d, est_tokens)
            if waited >= self.wait_s:
                ripe = [
                    i
                    for i in free
                    if now - self.last_used[i] >= self.wait_s
                    or waited >= self.protect_wait_s
                ]
                if ripe:
                    return self._take(
                        min(ripe, key=self._cost), key, "evict", est_tokens
                    )
            if not free and waited >= self.max_wait_s:
                slot = min(
                    range(self.n), key=lambda i: self._cost(i) + (self.inflight[i],)
                )
                return self._take(slot, key, "queued", est_tokens)
            await asyncio.sleep(self.poll_s)

    def _drop_finished(
        self, ext: list[bool] | None, idle_since: dict[int, float], now: float
    ) -> None:
        """Drop our own holds on a slot that the server has reported idle
        for wait_s without a break: nothing of ours can be running there.
        `idle_since` belongs to one waiting request."""
        for i in range(self.n):
            if ext is None or i >= len(ext) or ext[i] or not self.leases[i]:
                idle_since.pop(i, None)
                continue
            since = max(idle_since.setdefault(i, now), self.last_used[i])
            if now - since >= self.wait_s:
                self.leases[i].clear()

    def release(self, lease: Lease, cached_tokens_after: int | None) -> None:
        slot = lease.slot
        if lease not in self.leases[slot]:
            return
        self.leases[slot].discard(lease)
        self.last_used[slot] = self.clock()
        if (
            lease.key is not None
            and self.owner[slot] == lease.key
            and cached_tokens_after
        ):
            self.value[slot] = int(cached_tokens_after)

    def snapshot(self) -> list[dict[str, Any]]:
        """Metadata only — no keys."""
        now = self.clock()
        return [
            {
                "slot": i,
                "owned": self.owner[i] is not None,
                "cached_tokens_est": self.value[i],
                "proxy_inflight": self.inflight[i],
                "idle_s": round(now - self.last_used[i], 1)
                if self.last_used[i]
                else None,
            }
            for i in range(self.n)
        ]
