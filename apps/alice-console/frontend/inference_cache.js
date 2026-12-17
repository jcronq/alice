// Inference tab — KV & prompt-cache panel.
//
// Self-contained module (loaded after app.js): mounts its own section
// inside the Inference tab and polls GET /api/inference/cache while the
// tab is visible. Numbers + metadata only — no message content exists in
// the payload (backend/inference_cache.py allowlists every field).
//
// Labels: plain numbers are exact (llama-server /slots or journal
// metadata); "~" marks an estimate; owner/cause text says "heuristic"
// or "matched" when it isn't exact.
(() => {
  "use strict";
  const POLL_MS = 4000;
  const SLOT_COLORS = ["#1fa88f", "#8577e0"];  // validated: dark surface, CVD-safe
  const ET = "America/New_York";

  const h = (tag, attrs = {}, kids = []) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "text") e.textContent = v;
      else if (k === "class") e.className = v;
      else if (k === "style") e.setAttribute("style", v);
      else e.setAttribute(k, v);
    }
    for (const c of [].concat(kids)) if (c != null) e.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    return e;
  };
  const n = v => (v == null ? "—" : Math.round(v).toLocaleString());
  const kTok = v => {
    if (v == null) return "—";
    if (v >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
    if (v >= 1e4) return `${Math.round(v / 1e3)}K`;
    if (v >= 1e3) return `${(v / 1e3).toFixed(1)}K`;
    return String(Math.round(v));
  };
  const pct = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : "—");
  const etTime = ts => (ts ? new Date(ts * 1000).toLocaleTimeString("en-US", { timeZone: ET, hour12: false }) : "—");
  const ago = (ts, now) => {
    if (!ts) return "never";
    const s = Math.max(0, now - ts);
    if (s < 90) return `${Math.round(s)}s ago`;
    if (s < 5400) return `${Math.round(s / 60)}m ago`;
    return `${(s / 3600).toFixed(1)}h ago`;
  };
  const dur = ms => {
    if (ms == null) return "—";
    const s = ms / 1000;
    if (s < 1) return `${Math.round(ms)}ms`;
    if (s < 120) return `${s.toFixed(1)}s`;
    return `${Math.floor(s / 60)}m ${String(Math.round(s % 60)).padStart(2, "0")}s`;
  };
  const STRIP_SHOWN = 10;  // the rest sit behind a <details> (keeps phones short)
  const openMore = {};     // survives re-renders
  const STATE_TEXT = { idle: "idle", prompt_processing: "processing prompt", generating: "generating", release_pending: "releasing" };

  function ownerText(o) {
    if (!o || !o.client) return { text: "owner unknown", title: "no proxy / LiteLLM match", cls: "unknown" };
    const tag = o.kind === "exact" ? "" : o.kind === "matched" ? " (matched)" : " (heuristic)";
    return { text: `${o.client}${tag}`, title: `${o.kind} — ${o.basis || ""}`, cls: o.kind };
  }

  // ─── view 1: KV occupancy ───
  function renderOccupancy(srv) {
    const pool = srv.pool_tokens || 0;
    const wrap = h("div", { class: "icache-block" }, [
      h("h4", { text: "KV pool · shared by slots (--kv-unified)" }),
    ]);
    if (!pool) {
      wrap.appendChild(h("p", { class: "dim", text: srv.unreachable ? `server unreachable (${srv.unreachable})` : "no /slots data yet" }));
      return wrap;
    }
    const bar = h("div", { class: "icache-occ-bar", role: "img",
      "aria-label": `KV pool ${n(srv.used_tokens)} of ${n(pool)} tokens used` });
    srv.slots.forEach((s, i) => {
      if (!s.held_tokens) return;
      bar.appendChild(h("div", {
        class: `icache-occ-seg${s.state !== "idle" ? " busy" : ""}`,
        style: `width:${(100 * s.held_tokens) / pool}%;background:${SLOT_COLORS[i % SLOT_COLORS.length]}`,
        title: `slot ${s.id} · ${STATE_TEXT[s.state] || s.state} · ${n(s.held_tokens)} tokens`,
      }));
    });
    bar.appendChild(h("div", { class: "icache-occ-free", title: `free ${n(srv.free_tokens)} tokens` }));
    wrap.appendChild(bar);
    wrap.appendChild(h("div", { class: "icache-occ-scale mono dim" }, [
      h("span", { text: `used ${kTok(srv.used_tokens)} (${pct(srv.used_tokens, pool)})` }),
      h("span", { text: `free ${kTok(srv.free_tokens)} of ${kTok(pool)}` }),
    ]));
    const list = h("ul", { class: "icache-slot-list" });
    srv.slots.forEach((s, i) => {
      const o = ownerText(s.owner);
      const est = s.held_kind === "estimate" ? "~" : "";
      const jr = s.journal_tokens != null && s.state === "idle" && s.journal_tokens !== s.held_tokens
        ? ` · log: ${s.journal_source || "?"} ${kTok(s.journal_tokens)}` : "";
      list.appendChild(h("li", { class: "icache-slot-row" }, [
        h("span", { class: "icache-swatch", style: `background:${SLOT_COLORS[i % SLOT_COLORS.length]}` }),
        h("span", { class: "icache-slot-main" }, [
          h("strong", { text: `slot ${s.id}` }),
          h("span", { class: `icache-state icache-state-${s.state}`, text: STATE_TEXT[s.state] || s.state }),
          h("span", { class: "mono", title: s.held_basis, text: `${est}${n(s.held_tokens)} tok (${pct(s.held_tokens, pool)})` }),
        ]),
        h("span", { class: `icache-owner icache-owner-${o.cls}`, title: o.title, text: o.text }),
        h("span", { class: "icache-slot-sub mono dim", text:
          (s.state !== "idle" && s.cached_prefix_tokens ? `cached prefix ${kTok(s.cached_prefix_tokens)}` : "")
          + (s.task_id != null && s.state !== "idle" ? `${s.cached_prefix_tokens ? " · " : ""}task ${s.task_id}` : "")
          + (s.state === "idle" && !s.held_tokens && s.last_release_tokens ? `empty — last held ${kTok(s.last_release_tokens)} (moved to RAM cache or purged)` : "")
          + jr }),
      ]));
    });
    wrap.appendChild(list);
    if (srv.kv_pressure_1h) {
      wrap.appendChild(h("p", { class: "icache-note warn", text: `⚠ ${srv.kv_pressure_1h} "no free KV space — retrying with smaller batch" events in the last hour (pool full).` }));
    }
    return wrap;
  }

  // ─── view 2: RAM prompt cache ───
  function renderRam(srv, now) {
    const r = srv.ram_cache || {};
    const recentEvict = r.last_eviction_ts && now - r.last_eviction_ts < 1800;
    const wrap = h("div", { class: "icache-block" }, [
      h("h4", { text: "Host-RAM prompt cache (--cache-ram)" }),
      h("div", { class: "icache-ram-grid" }, [
        stat("Limit", `${n(r.limit_mib)} MiB`, r.limit_source),
        stat("Used / entries", r.totals_exposed ? "—" : "not exposed",
          "this llama.cpp build logs no cache totals or entry count at INFO level"),
        stat("Evicted (1h)", `${n(r.evictions_1h)} · ${n(r.evicted_mib_1h)} MiB`, `most recent: ${ago(r.last_eviction_ts, now)}`),
        stat("Restored from RAM (1h)", `~${n(r.restores_inferred_1h)} · ${kTok(r.restored_tokens_1h)} tok`,
          `heuristic: LRU slot was empty but the prompt still hit cache (of ${n(r.tasks_window_1h)} tasks)`),
        stat("Failed restores", n((r.restore_failures || []).length), `retries after clearing idle slots: ${n(r.restore_retries)}`),
        stat("Too big to cache", n((r.oversize_skips || []).length),
          (r.oversize_skips || []).length ? `latest ${n(r.oversize_skips[r.oversize_skips.length - 1].mib)} MiB > limit` : "prompt state > limit → not saved"),
      ]),
      h("p", { class: "icache-note dim", text:
        "Exact counts come from the server log (evictions with sizes, failed restores, oversize skips). "
        + "Saves, hits and total usage aren't logged by this build, so usage can't be shown. "
        + (recentEvict ? "It evicted within the last 30 min, so it's probably close to the limit." : "") }),
    ]);
    const ev = (r.evictions || []).slice(-6).reverse();
    if (ev.length) {
      wrap.appendChild(h("div", { class: "icache-ev mono dim" },
        [h("span", { text: "recent evictions (ET):" })].concat(
          ev.map(e => h("span", { class: "icache-ev-item", text: `${etTime(e.ts)} −${n(e.mib)} MiB` })))));
    }
    return wrap;
  }
  function stat(label, value, sub) {
    return h("div", { class: "icache-stat" }, [
      h("div", { class: "icache-stat-label", text: label }),
      h("div", { class: "icache-stat-value mono", text: value }),
      sub ? h("div", { class: "icache-stat-sub dim", text: sub }) : null,
    ]);
  }

  // ─── view 3: per-request hit/miss strip ───
  function renderStrip(srv, rule) {
    const tasks = srv.tasks || [];
    const wrap = h("div", { class: "icache-block" }, [
      h("h4", { text: `Recent prompts · cached vs reprocessed (last ${tasks.length})` }),
      h("div", { class: "icache-legend dim" }, [
        h("span", {}, [h("span", { class: "icache-swatch icache-sw-cached" }), " cached prefix"]),
        h("span", {}, [h("span", { class: "icache-swatch icache-sw-reproc" }), " reprocessed"]),
        h("span", {}, [h("span", { class: "icache-miss-tag", text: "⚠ big miss" }),
          ` = cached < ${Math.round(rule.max_cached_frac * 100)}% on a prompt > ${kTok(rule.min_prompt_tokens)}`]),
      ]),
    ]);
    if (!tasks.length) {
      wrap.appendChild(h("p", { class: "dim", text: srv.hostinfo && !srv.hostinfo.ok
        ? `server-log data unavailable (alice-hostinfo: ${srv.hostinfo.error || "not fetched yet"})` : "no tasks seen yet" }));
      return wrap;
    }
    const maxTotal = Math.max(...tasks.map(t => t.total || 0), 1);
    const list = h("ol", { class: "icache-strip" });
    const more = h("ol", { class: "icache-strip" });
    tasks.forEach((t, idx) => {
      const live = t.phase !== "done";
      const tot = t.total || 0;
      const cached = t.cached || 0;
      const o = ownerText(t.owner);
      const approx = t.exact ? "" : "~";
      const widthPct = Math.max(2, (100 * tot) / maxTotal);
      const bar = h("div", { class: "icache-hm-track" }, [
        h("div", { class: "icache-hm-bar", style: `width:${widthPct}%`,
          title: `${approx}${n(cached)} cached + ${approx}${n(t.reprocessed)} reprocessed = ${approx}${n(tot)}` }, [
          tot ? h("div", { class: "icache-hm-cached", style: `width:${(100 * cached) / tot}%` }) : null,
          tot ? h("div", { class: "icache-hm-reproc", style: `width:${(100 * (t.reprocessed || 0)) / tot}%` }) : null,
        ]),
      ]);
      const srcTxt = { slot: "from slot KV", ram: "restored from RAM cache (heuristic)", "slot-or-ram": "slot KV or RAM cache" }[t.cache_source] || "";
      const head = h("div", { class: "icache-hm-head" }, [
        h("span", { class: "mono", text: live ? `live · slot ${t.slot}` : `${etTime(t.done_ts)} · slot ${t.slot}` }),
        h("span", { class: `icache-owner icache-owner-${o.cls}`, title: o.title, text: o.text }),
        t.big_miss ? h("span", { class: "icache-miss-tag", text: "⚠ big miss" }) : null,
        t.error ? h("span", { class: "icache-err-tag", text: t.error }) : null,
      ]);
      const nums = !tot ? h("div", { class: "icache-hm-nums mono dim", text:
        `no prompt numbers in the log${t.error ? ` (${t.error} before the prompt finished)` : live ? " yet" : ""}` })
        : h("div", { class: "icache-hm-nums mono dim", text:
        `${approx}${kTok(tot)} tok · ${tot ? pct(cached, tot) : "—"} cached${srcTxt ? ` (${srcTxt})` : ""}`
        + ` · prompt ${live ? "in progress" : dur(t.prompt_ms)}`
        + (t.n_gen != null ? ` · gen ${n(t.n_gen)}${t.gen_ms != null ? ` in ${dur(t.gen_ms)}` : ""}` : "")
        + ` · ${t.select_kind ? `select ${t.select_kind.toUpperCase()}` : ""}${t.f_keep != null ? ` f_keep ${t.f_keep.toFixed(2)}` : ""}` });
      const kids = [head, bar, nums];
      if (t.causes && t.causes.length && (t.big_miss || (tot >= 4096 && cached < 0.5 * tot))) {
        kids.push(h("ul", { class: "icache-causes" }, t.causes.map(c =>
          h("li", {}, [h("strong", { text: `likely: ${c.cause}` }), h("span", { class: "dim", text: ` — ${c.basis} (heuristic)` })]))));
      }
      (idx < STRIP_SHOWN ? list : more).appendChild(
        h("li", { class: `icache-hm-row${t.big_miss ? " big-miss" : ""}${live ? " live" : ""}` }, kids));
    });
    wrap.appendChild(list);
    if (more.childElementCount) {
      const key = `${srv.port}`;
      const det = h("details", { class: "icache-more" }, [
        h("summary", { text: `${more.childElementCount} older prompts` }), more]);
      if (openMore[key]) det.open = true;
      det.addEventListener("toggle", () => { openMore[key] = det.open; });
      wrap.appendChild(det);
    }
    return wrap;
  }

  function render(data) {
    const root = mount();
    if (!root) return;
    const now = data.generated_at_unix || Date.now() / 1000;
    const body = h("div", { class: "icache-servers" });
    for (const srv of data.servers || []) {
      const hi = srv.hostinfo || {};
      body.appendChild(h("article", { class: "icache-server" }, [
        h("header", { class: "icache-server-head" }, [
          h("h3", { class: "mono", text: `${srv.name} :${srv.port}` }),
          h("span", { class: "dim", text: hi.ok ? `server log via ${hi.host} (${hi.age_s ?? 0}s)` : `server log unavailable: ${hi.error || "—"}` }),
          srv.restarts && srv.restarts.length ? h("span", { class: "dim", text: `last restart ${ago(srv.restarts[srv.restarts.length - 1], now)}` }) : null,
        ]),
        renderOccupancy(srv),
        renderRam(srv, now),
        renderStrip(srv, data.big_miss_rule || { min_prompt_tokens: 20000, max_cached_frac: 0.5 }),
      ]));
    }
    const ownerNote = data.owner_source === "alice-llm-proxy"
      ? "Owners are exact (alice-llm-proxy)."
      : "Owners are heuristic (LiteLLM metadata: size + timing); they'll be exact once alice-llm-proxy is wired in.";
    root.replaceChildren(
      h("header", { class: "icache-head" }, [
        h("h2", { text: "KV & prompt cache" }),
        h("p", { class: "muted", text: `Token counts come from llama-server /slots and its log; "~" marks an estimate. ${ownerNote}` }),
      ]),
      body,
    );
  }

  function mount() {
    let root = document.getElementById("infCachePanel");
    if (root) return root;
    const shell = document.querySelector('[data-panel="inference"] .inference-shell');
    if (!shell) return null;
    root = h("section", { id: "infCachePanel", class: "icache-panel" });
    const req = document.getElementById("infRequests");
    if (req && req.parentNode === shell) shell.insertBefore(root, req);
    else shell.appendChild(root);
    return root;
  }

  const active = () => {
    const p = document.querySelector('[data-panel="inference"]');
    return p && p.classList.contains("active") && !document.hidden;
  };
  let inflight = false;
  async function tick(force) {
    if (inflight || (!force && !active())) return;
    if (!force && document.getElementById("infPause")?.checked) return;
    inflight = true;
    try {
      const r = await fetch("/api/inference/cache", { credentials: "same-origin" });
      if (r.ok) render(await r.json());
    } catch (e) {
      const root = mount();
      if (root && !root.childElementCount) root.textContent = `KV & prompt cache: failed to load (${e.message || e})`;
    } finally {
      inflight = false;
    }
  }
  setInterval(tick, POLL_MS);
  document.addEventListener("click", ev => {
    if (ev.target.closest && ev.target.closest('.tab[data-tab="inference"]')) setTimeout(() => tick(true), 50);
  });
  if (location.hash === "#inference") setTimeout(() => tick(true), 300);
})();
