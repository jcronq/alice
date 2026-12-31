// alice-console — SPA controller.
// Plain JS, no framework. Five tabs: chat, config, services, models,
// credentials. Chat is proxied to status-site :8095 (POST and SSE).

(() => {
  "use strict";

  // ─── whose browser is it? ───
  // Unsent words and clips, lines of a transcript, a talk left open: they wait in this browser for
  // whoever comes back after signing in. If that is somebody else, they go, and so do the last one's
  // alerts. This runs before <alice-chat>, which would put them back into the box.
  const person = document.documentElement.dataset.person || "";
  const subscription = async () => {
    const reg = await navigator.serviceWorker?.getRegistration("/");
    return (await reg?.pushManager?.getSubscription()) || null;
  };
  try {
    const last = localStorage.getItem("alice-person");
    if (person && last && last !== person) {
      localStorage.clear();
      indexedDB.deleteDatabase("alice-chat-unsent");
      subscription().then((s) => s?.unsubscribe()).catch(() => {});
    }
    if (person) localStorage.setItem("alice-person", person);
  } catch { /* private mode: nothing is kept */ }
  // This browser's push subscription, for signing out here or everywhere else.
  window.consolePushEndpoint = () => Promise.race([
    subscription().then((s) => s?.endpoint || "").catch(() => ""),
    new Promise((done) => setTimeout(done, 2000, "")),
  ]);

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
    if (r.status === 401) { location.href = `/login?next=${encodeURIComponent(location.pathname + location.hash)}`; throw new Error("401"); }
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch {}
      throw new Error(`${r.status}: ${msg}`);
    }
    const ct = r.headers.get("content-type") || "";
    return ct.includes("application/json") ? r.json() : r.text();
  };

  // ─── tabs ───
  const tabs = $$(".tab[data-tab]");   // not the "More" button, which only opens a menu
  const panels = $$(".tab-panel");
  // ``url``: the view's own address (a review page); default ``/#<name>``.
  // ``hand``: see in_app.js. False: the iPhone app opens it as its next screen.
  function activateTab(name, url, hand) {
    if (meRole && meRole !== "owner" && !LIMITED_TABS.includes(name)) name = "chat";
    if (window.consoleApp?.opens(url || `/#${name}`, hand)) return false;
    tabs.forEach(t => t.classList.toggle("active", t.dataset.tab === name));
    panels.forEach(p => p.classList.toggle("active", p.dataset.panel === name));
    const hook = TAB_HOOKS[name];
    if (hook) hook();
    history.replaceState(null, "", url || (location.pathname === "/" ? `#${name}` : `/#${name}`));
    document.dispatchEvent(new CustomEvent("console-tab", { detail: { name } }));
    return true;
  }
  window.consoleActivateTab = activateTab;
  tabs.forEach(t => t.addEventListener("click", () => activateTab(t.dataset.tab)));

  // ─── auth / me ───
  $("#logoutBtn")?.addEventListener("click", async () => {
    await fetch("/logout", {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint: await window.consolePushEndpoint() }),
    });
    location.href = "/login";
  });

  // Tabs a non-owner principal can open (the server enforces the rest).
  // Tasks = their own items only (backend/nav.py scopes it; the tab shows once they have any).
  const LIMITED_TABS = ["chat", "account", "tasks"];
  let meRole = null;

  async function loadMe() {
    try {
      const me = await api("/api/me");
      meRole = me.role;
      if (me.role !== "owner") document.body.classList.add("role-limited");
      if (me.role !== "owner" && !LIMITED_TABS.includes(document.body.dataset.tab || "chat")) {
        activateTab("chat");
      }
      $("#userChip").textContent = me.username + " · " + me.instance;
      const opt = $("#instanceOption");
      if (opt) opt.textContent = me.instance;
      $("#aliceChat")?.setAttribute("instance-id", `alice-console (${me.instance})`);
      if (me.chat_react) $("#aliceChat")?.setAttribute("react-url", "/api/chat/react");
    } catch (e) {}
  }

  // ─── chat tab ───
  //
  // Phase 3: the inline chat implementation that lived here was
  // retired in favour of the shared ``<alice-chat>`` web component
  // (see web_components/alice_chat/). The component mounts into the
  // Chat tab via the <alice-chat> tag in index.html and loads its
  // own ESM entry at the bottom of that file. It wires itself to
  // the same ``/api/chat``, ``/api/chat/stream`` endpoints the old
  // JS called — the backend proxy to status-site is unchanged.
  //
  // There is intentionally no JS here: the component self-boots on
  // ``connectedCallback`` and manages history + SSE + composer +
  // paste/upload + markdown rendering inside its shadow DOM.


  // ─── config tab (structured forms) ───
  //
  // Three sub-sections: models (model.yml), providers (pi-models.json),
  // principals (principals.yaml). Each section:
  //   - loads a structured payload from /api/config/<kind>/structured
  //   - renders a form with proper controls (dropdowns, toggles, …)
  //   - applies via /api/config/<kind>/apply or .../apply-hemisphere
  //
  // The raw file view is kept as an Advanced read-only <details>
  // collapse under each section — the form is the editor, the raw
  // view is just a mapping check.

  const configApplyResult = $("#configApplyResult");

  let piModelsCache = null;  // last-loaded providers (structured shape)
  let modelsCache = null;  // last /api/config/model-yml/structured
  let principalsCache = null;

  function flashApplyResult(ok, msg) {
    configApplyResult.hidden = false;
    configApplyResult.className = ok ? "config-apply-result ok" : "config-apply-result err";
    configApplyResult.textContent = msg;
    if (!ok) return;  // errors stay until the next result replaces them
    setTimeout(() => {
      if (configApplyResult.textContent === msg) configApplyResult.hidden = true;
    }, 6000);
  }

  // ---- Section switcher ----
  $$(".config-section-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const name = btn.dataset.section;
      $$(".config-section-btn").forEach(b => b.classList.toggle("active", b === btn));
      $$(".config-section").forEach(s => s.classList.toggle("active", s.dataset.section === name));
      if (name === "models") loadModelsSection();
      if (name === "parts") loadPartsSection();
      if (name === "providers") loadProvidersSection();
      if (name === "principals") loadPrincipalsSection();
      if (name === "voice") window.aliceVoiceConfig?.load();
      else window.aliceVoiceConfig?.stopPreview();
    });
  });

  // ============== BACKGROUND (thinking and memory) ==============
  const partsVisible = () => !!$('[data-panel="config"].active [data-section="parts"].active');
  let partsTimer = null, partsBusy = null;   // the part a tap is being saved for
  let partsTaps = 0;                         // what was asked before a tap is out of date after it
  async function loadPartsSection() {
    clearTimeout(partsTimer);
    if (!partsVisible()) return;
    let next = 30000;
    const taps = partsTaps;
    try {
      const { parts } = await api("/api/parts");
      if (taps !== partsTaps) return;          // the tap has asked again, or set the time for it
      if (parts.some(p => p.state === "starting")) next = 5000;
      if (!partsBusy) renderParts(parts);
    } catch (e) {
      if (!$("#partsList").children.length) $("#partsList").replaceChildren(el("p", { class: "err", text: `Couldn't be loaded: ${e.message}` }));
    }
    partsTimer = setTimeout(loadPartsSection, next);
  }
  document.addEventListener("console-tab", loadPartsSection);

  const PART_STATES = { off: "Off", starting: "Starting", running: "Running", failed: "Not working" };
  function partNow(p) {
    const at = p.last ? new Date(p.last * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
    if (p.state === "running") return `Last seen at work: ${at}.`;
    if (p.state === "starting") return "It begins within a few minutes.";
    if (p.state === "failed") {
      if (p.why === "silent") return at ? `It is on, but hasn't run since ${at}.` : "It is on, but hasn't run yet.";
      return `The last run broke off (${p.why}).`;
    }
    return p.waiting ? `${p.waiting} ${p.waiting === 1 ? "note is" : "notes are"} waiting to be filed.` : "";
  }
  function renderParts(parts) {
    const focused = document.activeElement?.closest?.("[data-part]")?.dataset.part;
    $("#partsList").replaceChildren(...parts.map(renderPart));
    if (focused) $(`[data-part="${focused}"] [role=switch]`)?.focus();
  }
  function renderPart(p) {
    const sw = el("button", { type: "button", class: "part-switch", role: "switch", "aria-checked": String(p.on), "aria-label": p.name });
    const say = el("p", { class: "part-now", role: "status", text: partNow(p) });
    const chip = el("span", { class: `part-state ${p.state}`, text: PART_STATES[p.state] });
    const row = (name, text) => el("p", {}, [el("strong", { text: name }), el("span", { text })]);
    const card = el("section", { class: "part", "data-part": p.id }, [
      el("div", { class: "part-head" }, [el("h3", { text: p.name }), chip, sw]),
      el("p", { class: "part-what", text: p.what }),
      row("Costs: ", p.costs),
      row(p.on ? "Without it: " : "While it is off: ", p.off),
      say,
    ]);
    sw.addEventListener("click", async () => {
      if (partsBusy) return;
      partsBusy = p.id;
      partsTaps += 1;
      clearTimeout(partsTimer);
      sw.setAttribute("aria-checked", String(!p.on));
      sw.setAttribute("aria-busy", "true");
      say.className = "part-now";
      say.textContent = "Saving…";
      try {
        const now = await api(`/api/parts/${p.id}`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on: !p.on }),
        });
        partsBusy = null;
        card.replaceWith(renderPart(now));
        $(`[data-part="${p.id}"] [role=switch]`)?.focus();
        loadPartsSection();                      // the other one's text may depend on it
      } catch (e) {
        partsBusy = null;
        sw.setAttribute("aria-checked", String(p.on));
        sw.removeAttribute("aria-busy");
        say.className = "part-now err";
        say.textContent = e.message.replace(/^\d+: /, "");
        partsTimer = setTimeout(loadPartsSection, 30000);     // time to read it
      }
    });
    return card;
  }

  // ============== MODELS (model.yml) ==============
  async function loadModelsSection() {
    // Model dropdown options are fetched per card from
    // /api/model-options (keyed by backend).
    const [m, p] = await Promise.all([
      api("/api/config/model-yml/structured"),
      api("/api/config/pi-models/structured").catch(() => ({ providers: [] })),
    ]);
    modelsCache = m;
    piModelsCache = p;
    if (m.error) {
      $("#modelsCards").innerHTML = `<p class="err">${m.error}</p>`;
      return;
    }
    $("#modelsPath").textContent = m.path || "—";
    $("#modelsRaw").textContent = m.raw || "";
    renderModelsCards(m);
  }

  function renderModelsCards(m) {
    const container = $("#modelsCards");
    container.innerHTML = "";
    // Render speaking / thinking / viewer first, then any extras.
    const order = ["speaking", "thinking", "viewer"];
    const seen = new Set();
    for (const name of order) {
      if (m.hemispheres && m.hemispheres[name]) {
        container.appendChild(renderHemiCard(name, m.hemispheres[name], m));
        seen.add(name);
      }
    }
    for (const [name, data] of Object.entries(m.hemispheres || {})) {
      if (seen.has(name)) continue;
      container.appendChild(renderHemiCard(name, data, m));
    }
  }

  function renderHemiCard(name, data, m) {
    const card = el("div", { class: "hemi-card", "data-hemi": name });
    const header = el("div", { class: "hemi-card-head" }, [
      el("h3", { text: titleCase(name) }),
      el("span", { class: "muted dim", text: data.known ? "known" : "extra" }),
    ]);
    card.appendChild(header);

    // State object we mutate on every change.
    // ``enabled`` defaults to true when the key is absent on disk —
    // matches the backend's missing-means-true contract.
    const state = {
      harness: data.harness || "",
      backend: data.backend || "",
      model: data.model || "",
      reasoning_effort: data.reasoning_effort || "",
      streaming: data.streaming,
      enabled: data.enabled !== false,
    };

    // --- Enable / disable toggle (sub-agent gate) ---
    // Lives at the top of the card so the on/off state reads at a
    // glance. Saves immediately on change with an enabled-only patch
    // (other pending edits on the card are untouched and still need
    // Apply). Previously the toggle only mutated in-memory state and
    // waited for Apply, so a reload silently discarded it. On failure
    // the checkbox reverts and the error stays visible on the card.
    function applyDisabledLook() {
      if (state.enabled) {
        card.classList.remove("hemi-card--disabled");
      } else {
        card.classList.add("hemi-card--disabled");
      }
    }
    const enabledCheckbox = el("input", {
      type: "checkbox",
      "data-field": "enabled",
    });
    enabledCheckbox.checked = state.enabled;
    const enabledStatus = el("span", { class: "hemi-enable-status", "data-role": "enabled-status" });
    enabledCheckbox.addEventListener("change", async (e) => {
      const want = e.target.checked;
      const prev = !want;
      state.enabled = want;
      applyDisabledLook();
      enabledCheckbox.disabled = true;
      enabledStatus.className = "hemi-enable-status pending";
      enabledStatus.textContent = "saving…";
      let err = null;
      try {
        const r = await api("/api/config/model-yml/apply-hemisphere", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ hemisphere: name, data: { enabled: want } }),
        });
        if (!r || !r.ok) err = `${(r && r.stage) || "error"}: ${(r && r.error) || "unknown"}`;
      } catch (ex) {
        err = ex.message;
      }
      enabledCheckbox.disabled = false;
      if (err) {
        state.enabled = prev;
        enabledCheckbox.checked = prev;
        applyDisabledLook();
        enabledStatus.className = "hemi-enable-status err";
        enabledStatus.textContent = `Not saved — ${err}`;
        flashApplyResult(false, `${titleCase(name)} ${want ? "enable" : "disable"} not saved — ${err}`);
      } else {
        enabledStatus.className = "hemi-enable-status ok";
        enabledStatus.textContent = want ? "Saved: enabled" : "Saved: disabled";
      }
    });
    const enabledLabel = el("label", { class: "hemi-enable" }, [
      enabledCheckbox,
      el("span", { text: "Enabled — saves immediately; daemon honors this on (re)start" }),
    ]);
    if (name === "thinking") {        // one switch, in one place
      card.appendChild(el("p", { class: "small-note" }, [
        el("span", { text: `Thinking is ${state.enabled ? "on" : "off"}. The switch is under ` }),
        el("button", { type: "button", class: "btn-link", text: "Background", onclick: () => $('.config-section-btn[data-section="parts"]').click() }),
      ]));
    } else {
      card.appendChild(enabledLabel);
      card.appendChild(enabledStatus);
    }
    applyDisabledLook();

    // --- Harness ---
    const harnessChoices = m.harness_choices.slice();
    if (data.custom_harness && data.harness && !harnessChoices.includes(data.harness)) {
      harnessChoices.push(data.harness);
    }
    const harnessSelect = el("select", {
      class: "form-input",
      "data-field": "harness",
      onchange: (e) => {
        state.harness = e.target.value;
        // Reset backend/model to the first valid choice for the new harness.
        const be = (m.backend_choices_by_harness[state.harness] || []);
        state.backend = be[0] || "";
        state.model = "";
        rerender();
      },
    });
    for (const h of harnessChoices) {
      const opt = el("option", { value: h, text: h });
      if (h === state.harness) opt.selected = true;
      harnessSelect.appendChild(opt);
    }
    card.appendChild(formRow("Harness", harnessSelect));

    // --- Backend ---
    const backendSelect = el("select", {
      class: "form-input",
      "data-field": "backend",
      onchange: (e) => { state.backend = e.target.value; state.model = ""; rerender(); },
    });
    function fillBackends() {
      backendSelect.innerHTML = "";
      const choices = (m.backend_choices_by_harness[state.harness] || []).slice();
      if (state.backend && !choices.includes(state.backend)) choices.push(state.backend);
      for (const b of choices) {
        const opt = el("option", { value: b, text: b });
        if (b === state.backend) opt.selected = true;
        backendSelect.appendChild(opt);
      }
    }
    fillBackends();
    card.appendChild(formRow("Backend", backendSelect));

    // --- Model dropdown ---
    // Options come from /api/model-options keyed by the card's
    // backend: Claude ids + "<family>-latest" aliases for
    // subscription/api/bedrock, live /v1/models (LiteLLM + llm-proxy)
    // for pi/litellm, free text for anything else. The current value
    // always stays selectable ("(not in list)"); "Custom…" reveals a
    // text input. Re-fetched whenever the backend changes.
    const CUSTOM = "__custom__";
    const modelSelect = el("select", { class: "form-input", "data-field": "model" });
    const modelInput = el("input", {
      class: "form-input model-custom",
      type: "text",
      "data-field": "model-custom",
      placeholder: "custom model id, e.g. litellm/qwen-local",
      oninput: (e) => { state.model = e.target.value.trim(); updateValidate(); },
    });
    modelInput.hidden = true;
    const modelNote = el("span", { class: "muted small-note model-note", "data-role": "model-note" });
    let modelFetchSeq = 0;
    async function fillModels() {
      const seq = ++modelFetchSeq;
      const forBackend = state.backend;
      modelSelect.disabled = true;
      modelSelect.innerHTML = "";
      modelSelect.appendChild(el("option", { value: "", text: "loading…" }));
      let r;
      try {
        const qs = new URLSearchParams({ backend: forBackend || "", current: state.model || "",
                                         harness: state.harness || "" });
        r = await api(`/api/model-options?${qs}`);
      } catch (ex) {
        r = { kind: "free", options: [], errors: [ex.message] };
      }
      if (seq !== modelFetchSeq) return;  // a newer backend switch won
      buildModelSelect(r);
    }
    let unavailableModels = new Set();
    function buildModelSelect(r) {
      unavailableModels = new Set();
      modelSelect.innerHTML = "";
      modelSelect.disabled = false;
      const opts = r.options || [];
      const cur = state.model || "";
      const groups = new Map();
      if (cur && !opts.some(o => o.value === cur)) {
        modelSelect.appendChild(el("option", { value: cur, text: `${cur} (not in list)` }));
      } else if (!cur) {
        modelSelect.appendChild(el("option", { value: "", text: opts.length ? "— choose a model —" : "(none)" }));
      }
      for (const o of opts) {
        let g = groups.get(o.group);
        if (!g) {
          g = el("optgroup", { label: o.group || "Models" });
          groups.set(o.group, g);
          modelSelect.appendChild(g);
        }
        const opt = el("option", { value: o.value, text: o.label || o.value });
        // pi-backed card: live ids pi-models.json doesn't register (backend
        // marks them) are shown but can't be picked — pi would crash on start.
        if (o.unavailable) { opt.disabled = true; unavailableModels.add(o.value); }
        g.appendChild(opt);
      }
      if (r.current_unavailable && cur) unavailableModels.add(cur);
      modelSelect.appendChild(el("option", { value: CUSTOM, text: "Custom…" }));
      const freeText = r.kind === "free";
      if (freeText) {
        modelSelect.value = CUSTOM;
        modelInput.hidden = false;
        modelInput.value = cur;
      } else {
        modelSelect.value = cur;
        modelInput.hidden = true;
      }
      const notes = [];
      if (freeText) notes.push(`No model list for backend "${state.backend || "(none)"}" — type the id.`);
      for (const e of (r.errors || [])) notes.push(e);
      modelNote.textContent = notes.join(" · ");
      modelNote.hidden = !notes.length;
      updateValidate();
    }
    modelSelect.addEventListener("change", () => {
      if (modelSelect.value === CUSTOM) {
        modelInput.hidden = false;
        modelInput.value = state.model;
        modelInput.focus();
      } else {
        modelInput.hidden = true;
        state.model = modelSelect.value;
      }
      updateValidate();
    });
    const modelRow = formRow("Model", el("div", { class: "model-pick" }, [modelSelect, modelInput, modelNote]));
    card.appendChild(modelRow);

    // --- Reasoning effort ---
    const reasonSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.reasoning_effort = e.target.value || null; },
    });
    for (const r of ["", "off", "low", "medium", "high"]) {
      const opt = el("option", { value: r, text: r === "" ? "(unset)" : r });
      if (r === (state.reasoning_effort || "")) opt.selected = true;
      reasonSelect.appendChild(opt);
    }
    card.appendChild(formRow("Reasoning effort", reasonSelect));

    // --- Streaming toggle (tri-state: unset / on / off) ---
    const streamingSelect = el("select", {
      class: "form-input",
      onchange: (e) => {
        if (e.target.value === "") state.streaming = null;
        else state.streaming = (e.target.value === "true");
      },
    });
    for (const [label, val] of [["(unset)", ""], ["on", "true"], ["off", "false"]]) {
      const opt = el("option", { value: val, text: label });
      const current = state.streaming == null ? "" : String(!!state.streaming);
      if (val === current) opt.selected = true;
      streamingSelect.appendChild(opt);
    }
    card.appendChild(formRow("Streaming", streamingSelect));

    // --- Advanced raw subtree ---
    const advanced = el("details", { class: "hemi-advanced" }, [
      el("summary", { text: "Advanced · raw subtree (read-only)" }),
      el("pre", { class: "raw-view", text: data.raw_subtree || "" }),
    ]);
    if (data.extra_fields && data.extra_fields.length) {
      advanced.appendChild(el("p", { class: "muted small-note",
        text: "Unrendered fields: " + data.extra_fields.join(", ") +
              " — preserved on apply via raw subtree round-trip." }));
    }
    card.appendChild(advanced);

    // --- Apply ---
    const svcsLabel = (m.hemisphere_services[name] || []).join(", ") || "no services";
    const warn = el("p", { class: "muted small-note",
      text: `Apply will write only the \`${name}:\` subtree and bounce: ${svcsLabel}` });
    card.appendChild(warn);

    const applyBtn = el("button", {
      class: "btn-primary",
      text: `Apply ${titleCase(name)}`,
      onclick: () => applyHemisphere(name, state, applyBtn),
    });
    const validate = el("p", { class: "validate-warn", "hidden": "" });
    card.appendChild(validate);
    card.appendChild(applyBtn);

    function rerender() {
      // Re-fill backend list & model datalist in place, without
      // nuking the user's pending field edits elsewhere on the card.
      fillBackends();
      fillModels();
      updateValidate();
    }
    function updateValidate() {
      const expectedBackends = m.backend_choices_by_harness[state.harness] || [];
      if (!state.harness) {
        validate.hidden = false;
        validate.textContent = "Warning: harness is required.";
        applyBtn.disabled = true;
      } else if (state.backend && expectedBackends.length && !expectedBackends.includes(state.backend)) {
        validate.hidden = false;
        validate.textContent = `Warning: backend "${state.backend}" is not standard for harness "${state.harness}".`;
        applyBtn.disabled = false;  // warn but allow — round-trip preserves it
      } else if (!state.model) {
        validate.hidden = false;
        validate.textContent = "Warning: model is empty.";
        applyBtn.disabled = true;
      } else if (unavailableModels.has(state.model)) {
        validate.hidden = false;
        validate.textContent = `"${state.model}" isn't registered in pi-models.json — pi can't run it. Register it under Providers or pick another model.`;
        applyBtn.disabled = true;
      } else {
        validate.hidden = true;
        applyBtn.disabled = false;
      }
    }
    updateValidate();
    fillModels();

    // Keep input listeners in sync with state for validation.
    harnessSelect.addEventListener("change", updateValidate);
    backendSelect.addEventListener("change", updateValidate);

    return card;
  }

  async function applyHemisphere(name, state, btn) {
    btn.disabled = true;
    try {
      const r = await api("/api/config/model-yml/apply-hemisphere", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // Thinking's switch is under Background, and may have been used since this card was drawn.
        body: JSON.stringify({ hemisphere: name, data: name === "thinking" ? { ...state, enabled: undefined } : state }),
      });
      if (r.ok) {
        const bounces = (r.bounced || []).map(b => `${b.name}:${b.ok ? "ok" : "ERR"}`).join(", ") || "none";
        flashApplyResult(true, `Applied ${name}. Bounced: ${bounces}`);
        await loadModelsSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) {
      flashApplyResult(false, "apply failed: " + e.message);
    } finally {
      btn.disabled = false;
    }
  }

  function formRow(label, inputEl) {
    return el("label", { class: "form-row" }, [
      el("span", { class: "form-label", text: label }),
      inputEl,
    ]);
  }

  function titleCase(s) { return s ? s[0].toUpperCase() + s.slice(1) : s; }

  $("#modelsReloadBtn").addEventListener("click", loadModelsSection);

  // ============== PROVIDERS (pi-models.json) ==============
  async function loadProvidersSection() {
    const p = await api("/api/config/pi-models/structured");
    piModelsCache = p;
    if (p.error) {
      $("#providersCards").innerHTML = `<p class="err">${p.error}</p>`;
      return;
    }
    $("#providersPath").textContent = p.path || "—";
    $("#providersRaw").textContent = p.raw || "";
    renderProviderCards(p);
  }

  function renderProviderCards(p) {
    const container = $("#providersCards");
    container.innerHTML = "";
    for (const prov of (p.providers || [])) {
      container.appendChild(renderProviderCard(prov));
    }
    if (!p.providers || !p.providers.length) {
      container.appendChild(el("p", { class: "muted", text: "No providers configured. Click + Add provider." }));
    }
  }

  function renderProviderCard(prov) {
    // Local, mutable copy so inline edits drive state without round-
    // tripping through the server until Apply.
    const state = {
      name: prov.name,
      baseUrl: prov.baseUrl || "",
      api: prov.api || "openai-completions",
      apiKey: "",  // empty = preserve existing
      apiKey_set: !!prov.apiKey_set,
      models: (prov.models || []).map(m => PMF.toEditState(m)),
      _extras: prov._extras || {},
      _key_order: prov._key_order,
    };

    const card = el("div", { class: "provider-card" });
    const head = el("div", { class: "provider-card-head" }, [
      el("h3", { text: state.name || "(new provider)" }),
      el("button", {
        class: "btn-danger btn-link",
        text: "Remove provider",
        onclick: () => confirmModal(
          `Remove provider "${state.name}"?`,
          `All ${state.models.length} model(s) under this provider will be removed from pi-models.json.`,
          () => removeProvider(state.name),
        ),
      }),
    ]);
    card.appendChild(head);

    card.appendChild(formRow("Provider name", el("input", {
      class: "form-input", type: "text",
      value: state.name, readonly: "readonly",
      title: "Rename = remove + add.",
    })));
    const baseUrlInput = el("input", {
      class: "form-input", type: "text",
      value: state.baseUrl,
      oninput: (e) => { state.baseUrl = e.target.value; },
    });
    card.appendChild(formRow("Base URL", baseUrlInput));

    const apiSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.api = e.target.value; },
    });
    for (const v of ["openai-completions", "anthropic-messages", "ollama"]) {
      const opt = el("option", { value: v, text: v });
      if (v === state.api) opt.selected = true;
      apiSelect.appendChild(opt);
    }
    card.appendChild(formRow("API type", apiSelect));

    const apiKeyRow = el("div", { class: "form-row" }, [
      el("span", { class: "form-label", text: "API key" }),
      el("div", { class: "combo-wrap" }, [
        el("span", { class: "cred-masked",
          text: state.apiKey_set ? "**** (set)" : "(not set)" }),
        el("button", {
          class: "btn-link",
          text: state.apiKey_set ? "Change" : "Set",
          onclick: () => openProviderKey(state, apiKeyRow),
        }),
      ]),
    ]);
    card.appendChild(apiKeyRow);

    const applyBtn = el("button", {
      class: "btn-primary pm-apply", text: "Apply provider",
      onclick: () => applyProvider(state, applyBtn),
    });

    // Models: one DOM per model. CSS lays it out as a table row on wide
    // cards (container query) and as a labelled stacked card on phones.
    card.appendChild(el("h4", { class: "section-sub-h", text: "Models" }));
    const list = el("div", { class: "pm-models" });
    const pmHead = el("div", { class: "pm-head" }, [
      pmHeadCell("ID", "id"),
      pmHeadCell("Display name", "name"),
      pmHeadCell("Context window", "contextWindow"),
      pmHeadCell("Max output", "maxTokens"),
      pmHeadCell("Reasoning", "reasoning"),
      pmHeadCell("Input", "input"),
      el("span", { class: "pm-h" }),
    ]);
    const rowsBox = el("div", { class: "pm-rows" });
    list.appendChild(pmHead);
    list.appendChild(rowsBox);
    const applyValidity = el("p", { class: "validate-warn", hidden: "" });

    function renderRows() {
      rowsBox.innerHTML = "";
      state.models.forEach((m, i) => rowsBox.appendChild(renderModel(m, i)));
      if (!state.models.length) {
        rowsBox.appendChild(el("p", { class: "muted", text: "No models. Click + Add model." }));
      }
      updateValidity();
    }

    function renderModel(m, i) {
      const row = el("div", { class: "pm-model", "data-model-index": String(i) });
      const warn = el("p", { class: "validate-warn pm-warn", hidden: "" });
      const refresh = () => {
        const errs = PMF.validateModel(m);
        warn.hidden = !errs.length;
        warn.textContent = errs.join(" · ");
        updateValidity();
      };

      row.appendChild(pmField("id", "ID", pmText(m, "id", "e.g. qwen-local", refresh)));
      row.appendChild(pmField("name", "Display name", pmText(m, "name", "(uses ID)", refresh)));
      row.appendChild(pmField("contextWindow", "Context window", pmInt(m, "contextWindow", refresh)));
      row.appendChild(pmField("maxTokens", "Max output", pmInt(m, "maxTokens", refresh)));

      const reasonBox = el("input", { type: "checkbox", role: "switch", "data-field": "reasoning" });
      reasonBox.checked = !!m.reasoning;
      reasonBox.addEventListener("change", () => { m.reasoning = reasonBox.checked; refresh(); });
      row.appendChild(pmField("reasoning", "Reasoning",
        el("label", { class: "pm-check" }, [reasonBox, el("span", { text: "thinking" })]), true));

      const kinds = el("div", { class: "pm-kinds" });
      for (const kind of ["text", "image"]) {
        const cb = el("input", { type: "checkbox", "data-field": `input-${kind}` });
        cb.checked = (m.input || []).includes(kind);
        if (kind === "text") cb.disabled = true;  // pi always sends text
        cb.addEventListener("change", () => {
          m.input = PMF.setInputKind(m.input, kind, cb.checked);
          refresh();
        });
        kinds.appendChild(el("label", { class: "pm-check" }, [cb, el("span", { text: kind })]));
      }
      row.appendChild(pmField("input", "Input", kinds, true));

      row.appendChild(el("div", { class: "pm-f pm-f-actions" }, [el("button", {
        class: "btn-danger btn-link pm-remove",
        title: "Remove model",
        html: '<span class="pm-remove-x" aria-hidden="true">✕</span><span class="pm-remove-text">Remove model</span>',
        "aria-label": `Remove model ${m.id || i + 1}`,
        onclick: () => { state.models.splice(i, 1); renderRows(); },
      })]));

      // Cost: collapsed — accounting only, 0 for local models.
      const costSummaryNote = el("span", { class: "muted pm-cost-note" });
      const costNote = () => {
        const vals = [m.input_cost, m.output_cost, m.cache_read_cost, m.cache_write_cost];
        costSummaryNote.textContent = vals.every(v => v === 0)
          ? "all 0" : vals.map(v => (Number.isFinite(v) ? v : "?")).join(" / ");
      };
      const costRefresh = () => { costNote(); refresh(); };
      const cost = el("details", { class: "pm-cost" }, [
        el("summary", {}, [
          el("span", { class: "pm-cost-title", text: "Cost" }),
          el("span", { class: "muted", text: " $ / 1M tokens · " }),
          costSummaryNote,
        ]),
        el("div", { class: "pm-cost-grid" }, [
          pmField("cost", "Input", pmCost(m, "input_cost", costRefresh), false, true),
          pmField("cost", "Output", pmCost(m, "output_cost", costRefresh), false, true),
          pmField("cost", "Cache read", pmCost(m, "cache_read_cost", costRefresh), false, true),
          pmField("cost", "Cache write", pmCost(m, "cache_write_cost", costRefresh), false, true),
        ]),
      ]);
      // The ⓘ sits beside the <summary>, not inside it (a button in a
      // summary would also toggle the group).
      row.appendChild(el("div", { class: "pm-f pm-f-costgroup" }, [
        cost,
        el("div", { class: "pm-cost-help" }, [helpButton("cost", "Cost")]),
      ]));
      costNote();
      row.appendChild(warn);
      refresh();
      return row;
    }

    function updateValidity() {
      const bad = state.models.filter(m => PMF.validateModel(m).length).length;
      applyValidity.hidden = !bad;
      applyValidity.textContent = bad ? `Fix ${bad} model(s) before applying.` : "";
      applyBtn.disabled = !!bad;
    }

    renderRows();
    card.appendChild(list);
    card.appendChild(el("button", {
      class: "btn-link pm-add",
      text: "+ Add model",
      onclick: () => {
        state.models.push(PMF.newModel());
        renderRows();
        const last = rowsBox.querySelector('.pm-model:last-child input[data-field="id"]');
        if (last) last.focus();
      },
    }));
    card.appendChild(applyValidity);
    card.appendChild(applyBtn);
    return card;
  }

  // ---- pi model field builders (Providers editor) ----
  const PMF = window.PiModelsForm;
  let pmUid = 0;

  function pmHeadCell(label, helpKey) {
    return el("span", { class: "pm-h" }, [
      el("span", { text: label }), helpButton(helpKey, label),
    ]);
  }

  // A labelled field. ``group`` fields (checkbox sets) get a plain
  // caption; single inputs get <label for>. Labels are hidden in the
  // wide table layout (the header row carries them + the ⓘ there).
  function pmField(helpKey, label, control, group = false, noHelp = false) {
    const cls = `pm-f pm-f-${helpKey === "cost" ? "cost" : helpKey}`;
    let cap;
    if (group) {
      cap = el("span", { class: "pm-label-text" , text: label });
    } else {
      const input = control.matches("input") ? control : control.querySelector("input");
      const id = `pm-${++pmUid}`;
      if (input) { input.id = id; input.setAttribute("aria-label", label); }
      cap = el("label", { class: "pm-label-text", for: id, text: label });
    }
    const labelRow = el("div", { class: "pm-label" }, [cap]);
    if (!noHelp) labelRow.appendChild(helpButton(helpKey, label));
    const box = el("div", { class: cls }, [labelRow, control]);
    if (group) { box.setAttribute("role", "group"); box.setAttribute("aria-label", label); }
    return box;
  }

  function pmText(m, key, placeholder, refresh) {
    return el("input", {
      class: "form-input pm-input", type: "text",
      value: m[key] == null ? "" : String(m[key]),
      placeholder, autocomplete: "off", autocapitalize: "off",
      spellcheck: "false", "data-field": key,
      oninput: (e) => { m[key] = e.target.value; refresh(); },
    });
  }

  // Whole-number field: shows "262,144", accepts plain digits (commas
  // and spaces are ignored), re-formats on blur.
  function pmInt(m, key, refresh) {
    const input = el("input", {
      class: "form-input pm-input pm-num", type: "text",
      inputmode: "numeric", autocomplete: "off", "data-field": key,
      value: PMF.formatInt(m[key]),
    });
    input.addEventListener("input", () => {
      const n = PMF.parseIntInput(input.value);
      m[key] = n;
      input.setAttribute("aria-invalid", String(!(Number.isInteger(n) && n > 0)));
      refresh();
    });
    input.addEventListener("blur", () => {
      if (Number.isInteger(m[key]) && m[key] > 0) input.value = PMF.formatInt(m[key]);
    });
    return input;
  }

  function pmCost(m, key, refresh) {
    const input = el("input", {
      class: "form-input pm-input pm-num", type: "text",
      inputmode: "decimal", autocomplete: "off", "data-field": key,
      value: String(m[key] ?? 0),
    });
    input.addEventListener("input", () => {
      const n = PMF.parseCostInput(input.value);
      m[key] = n;
      input.setAttribute("aria-invalid", String(!Number.isFinite(n)));
      refresh();
    });
    return input;
  }

  // ---- ⓘ field help: hover tooltip on desktop, tap-to-toggle on touch ----
  // One shared popover, position: fixed and clamped to the viewport.
  const helpPop = el("div", { class: "help-pop", role: "tooltip", id: "helpPop", hidden: "" });
  document.body.appendChild(helpPop);
  let helpOwner = null;      // button the popover belongs to
  let helpPinned = false;    // opened by click/tap (stays until dismissed)
  const canHover = window.matchMedia("(hover: hover) and (pointer: fine)");

  function placeHelp() {
    if (!helpOwner) return;
    const r = helpOwner.getBoundingClientRect();
    const vw = document.documentElement.clientWidth, vh = window.innerHeight;
    const w = helpPop.offsetWidth, h = helpPop.offsetHeight;
    let left = Math.min(Math.max(8, r.left - 12), vw - w - 8);
    let top = r.bottom + 6;
    if (top + h > vh - 8 && r.top - h - 6 > 8) top = r.top - h - 6;
    helpPop.style.left = `${Math.max(8, left)}px`;
    helpPop.style.top = `${top}px`;
  }
  function showHelp(btn, pinned) {
    if (helpOwner && helpOwner !== btn) helpOwner.setAttribute("aria-expanded", "false");
    helpOwner = btn;
    helpPinned = pinned;
    helpPop.textContent = PMF.HELP[btn.dataset.help] || "";
    helpPop.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    btn.setAttribute("aria-describedby", "helpPop");
    placeHelp();
  }
  function hideHelp() {
    if (helpOwner) {
      helpOwner.setAttribute("aria-expanded", "false");
      helpOwner.removeAttribute("aria-describedby");
    }
    helpOwner = null;
    helpPinned = false;
    helpPop.hidden = true;
  }
  function helpButton(key, label) {
    const btn = el("button", {
      type: "button", class: "help-btn", "data-help": key,
      "aria-label": `What ${label} does`, "aria-expanded": "false",
      html: '<span class="help-i" aria-hidden="true">i</span>',
    });
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (helpOwner === btn && helpPinned) hideHelp();
      else showHelp(btn, true);
    });
    btn.addEventListener("mouseenter", () => { if (canHover.matches && !helpPinned) showHelp(btn, false); });
    btn.addEventListener("mouseleave", () => { if (canHover.matches && !helpPinned && helpOwner === btn) hideHelp(); });
    return btn;
  }
  document.addEventListener("click", (e) => {
    if (helpOwner && !helpPop.contains(e.target)) hideHelp();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideHelp(); });
  window.addEventListener("scroll", placeHelp, { passive: true, capture: true });
  window.addEventListener("resize", placeHelp);

  async function removeProvider(name) {
    if (!piModelsCache) return;
    const next = {
      providers: piModelsCache.providers.filter(p => p.name !== name),
    };
    try {
      const r = await api("/api/config/pi-models/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next),
      });
      if (r.ok) {
        flashApplyResult(true, `Removed provider ${name}.`);
        await loadProvidersSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) { flashApplyResult(false, "remove failed: " + e.message); }
  }

  function openProviderKey(state, row) {
    const modal = $("#credsModal");
    modal.dataset.context = "provider";
    $("#credsModalKey").textContent = `${state.name} apiKey`;
    $("#credsModalInput").value = "";
    $("#credsModalInput").type = "password";
    $("#credsModalReveal").checked = false;
    modal.hidden = false;
    setTimeout(() => $("#credsModalInput").focus(), 20);
    // Save listener for the provider context — owned here so the
    // default Credentials-tab listener (filtered by data-context)
    // doesn't fire for provider edits.
    const saveBtn = $("#credsModalSave");
    const handler = (ev) => {
      ev.preventDefault();
      const v = $("#credsModalInput").value;
      if (!v) { alert("Value required."); return; }
      state.apiKey = v;
      state.apiKey_set = true;
      const span = row.querySelector(".cred-masked");
      if (span) span.textContent = "**** (pending apply)";
      cleanup();
    };
    const cancelHandler = () => cleanup();
    const cleanup = () => {
      modal.hidden = true;
      modal.dataset.context = "credentials";
      saveBtn.removeEventListener("click", handler);
      $("#credsModalCancel").removeEventListener("click", cancelHandler);
    };
    saveBtn.addEventListener("click", handler);
    $("#credsModalCancel").addEventListener("click", cancelHandler, { once: true });
  }

  async function applyProvider(state, btn) {
    if (!piModelsCache) return;
    // Build full providers list with our updated one swapped in.
    const providers = piModelsCache.providers.map(p => (
      p.name === state.name ? { ...state, models: state.models.map(PMF.toPayload) } : p
    ));
    btn.disabled = true;
    try {
      const r = await api("/api/config/pi-models/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ providers }),
      });
      if (r.ok) {
        flashApplyResult(true, `Applied provider ${state.name}. ${r.note || ""}`);
        await loadProvidersSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) {
      flashApplyResult(false, "apply failed: " + e.message);
    } finally {
      btn.disabled = false;
    }
  }

  $("#addProviderBtn").addEventListener("click", () => {
    if (!piModelsCache) return;
    // Modal for new provider name/baseUrl via confirm-style flow.
    const name = prompt("New provider name (immutable id):");
    if (!name) return;
    const baseUrl = prompt("Base URL (e.g. http://alice-litellm:4000/v1):") || "";
    const next = {
      providers: [
        ...piModelsCache.providers,
        {
          name, baseUrl,
          api: "openai-completions",
          apiKey: "",
          models: [],
        },
      ],
    };
    api("/api/config/pi-models/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(next),
    }).then((r) => {
      if (r.ok) {
        flashApplyResult(true, `Added provider ${name}.`);
        loadProvidersSection();
      } else { flashApplyResult(false, `${r.stage || "error"}: ${r.error}`); }
    }).catch(e => flashApplyResult(false, "add failed: " + e.message));
  });

  $("#providersReloadBtn").addEventListener("click", loadProvidersSection);

  // ============== PRINCIPALS (principals.yaml) ==============
  async function loadPrincipalsSection() {
    const p = await api("/api/config/principals/structured");
    principalsCache = p;
    if (p.error) {
      $("#principalsCards").innerHTML = `<p class="err">${p.error}</p>`;
      return;
    }
    $("#principalsPath").textContent = p.path || "—";
    $("#principalsRaw").textContent = p.raw || "";
    renderPrincipalCards(p);
  }

  function renderPrincipalCards(p) {
    const container = $("#principalsCards");
    container.innerHTML = "";
    for (const pr of (p.principals || [])) {
      container.appendChild(renderPrincipalCard(pr));
    }
    if (!p.principals || !p.principals.length) {
      container.appendChild(el("p", { class: "muted", text: "No principals defined. Click + Add principal." }));
    }
  }

  // All principal cards share a single working state so one "Apply
  // all" button writes the whole file atomically.
  function currentPrincipalStates() {
    return $$(".principal-card").map(c => c.__state);
  }

  function renderPrincipalCard(pr) {
    const state = {
      id: pr.id,
      display_name: pr.display_name || "",
      acts_on_behalf_of: pr.acts_on_behalf_of || "",
      slash_commands: pr.slash_commands || "",
      channels: (pr.channels || []).map(c => ({ ...c })),
      _extras: pr._extras || {},
    };
    const card = el("div", { class: "principal-card" });
    card.__state = state;

    const head = el("div", { class: "principal-card-head" }, [
      el("h3", { text: state.id }),
      el("button", {
        class: "btn-danger btn-link",
        text: "Remove",
        onclick: () => confirmModal(
          `Remove principal "${state.id}"?`,
          `This will drop the ${state.id} entry from principals.yaml on the next Apply all.`,
          () => { card.remove(); flashApplyResult(true, `Removed ${state.id} locally. Click Apply all to persist.`); },
        ),
      }),
    ]);
    card.appendChild(head);

    card.appendChild(formRow("ID", el("input", {
      class: "form-input", type: "text",
      value: state.id, readonly: "readonly",
      title: "Immutable — rename is remove + add.",
    })));
    card.appendChild(formRow("Display name", el("input", {
      class: "form-input", type: "text",
      value: state.display_name,
      oninput: (e) => { state.display_name = e.target.value; },
    })));
    card.appendChild(formRow("Acts on behalf of", el("input", {
      class: "form-input", type: "text",
      value: state.acts_on_behalf_of,
      placeholder: "(usually empty; set for proxy principals like host_agent)",
      oninput: (e) => { state.acts_on_behalf_of = e.target.value; },
    })));

    // slash_commands — string 'all' / 'none' / 'allowlist:<csv>'.
    const slashSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.slash_commands = e.target.value; },
    });
    for (const v of ["", "all", "none"]) {
      const opt = el("option", { value: v, text: v === "" ? "(unset)" : v });
      if (v === state.slash_commands) opt.selected = true;
      slashSelect.appendChild(opt);
    }
    // Allow custom value (e.g. a list) to round-trip.
    if (state.slash_commands && !["", "all", "none"].includes(String(state.slash_commands))) {
      const opt = el("option", { value: state.slash_commands,
        text: `custom: ${JSON.stringify(state.slash_commands)}` });
      opt.selected = true;
      slashSelect.appendChild(opt);
    }
    card.appendChild(formRow("Slash commands", slashSelect));

    // Channels table.
    card.appendChild(el("h4", { class: "section-sub-h", text: "Channels" }));
    const table = el("table", { class: "channels-table" });
    table.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "transport" }),
      el("th", { text: "address" }),
      el("th", { text: "durable" }),
      el("th", { text: "preferred" }),
      el("th", { text: "" }),
    ])]));
    const tbody = el("tbody");
    table.appendChild(tbody);
    function renderChannelRows() {
      tbody.innerHTML = "";
      state.channels.forEach((c, i) => tbody.appendChild(renderChannelRow(c, i)));
    }
    function renderChannelRow(c, i) {
      const transportSelect = el("select", {
        class: "form-input mini",
        onchange: (e) => { c.transport = e.target.value; },
      });
      for (const t of ["signal", "gmail", "cli", "a2a", "discord"]) {
        const opt = el("option", { value: t, text: t });
        if (t === c.transport) opt.selected = true;
        transportSelect.appendChild(opt);
      }
      if (c.transport && !["signal", "gmail", "cli", "a2a", "discord"].includes(c.transport)) {
        const opt = el("option", { value: c.transport, text: c.transport });
        opt.selected = true;
        transportSelect.appendChild(opt);
      }
      return el("tr", {}, [
        el("td", {}, [transportSelect]),
        el("td", {}, [el("input", {
          class: "form-input mini", type: "text",
          value: c.address || "",
          placeholder: c.transport === "signal" ? "+1..." : "",
          oninput: (e) => { c.address = e.target.value; },
        })]),
        el("td", { class: "center" }, [el("input", {
          type: "checkbox",
          checked: c.durable ? "checked" : null,
          onchange: (e) => { c.durable = e.target.checked; },
        })]),
        el("td", { class: "center" }, [el("input", {
          type: "checkbox",
          checked: c.preferred ? "checked" : null,
          onchange: (e) => { c.preferred = e.target.checked; },
        })]),
        el("td", {}, [el("button", {
          class: "btn-danger btn-link", text: "Remove",
          onclick: () => { state.channels.splice(i, 1); renderChannelRows(); },
        })]),
      ]);
    }
    renderChannelRows();
    card.appendChild(table);
    card.appendChild(el("button", {
      class: "btn-link", text: "+ Add channel",
      onclick: () => {
        state.channels.push({
          transport: "signal", address: "", durable: true, preferred: false,
        });
        renderChannelRows();
      },
    }));

    return card;
  }

  $("#addPrincipalBtn").addEventListener("click", () => {
    const id = prompt("New principal id (e.g. 'alice', 'coworker_xxx'):");
    if (!id) return;
    const display = prompt("Display name:") || id;
    const container = $("#principalsCards");
    const pr = {
      id, display_name: display, acts_on_behalf_of: "",
      slash_commands: "", channels: [], _extras: {},
    };
    container.appendChild(renderPrincipalCard(pr));
    flashApplyResult(true, `Added ${id} locally. Click Apply all to persist.`);
  });

  $("#applyPrincipalsBtn").addEventListener("click", () => {
    const states = currentPrincipalStates();
    confirmModal(
      "Apply principals.yaml?",
      `Write ${states.length} principal(s) back to principals.yaml and bounce alice-speaking?`,
      async () => {
        try {
          const r = await api("/api/config/principals/apply", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ principals: states }),
          });
          if (r.ok) {
            const bounces = (r.bounced || []).map(b => `${b.name}:${b.ok ? "ok" : "ERR"}`).join(", ") || "none";
            flashApplyResult(true, `Applied principals. Bounced: ${bounces}`);
            loadPrincipalsSection();
          } else {
            flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
          }
        } catch (e) {
          flashApplyResult(false, "apply failed: " + e.message);
        }
      }
    );
  });

  $("#principalsReloadBtn").addEventListener("click", loadPrincipalsSection);

  // ─── services tab ───
  const servicesBody = $("#servicesBody");

  // "at 2:21 PM", "yesterday at 2:21 PM", "on Dec 30 at 2:21 PM"; after "since" without the first word.
  function clockTime(at, since = false) {
    const d = new Date(at * 1000), days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
    const time = `at ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }).replace(/\s/g, "\u00a0")}`;
    const said = days === 0 ? time : days === 1 ? `yesterday ${time}` : `on ${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
    return since ? said.replace(/^(at|on) /, "") : said;
  }

  // Signal from end to end (backend/signal_health.py): one sentence, the three parts on tapping.
  async function loadSignal() {
    const card = $("#signalCard"), head = $("#signalState");
    const cls = { green: "up", yellow: "missing", red: "down" }, word = { green: "works", yellow: "partly", red: "doesn't work", unknown: "not known" };
    const pill = (node, state, text) => { node.className = "svc-state " + (cls[state] || "unused"); node.replaceChildren(el("span", { class: "dot" }), text); return node; };
    const say = x => x.line.replace(/(since )?\{at\}/, (_, since) => (since || "") + (x.at ? clockTime(x.at, !!since) : "a while ago"));
    let s;
    try { s = await api("/api/services/signal"); } catch (e) { s = { state: "unknown", line: `Couldn't ask: ${e.message}`, parts: [] }; }
    pill(head, s.state, word[s.state] || s.state);
    $("#signalLine").textContent = say(s);
    const rows = s.parts.map(p => el("div", { class: "signal-part" }, [
      el("div", { class: "signal-head" }, [el("b", { text: p.title }), pill(el("span"), p.state, { green: "OK", yellow: "watch", red: "fault" }[p.state] || "?")]),
      el("p", { text: say(p) }),
      p.state !== "green" ? el("p", { class: "muted", text: p.last_good ? `All was well ${clockTime(p.last_good)}.` : "No good time is known yet." }) : "",
    ]));
    if (s.aside) rows.push(el("p", { class: "signal-part muted", text: say(s.aside) }));
    $("#signalParts").replaceChildren(...rows);
    card.classList.toggle("plain", !rows.length);
    card.hidden = false;
  }

  async function loadServices() {
    loadSignal();
    try {
      const data = await api("/api/services");
      const noS6 = data.supervisor === "none";
      $("#servicesContainer").textContent = data.container;
      $("#servicesSupervisor").textContent = noS6 ? "processes (no s6)" : "s6 services";
      servicesBody.innerHTML = "";
      (data.services || []).forEach(s => {
        const unused = s.state === "unused";
        const stateCls = s.state === "up" ? "up" : s.state === "down" ? "down" : unused ? "unused" : "missing";
        const tr = el("tr", unused ? { class: "svc-unused" } : {}, [
          el("td", { text: s.name }),
          el("td", {}, [el("span", { class: "svc-state " + stateCls }, [el("span", { class: "dot" }), unused ? "not used" : s.state])]),
          el("td", { text: s.seconds != null ? String(s.seconds) : "—" }),
          el("td", { text: s.pid != null ? String(s.pid) : "—" }),
          el("td", {}, noS6 ? [] : [actionGroup(s)]),
        ]);
        if (s.raw) tr.title = s.raw;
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
    const modal = $("#credsModal");
    modal.dataset.context = "credentials";
    $("#credsModalKey").textContent = key;
    $("#credsModalInput").value = "";
    $("#credsModalInput").type = "password";
    $("#credsModalReveal").checked = false;
    modal.hidden = false;
    setTimeout(() => $("#credsModalInput").focus(), 20);
  }
  $("#credsModalCancel").addEventListener("click", () => $("#credsModal").hidden = true);
  $("#credsModalReveal").addEventListener("change", (e) => {
    $("#credsModalInput").type = e.target.checked ? "text" : "password";
  });
  // Note: credsModal is also reused by the Providers tab for the
  // apiKey field. The provider flow sets data-context="provider" and
  // its own saveHandler; this listener only handles the default
  // Credentials-tab context.
  $("#credsModalSave").addEventListener("click", async () => {
    const ctx = $("#credsModal").dataset.context || "credentials";
    if (ctx !== "credentials") return;  // provider flow owns this click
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

  function renderServerPills(srv) {
    // Per-server GPU/VRAM/GTT/RAM/load — sourced from alice-hostinfo on
    // the llama-server's host. Falls back to the local alice-console
    // host when a server entry has no `host` field (same-host deploys).
    const gpu = srv.gpu || {};
    const hostInfo = srv.host_info || {};
    const hostLabel = hostInfo.hostname || srv.host || "local";
    const hostinfoUnreachable = srv.hostinfo_unreachable;
    const vramPct = (gpu.vram_used_pct || 0).toFixed(1);
    const gttPct = (gpu.gtt_used_pct || 0).toFixed(1);
    const vramBytes = `${fmtBytes(gpu.vram_bytes_used)} / ${fmtBytes(gpu.vram_bytes_total)}`;
    const gttBytes = `${fmtBytes(gpu.gtt_bytes_used)} / ${fmtBytes(gpu.gtt_bytes_total)}`;
    const ramUsedGB = ((hostInfo.ram_bytes_used || 0) / (1024 ** 3)).toFixed(1);
    const ramTotalGB = ((hostInfo.ram_bytes_total || 0) / (1024 ** 3)).toFixed(0);
    const tempText = gpu.temp_c != null ? `${gpu.temp_c.toFixed ? gpu.temp_c.toFixed(0) : gpu.temp_c}°C` : "";
    const powerText = gpu.power_w != null ? `${gpu.power_w.toFixed ? gpu.power_w.toFixed(0) : gpu.power_w}W` : "";
    const gpuLabel = `${hostLabel}${gpu.name ? " · " + gpu.name : ""}`;
    const pills = el("section", { class: "inf-card-pills" + (hostinfoUnreachable ? " inf-card-pills-unreachable" : "") }, [
      el("div", { class: "pill pill-sm", "data-k": "gpu-host" }, [
        el("div", { class: "pill-label", text: "GPU host" }),
        el("div", { class: "pill-value", text: gpuLabel }),
      ]),
      el("div", { class: "pill pill-sm", "data-k": "gpu" }, [
        el("div", { class: "pill-label", text: "GPU busy" }),
        el("div", {
          class: "pill-value",
          text: gpu.busy_pct != null ? `${gpu.busy_pct}%` : "—",
        }),
        tempText || powerText ? el("div", { class: "pill-sub dim", text: [tempText, powerText].filter(Boolean).join(" · ") }) : null,
      ].filter(Boolean)),
      el("div", { class: "pill pill-sm", "data-k": "vram" }, [
        el("div", { class: "pill-label", text: "VRAM" }),
        el("div", { class: "pill-value", text: `${vramPct}%` }),
        el("div", { class: "pill-sub dim", text: vramBytes }),
      ]),
      el("div", { class: "pill pill-sm", "data-k": "gtt" }, [
        el("div", { class: "pill-label", text: "GTT" }),
        el("div", { class: "pill-value", text: `${gttPct}%` }),
        el("div", { class: "pill-sub dim", text: gttBytes }),
      ]),
      el("div", { class: "pill pill-sm", "data-k": "ram" }, [
        el("div", { class: "pill-label", text: "Host RAM" }),
        el("div", { class: "pill-value", text: `${ramUsedGB} / ${ramTotalGB} GB` }),
      ]),
      el("div", { class: "pill pill-sm", "data-k": "load" }, [
        el("div", { class: "pill-label", text: "Load (1m)" }),
        el("div", {
          class: "pill-value",
          text: hostInfo.load_avg_1m != null ? hostInfo.load_avg_1m.toFixed(2) : "—",
        }),
      ]),
    ]);
    if (hostinfoUnreachable) {
      pills.appendChild(el("div", {
        class: "inf-hostinfo-warn dim",
        text: `hostinfo unreachable — ${hostinfoUnreachable}`,
      }));
    }
    return pills;
  }

  // "~" while the journal-based estimate is still converging.
  function promptSizeText(s, t) {
    const pe = s.prompt_estimate;
    if (t.prompt_exact) return (t.prompt_tokens || 0).toLocaleString();
    if (pe) return `${pe.approx ? "~" : ""}${pe.total.toLocaleString()} (est. from server log)`;
    return `≥ ${(t.prompt_tokens || 0).toLocaleString()} (still loading)`;
  }

  function fmtEta(s) {
    if (s == null) return "—";
    s = Math.max(0, Math.round(s));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
    return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
  }

  // Prompt bar label. While ingesting, /slots only knows tokens queued so
  // far, so its "total" grows in batch chunks — use the hostinfo journal
  // estimate when present, else say the total is a lower bound.
  function promptBarLabel(s, pDone, pTotal) {
    const pe = s.prompt_estimate;
    if (s.state === "prompt_processing" && pe) {
      const eta = pe.eta_s != null ? ` · ETA ${fmtEta(pe.eta_s)}` : "";
      return `${pe.done_tokens.toLocaleString()} / ${pe.approx ? "~" : ""}${pe.total.toLocaleString()} tokens (${Math.floor(pe.progress_pct)}%)${eta}`;
    }
    if (pTotal <= 0) return "prompt —";
    if (s.state === "prompt_processing" && !s.prompt_total_known) {
      return `prompt ${pDone.toLocaleString()} / ≥ ${pTotal.toLocaleString()}`;
    }
    return `prompt ${pDone.toLocaleString()} / ${pTotal.toLocaleString()}`;
  }

  // What is this slot working on? Exact fields come straight from
  // /slots; the client is a heuristic (LiteLLM logs on completion only).
  function renderSlotAttribution(s) {
    const t = s.task;
    if (!t) return null;
    const px = t.proxy;
    // alice-llm-proxy pinned this slot → client + request id are exact.
    const a = px
      ? { kind: "exact", client: px.client, client_ip: px.client_ip,
          basis: "" }
      : (t.attribution || {});
    const fmtN = (n) => (n || 0).toLocaleString();
    const clientText = a.client
      ? `client ${px ? "" : "≈ "}${a.client}${a.client_ip && a.client_ip !== a.client ? ` (${a.client_ip})` : ""}`
      : "client unknown";
    return el("div", { class: "inf-slot-attr" }, [
      el("span", { class: "inf-attr-exact mono", title: "exact — from llama-server /slots",
        text: `task ${s.task_id} · prompt ${promptSizeText(s, t)} · cache hit ${fmtN(s.n_prompt_tokens_cache)} · decoded ${fmtN(s.n_decoded)}` }),
      el("span", { class: "inf-attr-observed mono dim", title: "observed — first poll that saw this task (±2s; later if the console restarted mid-task)",
        text: `first seen ${t.first_seen_et} ET · ${fmtDuration(t.elapsed_s)} elapsed` }),
      el("span", { class: `inf-attr-client inf-attr-${a.kind || "unknown"}`,
        title: px ? "exact — alice-llm-proxy pinned this request to this slot" : `heuristic — ${a.basis || ""}`,
        text: `${clientText}` }),
      el("span", { class: "inf-attr-basis dim", text: a.basis ? `heuristic: ${a.basis}` : "" }),
      px ? proxyRequestLink(px, "inf-slot-link") : slotLitellmLink(t.litellm, true),
    ]);
  }

  // Idle slot: its most recent finished task (≤15 min), linked to
  // LiteLLM Logs with the exact-match request id once it's logged.
  function renderSlotLastTask(s) {
    const lt = s.last_task;
    if (!lt || s.task) return null;
    const lk = lt.litellm || {};
    const px = lt.proxy;
    const size = lt.prompt_tokens != null ? `${lt.prompt_exact ? "" : "≥ "}${lt.prompt_tokens.toLocaleString()}` : "—";
    return el("div", { class: "inf-slot-attr inf-slot-last" }, [
      el("span", { class: "inf-attr-exact mono dim",
        text: `last task ${lt.task_id} · finished ${lt.finished_et} ET · prompt ${size}` }),
      px ? el("span", { class: "inf-attr-client inf-attr-matched", title: "alice-llm-proxy request on this slot that ended with this task",
        text: `client ${px.client}` })
        : lk.client ? el("span", { class: "inf-attr-client inf-attr-matched", title: "from the matched LiteLLM request",
        text: `client ${lk.client}` }) : null,
      px ? proxyRequestLink(px, "inf-slot-link") : slotLitellmLink(lk, false),
    ].filter(Boolean));
  }

  // Slot-tile LiteLLM link: always opens Logs; copies the request id only
  // when the task has an exact (finished-task) match.
  function slotLitellmLink(lk, inFlight) {
    lk = lk || {};
    const url = lk.logs_url;
    if (!url) return null;
    const rid = lk.request_id ? String(lk.request_id) : null;
    const a = rid
      ? litellmLink(url, rid, `LiteLLM logs · …${rid.slice(-10)}`, "inf-slot-link")
      : el("a", { class: "inf-litellm-link inf-slot-link", href: url, target: "_blank", rel: "noopener noreferrer",
          title: "Open LiteLLM Logs (new tab). No request id yet — LiteLLM logs a request when it completes.",
          text: "LiteLLM logs" });
    const note = rid ? null : el("span", { class: "inf-slot-link-note dim",
      text: inFlight ? "request ID available when it finishes" : "no exact LiteLLM match yet" });
    return el("span", { class: "inf-slot-links" }, [a, note].filter(Boolean));
  }

  // alice-llm-proxy request viewer: a real per-request page
  // (/requests/<id>, behind the proxy's own login). Opens in a new tab.
  function proxyRequestLink(px, cls, text) {
    const rid = String(px.request_id || "");
    if (!px.viewer_url || !rid) return null;
    const live = px.phase && px.phase !== "done";
    return el("a", {
      class: `inf-proxy-link ${cls || ""}`.trim(),
      href: px.viewer_url, target: "_blank", rel: "noopener noreferrer",
      "data-request-id": rid,
      title: `Open request ${rid} in the alice-llm-proxy viewer (new tab, login required)`,
      text: text || `request …${rid.slice(-8)}${live ? ` · ${px.phase}` : ""}`,
    });
  }

  // Copy text without navigator.clipboard (needs a secure context; the
  // console is plain http on the LAN). Runs inside the click gesture.
  function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text);
        return;
      }
      const ta = el("textarea", { style: "position:fixed;top:-1000px;opacity:0" });
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    } catch (_) { /* best effort */ }
  }

  // LiteLLM 1.85.1 has no per-request deep link (its Logs "Request ID"
  // filter isn't URL-addressable), so: open the Logs tab in a new tab and
  // copy the full request id for pasting into that filter.
  function litellmLink(url, requestId, text, cls) {
    return el("a", {
      class: `inf-litellm-link ${cls || ""}`.trim(),
      href: url, target: "_blank", rel: "noopener noreferrer",
      "data-request-id": requestId,
      title: `Open LiteLLM Logs (new tab). Copies request id ${requestId} — paste into the Request ID filter.`,
      onclick: () => copyText(requestId),
      text,
    });
  }

  function renderRecentRequests(rr) {
    const root = $("#infRequests");
    if (!root) return;
    root.innerHTML = "";
    rr = rr || { rows: [] };
    const head = el("header", { class: "inf-req-head" }, [
      el("h3", { text: "Recent requests (llm-proxy + LiteLLM, metadata only)" }),
      el("span", { class: "dim", text: rr.ok
        ? `last ${rr.rows.length} · refreshed ${rr.fetched_age_s != null ? Math.round(rr.fetched_age_s) + "s ago" : "—"}`
        : `unavailable — ${rr.error || "no data"}` }),
    ]);
    root.appendChild(head);
    root.appendChild(el("p", { class: "inf-req-legend muted", text:
      "Exact: every column from the LiteLLM spend log (logged when a request completes). " +
      "Heuristic: the Role label (same client, starts within 8s → grouped; a call <10% of the group's largest prompt is 'auxiliary'), " +
      "and Slot (finished slot task with an identical prompt-token count ending within 15s). " +
      "Concurrent = other completed requests on the same server overlapping in time (in-flight ones appear only in the slot cards above). " +
      "llm-proxy rows (in flight included) carry their exact slot and link to that request's page in the alice-llm-proxy viewer (login required). " +
      "LiteLLM rows: Request ID / matched Slot links open LiteLLM Logs in a new tab and copy the full request id — paste it into the Request ID filter (LiteLLM has no per-request URL). " +
      "Slot cards link to LiteLLM Logs too: a finished task with an exact match copies its request id; an in-flight task has no id yet (LiteLLM logs on completion), and its client stays a guess." }));
    const cols = ["Time (ET)", "Model", "Client", "Prompt tok", "Completion tok", "Duration", "Role", "Concurrent", "Slot", "Request ID"];
    const table = el("table", { class: "inf-req-table" }, [
      el("thead", {}, [el("tr", {}, cols.map((c) => el("th", { text: c })))]),
    ]);
    const tbody = el("tbody", {});
    let prevGroup = null, shade = false;
    for (const r of (rr.rows || [])) {
      if (r.group !== prevGroup) { shade = !shade; prevGroup = r.group; }
      const cls = ["inf-req-row", shade ? "inf-req-shade" : "",
        r.group_size > 1 ? "inf-req-grouped" : "",
        r.role && r.role.startsWith("auxiliary") ? "inf-req-aux" : ""].filter(Boolean).join(" ");
      const sm = r.slot_match;
      const logsUrl = rr.litellm_logs_url;
      const rid = r.request_id ? String(r.request_id) : null;
      const isProxy = r.source === "proxy" && r.viewer_url;
      const live = isProxy && r.phase && r.phase !== "done";
      const slotText = sm ? (sm.exact ? `#${sm.slot_id} (exact)` : `#${sm.slot_id} task ${sm.task_id}`) : "—";
      const ridText = rid ? `…${rid.slice(-10)}${live ? ` · ${r.phase}` : ""}` : "—";
      const pxl = (text) => proxyRequestLink({ request_id: rid, viewer_url: r.viewer_url, phase: r.phase }, "", text);
      const tr = el("tr", { class: cls, "data-group": String(r.group) }, [
        el("td", { class: "mono", text: r.start_et || "—" }),
        el("td", { text: `${r.model || "—"}${r.port ? " :" + r.port : ""}` }),
        el("td", { text: r.client || "—", title: r.client_ip || "" }),
        el("td", { class: "num mono", text: r.prompt_tokens != null ? r.prompt_tokens.toLocaleString() : "—" }),
        el("td", { class: "num mono", text: r.completion_tokens != null ? r.completion_tokens.toLocaleString() : "—" }),
        el("td", { class: "num mono", text: r.duration_s != null ? `${r.duration_s.toFixed(1)}s` : "—" }),
        el("td", { class: "inf-req-role", text: r.group_size > 1 ? `${r.role} · pair/group of ${r.group_size}` : "—" }),
        el("td", { class: "num mono", text: r.overlaps ? `${r.overlaps}` : "—" }),
        el("td", { class: "mono dim inf-req-slot",
          title: sm ? `${sm.server}; identical prompt tokens, end Δ ${sm.end_delta_s}s` : "no finished slot task matched (console may not have observed it)" },
          [isProxy && sm ? pxl(slotText) : sm && rid && logsUrl ? litellmLink(logsUrl, rid, slotText) : slotText]),
        el("td", { class: "mono dim inf-req-id", title: rid || "" },
          [isProxy ? pxl(ridText) : rid && logsUrl ? litellmLink(logsUrl, rid, ridText) : ridText]),
      ]);
      // data-label = column header; the phone layout (style.css, ≤720px)
      // renders each row as a stacked card with these as field labels.
      tr.querySelectorAll("td").forEach((td, i) => td.setAttribute("data-label", cols[i]));
      tbody.appendChild(tr);
    }
    if (!(rr.rows || []).length) {
      tbody.appendChild(el("tr", {}, [el("td", { colspan: String(cols.length), class: "dim", text: "no rows" })]));
    }
    table.appendChild(tbody);
    root.appendChild(el("div", { class: "inf-req-scroll" }, [table]));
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
          el("span", { class: "dim", text: `${srv.host || "local"}:${srv.port}` }),
          el("span", { class: "dim", text: `up ${fmtDuration(srv.uptime_s)}` }),
          el("span", { class: "dim", text: `ctx ${(srv.n_ctx || 0).toLocaleString()}` }),
        ]),
      ]);
      card.appendChild(hdr);
      card.appendChild(renderServerPills(srv));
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
        // Prompt-processing bar — stacked cache (darker) + reprocessed (lighter)
        // segments. During "generating" it reads 100%; during idle it collapses to 0.
        const pTotal = s.n_prompt_tokens_total || 0;
        const pProc = s.n_prompt_tokens_processed || 0;
        const pCache = s.n_prompt_tokens_cache || 0;
        const pDone = s.prompt_estimate ? s.prompt_estimate.done_tokens : Math.min(Math.max(pProc, pCache), pTotal || Infinity);
        const cacheFrac = pTotal > 0 ? (Math.min(pCache, pTotal) / pTotal) * 100 : 0;
        let ppFrac = 0;
        if (s.state === "generating" || s.state === "release_pending") ppFrac = 100;
        else if (pTotal > 0) ppFrac = Math.min(pDone, pTotal) / pTotal * 100;
        // Generation bar — n_decoded / n_decoded_target when budget known,
        // else just show indeterminate-but-growing against n_ctx.
        const gTotal = s.n_decoded_target || 0;
        const gDone = s.n_decoded || 0;
        const genFrac = gTotal > 0 ? Math.min(gDone, gTotal) / gTotal * 100 : 0;
        const ppActive = s.state === "prompt_processing";
        const genActive = s.state === "generating";
        const ppLabel = promptBarLabel(s, pDone, pTotal);
        const genLabel = gTotal > 0
          ? `gen ${gDone.toLocaleString()} / ${gTotal.toLocaleString()}`
          : (gDone > 0 ? `gen ${gDone.toLocaleString()}` : "gen —");
        const bar = el("div", { class: "inf-progress-stack" }, [
          el("div", { class: `inf-bar-row${ppActive ? " active" : ""}${s.prompt_estimate ? " inf-bar-row-stacked" : ""}` }, [
            el("div", { class: "inf-bar inf-bar-pp" }, [
              el("div", {
                class: "inf-bar-fill inf-bar-cache",
                style: `width: ${Math.max(0, Math.min(100, cacheFrac))}%`,
              }),
              el("div", {
                class: "inf-bar-fill inf-bar-pp-fill",
                style: `width: ${Math.max(0, Math.min(100, ppFrac))}%`,
              }),
            ]),
            el("span", {
              class: "inf-bar-label mono",
              text: ppLabel,
              title: s.prompt_estimate
                ? `total estimated from llama-server log progress (range ${(s.prompt_estimate.total_lo || 0).toLocaleString()}–${s.prompt_estimate.total_hi != null ? s.prompt_estimate.total_hi.toLocaleString() : "?"}); ETA assumes current throughput`
                : "",
            }),
          ]),
          el("div", { class: `inf-bar-row${genActive ? " active" : ""}` }, [
            el("div", { class: "inf-bar inf-bar-gen" }, [
              el("div", {
                class: "inf-bar-fill inf-bar-gen-fill",
                style: `width: ${Math.max(0, Math.min(100, genFrac))}%`,
              }),
            ]),
            el("span", { class: "inf-bar-label mono", text: genLabel }),
          ]),
        ]);
        const toks = el("div", { class: "inf-slot-metrics mono" }, [
          el("span", {
            class: s.tokens_per_sec_last_3s != null ? "accent" : "dim",
            text: s.tokens_per_sec_last_3s != null
              ? `${s.tokens_per_sec_last_3s.toFixed(1)} tok/s`
              : "— tok/s",
          }),
        ]);
        row.appendChild(left);
        row.appendChild(bar);
        row.appendChild(toks);
        const attrLine = renderSlotAttribution(s) || renderSlotLastTask(s);
        if (attrLine) row.appendChild(attrLine);
        slotsBox.appendChild(row);
      }
      card.appendChild(slotsBox);
      root.appendChild(card);
    }
  }

  function renderInferenceTop(data) {
    // GPU/VRAM/GTT/RAM/load pills moved into each server card header
    // (sourced from alice-hostinfo on the llama-server's host). The
    // top-strip element is hidden in index.html — only the last-updated
    // timestamp here is still live.
    const ts = new Date((data.generated_at_unix || 0) * 1000);
    const infGen = $("#infGen");
    if (infGen) infGen.textContent = `· updated ${ts.toLocaleTimeString()}`;

    // Sparkline history tracks the first server's host GPU (same
    // numbers that show in its card pill) so the legacy sparkline
    // SVGs still animate if the top-strip is re-enabled.
    const firstSrv = (data.servers || [])[0];
    const gpu = (firstSrv && firstSrv.gpu) || {};
    infSparkHistory.gpu.push(gpu.busy_pct || 0);
    infSparkHistory.vram.push(gpu.vram_used_pct || 0);
    if (infSparkHistory.gpu.length > INF_SPARK_POINTS) infSparkHistory.gpu.shift();
    if (infSparkHistory.vram.length > INF_SPARK_POINTS) infSparkHistory.vram.shift();
    const sparkGpu = $("#infSparkGpu");
    const sparkVram = $("#infSparkVram");
    if (sparkGpu) drawSpark(sparkGpu, infSparkHistory.gpu, 100);
    if (sparkVram) drawSpark(sparkVram, infSparkHistory.vram, 100);
  }

  async function loadInferenceOnce() {
    try {
      const data = await api("/api/inference/state");
      renderInferenceTop(data);
      renderInferenceServers(data);
      renderRecentRequests(data.recent_requests);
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
  //
  // The chat tab has no hook: the shared <alice-chat> web component
  // self-boots on ``connectedCallback`` (it's always mounted in the
  // DOM, even while another tab is active) and manages its own
  // history refresh + SSE reconnect lifecycle. Switching back to the
  // Chat tab doesn't need a kick from JS.
  const TAB_HOOKS = {
    config: () => {
      // Load whichever section is currently active (default: models).
      const active = $(".config-section-btn.active")?.dataset.section || "models";
      if (active === "models") loadModelsSection();
      else if (active === "parts") loadPartsSection();
      else if (active === "providers") loadProvidersSection();
      else if (active === "principals") loadPrincipalsSection();
      else if (active === "voice") window.aliceVoiceConfig?.load();
    },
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
  const reviewSlug = window.consoleReviewPath();
  if (reviewSlug) window.consoleOpenReview(reviewSlug, false);
  else activateTab(!["review", "page"].includes(initial) && panels.some(p => p.dataset.panel === initial) ? initial : "chat");   // those two need an address of their own
})();
