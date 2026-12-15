// alice-console — SPA controller.
// Plain JS, no framework. Five tabs: chat, config, services, models,
// credentials. Chat is proxied to status-site :8095 (POST and SSE).

(() => {
  "use strict";

  // ─── helpers ───
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const el = (tag, attrs = {}, kids = []) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v;
      else if (k === "html") n.innerHTML = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
    for (const k of kids) {
      if (k == null) continue;
      if (typeof k === "string") n.appendChild(document.createTextNode(k));
      else n.appendChild(k);
    }
    return n;
  };
  const fmt = (ts) => {
    try {
      const d = new Date(ts);
      if (isNaN(d.getTime())) return String(ts);
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch { return String(ts); }
  };
  const api = async (url, opts = {}) => {
    const r = await fetch(url, { credentials: "same-origin", ...opts });
    if (r.status === 401) { location.href = "/login"; throw new Error("401"); }
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch {}
      throw new Error(`${r.status}: ${msg}`);
    }
    const ct = r.headers.get("content-type") || "";
    return ct.includes("application/json") ? r.json() : r.text();
  };

  // ─── tabs ───
  const tabs = $$(".tab");
  const panels = $$(".tab-panel");
  function activateTab(name) {
    tabs.forEach(t => t.classList.toggle("active", t.dataset.tab === name));
    panels.forEach(p => p.classList.toggle("active", p.dataset.panel === name));
    const hook = TAB_HOOKS[name];
    if (hook) hook();
    history.replaceState(null, "", `#${name}`);
  }
  tabs.forEach(t => t.addEventListener("click", () => activateTab(t.dataset.tab)));

  // ─── auth / me ───
  $("#logoutBtn")?.addEventListener("click", async () => {
    await fetch("/logout", { method: "POST", credentials: "same-origin" });
    location.href = "/login";
  });

  async function loadMe() {
    try {
      const me = await api("/api/me");
      $("#userChip").textContent = me.username + " · " + me.instance;
    } catch (e) {}
  }

  // ─── chat tab ───
  const chatLog = $("#chatLog");
  const chatWorking = $("#chatWorking");
  const chatInput = $("#chatInput");
  const chatForm = $("#chatForm");
  const chatClear = $("#chatClearBtn");
  const chatBackend = $("#chatBackend");
  let chatCutoff = 0; // epoch-seconds; only render rows at-or-after this to mirror "clear view"
  let chatRenderedKeys = new Set();
  let chatEventSource = null;

  function _who(row) {
    // status-site rows use `from`: "jason" / "alice". Our optimistic
    // local renders use `role`. Normalize both.
    const from = (row.from || row.role || "").toLowerCase();
    if (from === "jason" || from === "user") return "jason";
    return "alice";
  }

  function renderChatMessage(row) {
    const who = _who(row);
    const k = (row.at || "") + "|" + who + "|" + (row.id || (row.text || "").slice(0, 48));
    if (chatRenderedKeys.has(k)) return;
    chatRenderedKeys.add(k);

    const at = _parseAt(row.at);
    if (at && chatCutoff && at < chatCutoff) return;

    if (row.variant === "working-group") {
      const steps = (row.steps || []).map(s => el("div", { class: "step", text: s.summary || s.text || JSON.stringify(s) }));
      const grp = el("details", { class: "working-group" }, [
        el("summary", { text: `${(row.steps || []).length} tool-call step(s) · ${fmt(row.at)}` }),
        el("div", { class: "steps" }, steps),
      ]);
      chatLog.appendChild(grp);
    } else {
      chatLog.appendChild(el("div", { class: `chat-bubble ${who}` }, [
        el("div", { text: row.text || row.body || "" }),
        el("span", { class: "ts", text: fmt(row.at) }),
      ]));
    }
    chatLog.scrollTop = chatLog.scrollHeight;
  }

  function _parseAt(at) {
    if (typeof at === "number") return at;
    if (typeof at === "string") {
      const n = Date.parse(at);
      if (!isNaN(n)) return n / 1000;
    }
    return 0;
  }

  function clearChatView() {
    chatCutoff = Math.floor(Date.now() / 1000);
    chatLog.innerHTML = "";
    chatRenderedKeys.clear();
  }

  function setWorking(on) {
    chatWorking.hidden = !on;
  }

  async function loadChatHistory() {
    try {
      const data = await api("/api/chat");
      (data.messages || []).forEach(renderChatMessage);
      chatBackend.textContent = "live";
      chatBackend.classList.remove("err");
    } catch (e) {
      chatBackend.textContent = "offline (" + e.message + ")";
    }
  }

  function startChatStream() {
    if (chatEventSource) return;
    try {
      const es = new EventSource("/api/chat/stream");
      chatEventSource = es;
      es.onmessage = (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          _applyChatEvent(payload);
        } catch {}
      };
      es.onerror = () => {
        chatBackend.textContent = "reconnecting…";
        // Browsers auto-reconnect on SSE errors. Also, poll every 3s
        // as a belt-and-braces so even if SSE gives up, the chat log
        // still refreshes.
      };
    } catch (e) {
      chatBackend.textContent = "no-SSE (polling)";
    }
    // Belt-and-braces poll — status-site's page:chat deep-dict compare
    // only fires on changes; if a status row arrives between SSE drops
    // we'd miss it otherwise.
    setInterval(async () => {
      if (!document.querySelector('.tab-panel[data-panel="chat"]').classList.contains("active")) return;
      await loadChatHistory();
    }, 3000);
  }

  function _applyChatEvent(payload) {
    if (!payload) return;
    if (payload.type === "snapshot") {
      // status-site's SSE snapshot carries section markdown; the
      // chat tab's page:chat update is what we actually need. We
      // sidestep the full A2UI parse by just triggering a refresh.
      loadChatHistory();
      return;
    }
    if (payload.type === "section.update" || payload.section === "chat" || payload.page === "chat") {
      loadChatHistory();
    }
  }

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text) return;
    chatInput.value = "";
    // optimistic render
    renderChatMessage({ role: "user", text, at: Math.floor(Date.now() / 1000) });
    setWorking(true);
    try {
      await api("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
    } catch (e) {
      renderChatMessage({ role: "alice", text: "[alice-console] send failed: " + e.message, at: Math.floor(Date.now() / 1000) });
    } finally {
      // Working indicator stays on until an Alice-side row newer than
      // our send lands. Poll /api/chat every 2s for up to 3 min.
      const start = Math.floor(Date.now() / 1000);
      const tick = async () => {
        try {
          const data = await api("/api/chat");
          const latest = (data.messages || [])
            .slice()
            .reverse()
            .find(m => _who(m) !== "jason");
          if (latest && _parseAt(latest.at) >= start) {
            (data.messages || []).forEach(renderChatMessage);
            setWorking(false);
            return;
          }
          (data.messages || []).forEach(renderChatMessage);
        } catch {}
        if (Math.floor(Date.now() / 1000) - start < 180) setTimeout(tick, 2000);
        else setWorking(false);
      };
      setTimeout(tick, 1500);
    }
  });
  chatClear.addEventListener("click", clearChatView);
  chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); chatForm.requestSubmit(); }
  });

  // ─── config tab ───
  const configFileList = $("#configFileList");
  const configEditor = $("#configEditor");
  const configFileName = $("#configFileName");
  const configFilePath = $("#configFilePath");
  const configDiffBox = $("#configDiffBox");
  const configDiffText = $("#configDiffText");
  const configParseError = $("#configParseError");
  const configBounceTargets = $("#configBounceTargets");
  const configResult = $("#configResult");
  const hemisphereSummary = $("#hemisphereSummary");

  const BOUNCE_LABELS = {
    "model.yml": "alice-speaking, alice-thinker",
    "pi-models.json": "alice-speaking, alice-thinker",
    "principals.yaml": "alice-speaking",
  };

  let currentConfigName = null;
  let currentConfigText = ""; // last-loaded on-disk

  async function loadConfigList() {
    const data = await api("/api/config");
    configFileList.innerHTML = "";
    data.files.forEach((name) => {
      const li = el("li", { text: name, onclick: () => loadConfigFile(name) });
      if (name === currentConfigName) li.classList.add("active");
      configFileList.appendChild(li);
    });
    renderHemispheres(data.hemispheres);
  }

  function renderHemispheres(hemi) {
    if (!hemi || hemi.error) {
      hemisphereSummary.textContent = hemi?.error || "no data";
      return;
    }
    hemisphereSummary.innerHTML = "";
    for (const name of ["speaking", "thinking", "cozylobe"]) {
      const h = hemi[name] || {};
      if (!h.harness && !h.backend && !h.model) continue;
      const card = el("div", { class: "hemi" }, [
        el("h4", { text: name }),
        kvRow("harness", h.harness),
        kvRow("backend", h.backend),
        kvRow("model", h.model),
      ]);
      hemisphereSummary.appendChild(card);
    }
    if (hemi.backends && Object.keys(hemi.backends).length) {
      const card = el("div", { class: "hemi" }, [el("h4", { text: "backends (defined)" })]);
      for (const [k, v] of Object.entries(hemi.backends)) {
        card.appendChild(kvRow(k, `${v.kind || "-"} · ${v.endpoint || "-"}`));
      }
      hemisphereSummary.appendChild(card);
    }
  }

  function kvRow(k, v) {
    return el("div", { class: "row" }, [el("span", { text: k }), el("span", { text: String(v ?? "-") })]);
  }

  async function loadConfigFile(name) {
    currentConfigName = name;
    const data = await api("/api/config/" + encodeURIComponent(name));
    currentConfigText = data.text;
    configEditor.value = data.text;
    configFileName.textContent = name;
    configFilePath.textContent = data.path;
    configBounceTargets.textContent = "bounces: " + (BOUNCE_LABELS[name] || "—");
    configDiffBox.hidden = true;
    configResult.hidden = true;
    $$(".config-file-list li").forEach(li => li.classList.toggle("active", li.textContent === name));
  }

  $("#configReloadBtn").addEventListener("click", () => {
    if (currentConfigName) loadConfigFile(currentConfigName);
  });

  $("#configDiffBtn").addEventListener("click", async () => {
    if (!currentConfigName) return;
    const text = configEditor.value;
    const r = await api("/api/config/" + encodeURIComponent(currentConfigName) + "/diff", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    configDiffBox.hidden = false;
    configParseError.hidden = !r.parse_error;
    configParseError.textContent = r.parse_error || "";
    if (!r.diff) {
      configDiffText.textContent = "(no changes)";
    } else {
      configDiffText.innerHTML = r.diff
        .split("\n")
        .map((line) => {
          const safe = line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
          if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="add">${safe}</span>`;
          if (line.startsWith("-") && !line.startsWith("---")) return `<span class="del">${safe}</span>`;
          return safe;
        })
        .join("\n");
    }
  });

  $("#configDiffCloseBtn").addEventListener("click", () => { configDiffBox.hidden = true; });

  $("#configApplyBtn").addEventListener("click", () => {
    if (!currentConfigName) return;
    const text = configEditor.value;
    confirmModal(
      "Apply changes to " + currentConfigName,
      `Write ${currentConfigName} to disk and bounce ${BOUNCE_LABELS[currentConfigName] || "no services"}?`,
      async () => {
        const bounce = $("#configBounce").checked;
        try {
          const r = await api("/api/config/" + encodeURIComponent(currentConfigName) + "/apply", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text, bounce }),
          });
          if (r.ok) {
            configResult.hidden = false;
            configResult.className = "config-result ok";
            const bounces = (r.bounced || []).map(b => `${b.name}:${b.ok ? "ok" : "ERR"}`).join(", ") || "none";
            configResult.textContent = `Applied. Bounced: ${bounces}`;
            currentConfigText = text;
            loadConfigList();
          } else {
            configResult.hidden = false;
            configResult.className = "config-result err";
            configResult.textContent = `${r.stage || "error"}: ${r.error}`;
          }
        } catch (e) {
          configResult.hidden = false;
          configResult.className = "config-result err";
          configResult.textContent = "apply failed: " + e.message;
        }
      }
    );
  });

  // ─── services tab ───
  const servicesBody = $("#servicesBody");

  async function loadServices() {
    try {
      const data = await api("/api/services");
      $("#servicesContainer").textContent = data.container;
      servicesBody.innerHTML = "";
      (data.services || []).forEach(s => {
        const stateCls = s.state === "up" ? "up" : s.state === "down" ? "down" : "missing";
        const tr = el("tr", {}, [
          el("td", { text: s.name }),
          el("td", {}, [el("span", { class: "svc-state " + stateCls }, [el("span", { class: "dot" }), s.state])]),
          el("td", { text: s.seconds != null ? String(s.seconds) : "—" }),
          el("td", { text: s.pid != null ? String(s.pid) : "—" }),
          el("td", {}, [actionGroup(s)]),
        ]);
        servicesBody.appendChild(tr);
      });
    } catch (e) {
      servicesBody.innerHTML = `<tr><td colspan="5">load failed: ${e.message}</td></tr>`;
    }
  }

  function actionGroup(svc) {
    const grp = el("div", { class: "svc-actions" });
    if (svc.state !== "up") {
      grp.appendChild(el("button", { text: "Start", onclick: () => doServiceAction(svc.name, "start", false) }));
    }
    if (svc.state === "up") {
      grp.appendChild(el("button", { text: "Restart", onclick: () => doServiceAction(svc.name, "restart", true) }));
      grp.appendChild(el("button", { class: "danger", text: "Stop", onclick: () => doServiceAction(svc.name, "stop", true) }));
    }
    return grp;
  }

  function doServiceAction(name, action, needConfirm) {
    const run = async () => {
      try {
        await api(`/api/services/${encodeURIComponent(name)}/${action}`, { method: "POST" });
      } catch (e) {
        alert(`${name} ${action} failed: ${e.message}`);
      }
      setTimeout(loadServices, 600);
    };
    if (needConfirm) {
      confirmModal(`${action} ${name}?`, `This will ${action} the s6 service inside the alice container.`, run);
    } else { run(); }
  }

  $("#servicesRefreshBtn").addEventListener("click", loadServices);

  // ─── models tab ───
  async function loadModels() {
    const data = await api("/api/models");
    const piGrid = $("#piModelsGrid");
    const liGrid = $("#litellmGrid");
    piGrid.innerHTML = "";
    liGrid.innerHTML = "";
    const pi = data.pi_models?.data || {};
    if (data.pi_models?.error) {
      piGrid.appendChild(el("p", { class: "muted", text: "pi-models.json: " + data.pi_models.error }));
    } else {
      renderPiModels(pi, piGrid);
    }
    if (data.litellm?.error) {
      liGrid.appendChild(el("p", { class: "muted", text: "litellm: " + data.litellm.error }));
    } else {
      renderLiteLLM(data.litellm, liGrid);
    }
  }

  function renderPiModels(pi, grid) {
    const providers = pi.providers || pi.backends || {};
    if (Array.isArray(providers)) {
      providers.forEach(p => grid.appendChild(modelCard(p.name || p.id || "provider", p)));
    } else if (typeof providers === "object") {
      for (const [k, v] of Object.entries(providers)) {
        grid.appendChild(modelCard(k, v));
      }
    }
    // Also render top-level models array if present
    if (Array.isArray(pi.models)) {
      pi.models.forEach(m => grid.appendChild(modelCard(m.name || m.id || "model", m)));
    }
    if (!grid.childNodes.length) {
      grid.appendChild(el("pre", { class: "mono", text: JSON.stringify(pi, null, 2) }));
    }
  }

  function renderLiteLLM(payload, grid) {
    const data = payload.data || [];
    data.forEach(m => {
      const card = el("div", { class: "model-card" }, [
        el("h4", { text: m.id || "(unnamed)" }),
        kvRow2("object", m.object || "model"),
        kvRow2("owned", m.owned_by || "-"),
      ]);
      grid.appendChild(card);
    });
    if (!data.length) {
      grid.appendChild(el("p", { class: "muted", text: "No models reported by litellm. Is the proxy up?" }));
    }
  }

  function modelCard(name, v) {
    const card = el("div", { class: "model-card" }, [el("h4", { text: name })]);
    if (typeof v !== "object" || v === null) {
      card.appendChild(kvRow2("value", String(v)));
      return card;
    }
    for (const k of ["kind", "endpoint", "model", "api_base", "provider", "description"]) {
      if (v[k] != null) card.appendChild(kvRow2(k, String(v[k])));
    }
    if (Array.isArray(v.models)) {
      const sub = el("div", { class: "kv", html: `<span>models</span><span>${v.models.length}</span>` });
      card.appendChild(sub);
      v.models.forEach(m => {
        card.appendChild(el("div", { class: "kv", html: `<span>&nbsp;&nbsp;·</span><span>${m.name || m.id || JSON.stringify(m)}</span>` }));
      });
    }
    return card;
  }

  function kvRow2(k, v) {
    return el("div", { class: "kv" }, [el("span", { text: k }), el("span", { text: v })]);
  }

  // ─── credentials tab ───
  async function loadCredentials() {
    const data = await api("/api/credentials");
    $("#credsEnvFile").textContent = data.env_file || "—";
    const body = $("#credsBody");
    body.innerHTML = "";
    (data.credentials || []).forEach(c => {
      const row = el("tr", {}, [
        el("td", { class: "cred-key", text: c.key }),
        el("td", { class: c.set ? "cred-masked" : "cred-notset", text: c.masked }),
        el("td", {}, [el("button", { class: "btn-link", text: "Change", onclick: () => openCredModal(c.key) })]),
      ]);
      body.appendChild(row);
    });
  }

  function openCredModal(key) {
    $("#credsModalKey").textContent = key;
    $("#credsModalInput").value = "";
    $("#credsModalInput").type = "password";
    $("#credsModalReveal").checked = false;
    $("#credsModal").hidden = false;
    setTimeout(() => $("#credsModalInput").focus(), 20);
  }
  $("#credsModalCancel").addEventListener("click", () => $("#credsModal").hidden = true);
  $("#credsModalReveal").addEventListener("change", (e) => {
    $("#credsModalInput").type = e.target.checked ? "text" : "password";
  });
  $("#credsModalSave").addEventListener("click", async () => {
    const key = $("#credsModalKey").textContent;
    const value = $("#credsModalInput").value;
    if (!value) { alert("Value required."); return; }
    try {
      await api("/api/credentials/" + encodeURIComponent(key), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value }),
      });
      $("#credsModal").hidden = true;
      loadCredentials();
    } catch (e) {
      alert("Save failed: " + e.message);
    }
  });

  $("#restartAliceBtn").addEventListener("click", () => {
    confirmModal(
      "Restart alice container?",
      "Short downtime (~5s). Needed to pick up new env vars.",
      async () => {
        try {
          const r = await api("/api/alice/restart", { method: "POST" });
          alert(r.ok ? "Alice restarted." : "Restart failed: " + (r.stderr || "unknown"));
        } catch (e) { alert("Restart failed: " + e.message); }
      }
    );
  });

  // ─── confirm modal ───
  function confirmModal(title, body, onOk) {
    $("#confirmTitle").textContent = title;
    $("#confirmBody").textContent = body;
    $("#confirmModal").hidden = false;
    const okBtn = $("#confirmOk");
    const cancelBtn = $("#confirmCancel");
    const cleanup = () => {
      $("#confirmModal").hidden = true;
      okBtn.replaceWith(okBtn.cloneNode(true));
      cancelBtn.replaceWith(cancelBtn.cloneNode(true));
    };
    $("#confirmOk").onclick = async () => { cleanup(); await onOk(); };
    $("#confirmCancel").onclick = () => cleanup();
  }

  // ─── inference tab ───
  let infTimer = null;
  let infActive = false;
  const infSparkHistory = { vram: [], gpu: [] };
  const INF_POLL_MS = 2000;
  const INF_SPARK_POINTS = 120;

  function fmtBytes(n) {
    if (!n && n !== 0) return "—";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0, v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(v >= 100 ? 0 : 1)} ${u[i]}`;
  }
  function fmtDuration(s) {
    if (s == null) return "—";
    s = Math.floor(s);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h${m % 60}m`;
    const d = Math.floor(h / 24);
    return `${d}d${h % 24}h`;
  }
  function drawSpark(svgEl, series, max = 100) {
    if (!svgEl) return;
    const w = 120, h = 32;
    svgEl.innerHTML = "";
    if (!series.length) return;
    const pts = series.slice(-INF_SPARK_POINTS).map((v, i, arr) => {
      const x = i * (w / Math.max(arr.length - 1, 1));
      const y = h - (Math.max(0, Math.min(max, v ?? 0)) / max) * h;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const poly = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    poly.setAttribute("points", pts.join(" "));
    poly.setAttribute("fill", "none");
    poly.setAttribute("stroke", "currentColor");
    poly.setAttribute("stroke-width", "1.5");
    svgEl.appendChild(poly);
  }

  function slotStateBadge(state) {
    return el("span", { class: `badge badge-${state}`, text: state.replace("_", " ") });
  }

  function renderInferenceServers(data) {
    const root = $("#infServers");
    root.innerHTML = "";
    for (const srv of (data.servers || [])) {
      const card = el("article", { class: "inf-card" + (srv.reachable ? "" : " inf-card-unreachable") });
      const hdr = el("header", { class: "inf-card-head" }, [
        el("div", { class: "inf-card-title" }, [
          el("span", { class: "inf-card-name", text: srv.name }),
          el("span", { class: "inf-card-model muted", text: srv.model || "" }),
        ]),
        el("div", { class: "inf-card-meta" }, [
          el("span", {
            class: "badge badge-" + (srv.service_status === "active" ? "active" : "inactive"),
            text: srv.service_status || "unknown",
          }),
          el("span", { class: "dim", text: `:${srv.port}` }),
          el("span", { class: "dim", text: `up ${fmtDuration(srv.uptime_s)}` }),
          el("span", { class: "dim", text: `ctx ${(srv.n_ctx || 0).toLocaleString()}` }),
        ]),
      ]);
      card.appendChild(hdr);
      if (!srv.reachable) {
        card.appendChild(el("div", {
          class: "inf-unreachable-msg",
          text: `unreachable — ${srv.unreachable_reason || "no response"}`,
        }));
      }
      const slotsBox = el("div", { class: "inf-slots" });
      for (const s of (srv.slots || [])) {
        const row = el("div", { class: `inf-slot inf-slot-${s.state}` });
        const left = el("div", { class: "inf-slot-left" }, [
          el("span", { class: "inf-slot-id mono", text: `#${s.id}` }),
          slotStateBadge(s.state),
          el("span", { class: "inf-slot-task mono dim", text: s.task_id != null ? `task ${s.task_id}` : "—" }),
        ]);
        const bar = el("div", { class: "inf-progress" }, [
          el("div", {
            class: "inf-progress-fill",
            style: `width: ${Math.max(0, Math.min(100, s.prompt_progress_pct || 0))}%`,
          }),
          el("span", { class: "inf-progress-label", text: `${(s.prompt_progress_pct || 0).toFixed(0)}%` }),
        ]);
        const toks = el("div", { class: "inf-slot-metrics mono" }, [
          el("span", { text: `${(s.n_prompt_tokens_processed || 0).toLocaleString()} / ${(s.n_prompt_tokens_total || 0).toLocaleString()} ptok` }),
          el("span", { class: "dim", text: `· ${(s.n_decoded || 0).toLocaleString()} gen` }),
          el("span", {
            class: s.tokens_per_sec_last_3s != null ? "accent" : "dim",
            text: s.tokens_per_sec_last_3s != null
              ? `· ${s.tokens_per_sec_last_3s.toFixed(1)} tok/s`
              : "· — tok/s",
          }),
        ]);
        row.appendChild(left);
        row.appendChild(bar);
        row.appendChild(toks);
        slotsBox.appendChild(row);
      }
      card.appendChild(slotsBox);
      root.appendChild(card);
    }
  }

  function renderInferenceTop(data) {
    const gpu = data.gpu || {};
    const host = data.host || {};
    $("#infGpuBusy").textContent = gpu.busy_pct != null ? `${gpu.busy_pct}%` : "—";
    $("#infVram").textContent =
      `${(gpu.vram_used_pct || 0).toFixed(1)}%  ${fmtBytes(gpu.vram_used_bytes)} / ${fmtBytes(gpu.vram_total_bytes)}`;
    $("#infGtt").textContent =
      `${(gpu.gtt_used_pct || 0).toFixed(1)}%  ${fmtBytes(gpu.gtt_used_bytes)} / ${fmtBytes(gpu.gtt_total_bytes)}`;
    const ramUsedGB = ((host.ram_used_mb || 0) / 1024).toFixed(1);
    const ramTotalGB = ((host.ram_total_mb || 0) / 1024).toFixed(0);
    $("#infRam").textContent = `${ramUsedGB} / ${ramTotalGB} GB`;
    $("#infLoad").textContent = host.load_1m != null ? host.load_1m.toFixed(2) : "—";
    const ts = new Date((data.generated_at_unix || 0) * 1000);
    $("#infGen").textContent = `· updated ${ts.toLocaleTimeString()}`;

    infSparkHistory.gpu.push(gpu.busy_pct || 0);
    infSparkHistory.vram.push(gpu.vram_used_pct || 0);
    if (infSparkHistory.gpu.length > INF_SPARK_POINTS) infSparkHistory.gpu.shift();
    if (infSparkHistory.vram.length > INF_SPARK_POINTS) infSparkHistory.vram.shift();
    drawSpark($("#infSparkGpu"), infSparkHistory.gpu, 100);
    drawSpark($("#infSparkVram"), infSparkHistory.vram, 100);
  }

  async function loadInferenceOnce() {
    try {
      const data = await api("/api/inference/state");
      renderInferenceTop(data);
      renderInferenceServers(data);
    } catch (e) {
      $("#infServers").innerHTML = "";
      $("#infServers").appendChild(el("div", {
        class: "inf-error",
        text: `Failed to load inference state: ${e.message || e}`,
      }));
    }
  }
  function startInferencePoll() {
    if (infTimer) return;
    loadInferenceOnce();
    infTimer = setInterval(() => {
      if ($("#infPause")?.checked) return;
      if (document.hidden) return;
      loadInferenceOnce();
    }, INF_POLL_MS);
  }
  function stopInferencePoll() {
    if (infTimer) { clearInterval(infTimer); infTimer = null; }
  }
  window.addEventListener("focus", () => {
    if (infActive && !$("#infPause")?.checked) loadInferenceOnce();
  });

  // ─── tab hooks ───
  const TAB_HOOKS = {
    chat: () => { loadChatHistory(); startChatStream(); },
    config: () => { if (!currentConfigName) loadConfigList(); else { loadConfigList(); } },
    services: () => { loadServices(); },
    inference: () => { infActive = true; startInferencePoll(); },
    models: () => { loadModels(); },
    credentials: () => { loadCredentials(); },
  };

  // Pause the inference poll on any tab switch that isn't *to* inference.
  tabs.forEach(t => t.addEventListener("click", () => {
    if (t.dataset.tab !== "inference") {
      infActive = false;
      stopInferencePoll();
    }
  }));

  // ─── bootstrap ───
  loadMe();
  const initial = (location.hash || "#chat").slice(1);
  activateTab(["chat","config","services","inference","models","credentials"].includes(initial) ? initial : "chat");
})();
