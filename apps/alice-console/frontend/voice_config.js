// alice-console Config → Voice: TTS voice picker (preview + "Use this voice").
// Backend: backend/voice.py (/api/voice/voices, /preview/<id>, POST /voice).
// app.js calls window.aliceVoiceConfig.load() when the section opens.
(() => {
  "use strict";
  const $ = (sel) => document.querySelector(sel);
  const el = (tag, attrs = {}, kids = []) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) n.appendChild(typeof k === "string" ? document.createTextNode(k) : k);
    return n;
  };
  const flash = (ok, msg) => {
    const box = $("#configApplyResult");
    if (!box) return;
    box.hidden = false;
    box.className = "config-apply-result " + (ok ? "ok" : "err");
    box.textContent = msg;
    if (ok) setTimeout(() => { if (box.textContent === msg) box.hidden = true; }, 6000);
  };

  // One preview at a time. A single <audio> element, created in the
  // click (iOS only lets a gesture start playback).
  let player = null;
  let playingId = null;
  let state = { current: null, voices: [] };

  function stopPreview() {
    if (player) { player.pause(); player.removeAttribute("src"); player.load(); }
    playingId = null;
    render();
  }

  function playPreview(v) {
    if (playingId === v.id) return stopPreview();
    if (!player) {
      player = new Audio();
      player.preload = "auto";
      player.addEventListener("ended", () => { playingId = null; render(); });
      player.addEventListener("error", () => {
        if (!playingId) return;
        flash(false, `Preview of ${playingId} failed to load.`);
        playingId = null; render();
      });
    }
    player.pause();
    player.src = v.preview_url;
    playingId = v.id;
    render();
    const p = player.play();
    if (p && p.catch) p.catch((e) => {
      if (e && e.name === "AbortError") return;  // superseded by another tap
      flash(false, "Couldn't play preview: " + (e && e.message || e));
      playingId = null; render();
    });
  }

  async function useVoice(v) {
    try {
      const r = await fetch("/api/voice/voice", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voice: v.id }),
      });
      let j = {};
      try { j = await r.json(); } catch {}
      if (!r.ok) throw new Error(j.detail || r.statusText);
      state.current = j.current;
      flash(true, `Alice now speaks as ${v.label} (${v.id}).`);
      render();
    } catch (e) {
      flash(false, "Couldn't set voice: " + e.message);
    }
  }

  function card(v) {
    const inUse = v.live && v.id === state.current;
    const meta = [v.engine, v.grade && `grade ${v.grade}`, v.accent, v.gender].filter(Boolean).join(" · ");
    const playing = playingId === v.id;
    const c = el("div", {
      class: "voice-card" + (inUse ? " voice-card--current" : "") + (v.live ? "" : " voice-card--preview"),
      "data-voice": v.id,
    });
    c.appendChild(el("div", { class: "voice-card-head" }, [
      el("h3", {}, [v.label, " ", el("code", { class: "dim", text: v.id })]),
      inUse ? el("span", { class: "voice-tag voice-tag--current", text: "In use" }) : null,
      v.live ? null : el("span", { class: "voice-tag voice-tag--gpu", text: v.note || "needs GPU — preview only" }),
    ]));
    c.appendChild(el("p", { class: "muted voice-meta", text: meta }));
    const actions = el("div", { class: "voice-actions" }, [
      el("button", {
        class: "btn-link voice-play", type: "button",
        "aria-label": (playing ? "Stop preview of " : "Play preview of ") + v.label,
        text: playing ? "■ Stop" : "▶ Preview",
        onclick: () => playPreview(v),
      }),
    ]);
    if (v.live) {
      const b = el("button", {
        class: "btn-primary voice-use", type: "button",
        text: inUse ? "Current voice" : "Use this voice",
        onclick: () => useVoice(v),
      });
      if (inUse) b.disabled = true;
      actions.appendChild(b);
    }
    c.appendChild(actions);
    return c;
  }

  function render() {
    const box = $("#voiceCards");
    if (!box) return;
    box.innerHTML = "";
    const live = state.voices.filter((v) => v.live);
    const gpu = state.voices.filter((v) => !v.live);
    if (live.length) box.appendChild(el("h4", { class: "section-sub-h", text: "Kokoro (CPU) — can be Alice's voice" }));
    live.forEach((v) => box.appendChild(card(v)));
    if (gpu.length) box.appendChild(el("h4", { class: "section-sub-h", text: "GPU engines — recorded samples" }));
    gpu.forEach((v) => box.appendChild(card(v)));
  }

  async function load() {
    const box = $("#voiceCards");
    try {
      const r = await fetch("/api/voice/voices", { credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) throw new Error(r.status + " " + r.statusText);
      const j = await r.json();
      state = { current: j.current, voices: j.voices || [] };
      $("#voicePath").textContent = j.path || "—";
      $("#voiceSample").textContent = j.sample ? `Every preview reads: “${j.sample}”` : "";
      render();
    } catch (e) {
      if (box) box.innerHTML = "";
      box?.appendChild(el("p", { class: "err", text: "Voice list unavailable: " + e.message }));
    }
  }

  $("#voiceReloadBtn")?.addEventListener("click", load);
  window.aliceVoiceConfig = { load, stopPreview };
})();
