// alice-console Config → Voice: TTS voice picker (preview + "Use this voice").
// Backend: backend/voice.py (/api/voice/voices, /preview/<id>, POST /voice).
// app.js calls window.aliceVoiceConfig.load() when the section opens.
// An ES module (index.html loads it with type="module") so it shares
// setAudioSession with <alice-chat>.
import { setAudioSession } from "/shared/alice-chat/chat-helpers.js";

{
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
    setAudioSession("playback");    // previews on the loudspeaker, not the earpiece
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

  // When does an open conversation end by itself?
  const QUIET = [[2, "2 minutes"], [30, "30 minutes"], [120, "2 hours"], [480, "8 hours"], [0, "Never, only when I end it"]];
  function renderQuiet(minutes) {
    const sel = $("#voiceQuiet");
    if (!sel || !Number.isInteger(minutes)) return;
    sel.innerHTML = "";
    const all = QUIET.some(([n]) => n === minutes) ? QUIET : [[minutes, `${minutes} minutes`], ...QUIET];
    for (const [n, text] of all) sel.appendChild(el("option", { value: n, text }));
    sel.value = String(minutes);
    sel.dataset.saved = sel.value;
  }
  $("#voiceQuiet")?.addEventListener("change", async (ev) => {
    const sel = ev.target;
    try {
      const r = await fetch("/api/voice/quiet", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ minutes: Number(sel.value) }),
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
      sel.dataset.saved = sel.value;
      flash(true, "Saved. It counts from the next conversation.");
    } catch (e) {
      sel.value = sel.dataset.saved;
      flash(false, "Couldn't save: " + e.message);
    }
  });

  async function load() {
    const box = $("#voiceCards");
    try {
      const r = await fetch("/api/voice/voices", { credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) throw new Error(r.status + " " + r.statusText);
      const j = await r.json();
      state = { current: j.current, voices: j.voices || [] };
      renderQuiet(j.quiet_min);
      $("#voicePath").textContent = j.path || "—";
      $("#voiceSample").textContent = j.sample ? `Every preview reads: “${j.sample}”` : "";
      render();
    } catch (e) {
      if (box) box.innerHTML = "";
      box?.appendChild(el("p", { class: "err", text: "Voice list unavailable: " + e.message }));
    }
  }

  // ───────────── Speakers: voice ID enrollment (backend/speaker.py) ─────────────
  // Per name: read each prompt aloud (tap to start, tap to stop), then Save
  // posts the clips; the server stores only an averaged embedding. Capture
  // matches push-to-talk (16 kHz mono WAV, noise suppression + AGC, no AEC),
  // so enrollment hears what identification will.
  let spk = { speakers: [], prompts: [], defaults: [], enabled: false };
  let enrolling = null;  // {name, clips: [Blob|null], idx, rec}

  const RATE = 16000;
  function resample(x, inRate) {
    if (inRate === RATE) return x;
    const n = Math.floor(x.length * RATE / inRate);
    const out = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      const t = i * inRate / RATE, j = Math.floor(t), f = t - j;
      out[i] = (x[j] || 0) * (1 - f) + (x[j + 1] || 0) * f;
    }
    return out;
  }
  function wavBlob(x) {
    const buf = new ArrayBuffer(44 + x.length * 2), v = new DataView(buf);
    const w = (o, str) => { for (let i = 0; i < str.length; i++) v.setUint8(o + i, str.charCodeAt(i)); };
    w(0, "RIFF"); v.setUint32(4, 36 + x.length * 2, true); w(8, "WAVE"); w(12, "fmt ");
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, RATE, true); v.setUint32(28, RATE * 2, true); v.setUint16(32, 2, true);
    v.setUint16(34, 16, true); w(36, "data"); v.setUint32(40, x.length * 2, true);
    for (let i = 0; i < x.length; i++) v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, x[i])) * 32767, true);
    return new Blob([buf], { type: "audio/wav" });
  }

  async function startRec() {
    // Inside the tap, synchronously: the session category first (iOS refuses
    // capture under "playback"), then the context and its resume().
    setAudioSession("play-and-record");
    const AC = window.AudioContext || window.webkitAudioContext;
    const ctx = new AC();
    const resumed = ctx.resume();
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: false, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    try { await resumed; } catch {}
    const src = ctx.createMediaStreamSource(stream);
    const proc = ctx.createScriptProcessor(2048, 1, 1);
    const sink = ctx.createGain(); sink.gain.value = 0;
    const rec = { ctx, stream, chunks: [], t0: Date.now(), track: stream.getAudioTracks()[0] || null };
    proc.onaudioprocess = (e) => rec.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    src.connect(proc); proc.connect(sink); sink.connect(ctx.destination);
    return rec;
  }
  async function stopRec(rec) {
    await new Promise((r) => setTimeout(r, 200));   // tail of the last word
    const t = rec.track;
    const diag = {                                   // why a take came back empty (iOS)
      session: (navigator.audioSession && navigator.audioSession.type) || "n/a",
      ctx: rec.ctx.state, track: t ? t.readyState : "none", muted: t ? t.muted : null,
      wall_s: Math.round((Date.now() - rec.t0) / 100) / 10,
    };
    rec.stream.getTracks().forEach((tr) => tr.stop());
    const n = rec.chunks.reduce((a, c) => a + c.length, 0);
    const x = new Float32Array(n);
    let o = 0; for (const c of rec.chunks) { x.set(c, o); o += c.length; }
    let peak = 0;
    for (let i = 0; i < x.length; i++) { const v = Math.abs(x[i]); if (v > peak) peak = v; }
    const rate = rec.ctx.sampleRate;
    try { await rec.ctx.close(); } catch {}
    setAudioSession("playback");
    Object.assign(diag, { samples: n, peak: Math.round(peak * 1e4) / 1e4 });
    return { blob: wavBlob(resample(x, rate)), secs: n / rate, peak, diag };
  }

  // Jason + Katie always listed; anyone else (Junie, …) is added by name.
  const added = new Map();   // slug → display, not yet saved
  function speakerNames() {
    const names = new Set(spk.defaults);
    spk.speakers.forEach((s) => names.add(s.name));
    added.forEach((_, k) => names.add(k));
    return [...names];
  }
  const slugOf = (display) => display.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");

  function addPersonRow() {
    const input = el("input", { class: "form-input add-person-name", type: "text",
      placeholder: "Name (e.g. Junie)", maxlength: "40", "aria-label": "New person's name" });
    const go = () => {
      const display = input.value.trim().replace(/\s+/g, " ");
      const slug = slugOf(display);
      if (!display || !/^[a-z]/.test(slug)) { flash(false, "Type a name that starts with a letter."); return; }
      if (speakerNames().includes(slug)) { flash(false, `${display} is already listed.`); return; }
      added.set(slug, display);
      beginEnroll(slug);
    };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
    return el("div", { class: "voice-actions add-person" }, [input,
      el("button", { class: "btn-primary add-person-btn", type: "button", text: "+ Add person", onclick: go })]);
  }

  function renderSpeakers() {
    const box = $("#speakerCards");
    if (!box) return;
    box.innerHTML = "";
    if (!spk.enabled) {
      box.appendChild(el("p", { class: "muted", text: "Voice is off on this host." }));
      return;
    }
    for (const name of speakerNames()) {
      const s = spk.speakers.find((x) => x.name === name);
      const display = (s && s.display) || added.get(name) || name.charAt(0).toUpperCase() + name.slice(1);
      const status = !s ? "Not enrolled"
        : s.stale ? "Enrolled with an older model: re-enroll"
        : `Enrolled ${String(s.enrolled_at || "").slice(0, 10)} · ${s.clips} clips`;
      const c = el("div", { class: "voice-card speaker-card", "data-speaker": name }, [
        el("div", { class: "voice-card-head" }, [
          el("h3", { text: display }),
          s && !s.stale ? el("span", { class: "voice-tag voice-tag--current", text: "Enrolled" }) : null,
        ]),
        el("p", { class: "muted voice-meta", text: status }),
        s && s.phone ? el("p", { class: "muted voice-meta speaker-phone" }, [
          `Also learned on the phone, ${String(s.phone.enrolled_at || "").slice(0, 10)} · `,
          `${Math.round(s.phone.speech_s || 0)} s, only used on calls `,
          el("button", { class: "btn-link btn-danger speaker-phone-delete", type: "button",
            text: "Delete", "aria-label": `Delete what was learned of ${display} on the phone`,
            onclick: () => deletePhone(name, display) }),
        ]) : null,
      ]);
      if (enrolling && enrolling.name === name) c.appendChild(enrollPanel());
      else {
        const acts = el("div", { class: "voice-actions" }, [
          el("button", { class: "btn-primary speaker-enroll", type: "button",
            text: s ? "Re-enroll" : "Enroll", onclick: () => beginEnroll(name) }),
        ]);
        if (s) acts.appendChild(el("button", { class: "btn-link btn-danger speaker-delete", type: "button",
          text: "Delete", onclick: () => deleteSpeaker(name, display) }));
        c.appendChild(acts);
      }
      box.appendChild(c);
    }
    if (!enrolling) box.appendChild(addPersonRow());
  }

  function beginEnroll(name) {
    if (enrolling && enrolling.rec) return;
    enrolling = { name, clips: spk.prompts.map(() => null), idx: 0, rec: null, err: "" };
    renderSpeakers();
  }

  function enrollPanel() {
    const e = enrolling;
    const done = e.clips.filter(Boolean).length;
    const clip = e.clips[e.idx];
    const panel = el("div", { class: "enroll-panel" }, [
      el("p", { class: "enroll-step muted", text: `Prompt ${e.idx + 1} of ${spk.prompts.length} · ${done} recorded` }),
      el("p", { class: "enroll-prompt", text: `“${spk.prompts[e.idx]}”` }),
    ]);
    const recBtn = el("button", {
      class: "btn-primary enroll-rec" + (e.rec ? " recording" : ""), type: "button",
      text: e.rec ? "■ Stop" : clip ? "● Re-record" : "● Record",
      onclick: () => toggleRec(),
    });
    const row = el("div", { class: "voice-actions" }, [recBtn]);
    if (clip && !e.rec) row.appendChild(el("span", { class: "enroll-got muted", text: `✓ ${clip.secs.toFixed(1)} s` }));
    if (!e.rec) {
      if (e.idx > 0) row.appendChild(el("button", { class: "btn-link", type: "button", text: "‹ Back",
        onclick: () => { e.idx -= 1; renderSpeakers(); } }));
      if (e.idx < spk.prompts.length - 1) row.appendChild(el("button", {
        class: "btn-link enroll-next", type: "button", text: "Next ›",
        onclick: () => { e.idx += 1; renderSpeakers(); } }));
      const save = el("button", { class: "btn-primary enroll-save", type: "button",
        text: e.saving ? "Saving…" : "Save", onclick: () => saveEnroll() });
      if (done < spk.prompts.length || e.saving) save.disabled = true;
      row.appendChild(save);
      row.appendChild(el("button", { class: "btn-link enroll-cancel", type: "button", text: "Cancel",
        onclick: () => { added.delete(e.name); enrolling = null; renderSpeakers(); } }));
    }
    panel.appendChild(row);
    if (e.err) panel.appendChild(el("p", { class: "err enroll-err", text: e.err }));
    return panel;
  }

  async function toggleRec() {
    const e = enrolling;
    if (!e) return;
    e.err = "";
    if (!e.rec) {
      try { e.rec = await startRec(); } catch (err) {
        e.err = "Mic unavailable: " + (err && err.message || err); e.rec = null;
      }
      renderSpeakers();
      return;
    }
    const rec = e.rec;
    e.rec = null;
    const clip = await stopRec(rec);
    const which = `Prompt ${e.idx + 1}`;
    if (clip.secs < 0.2 || clip.peak < 0.001) {
      // Nothing (or digital silence) came through: a capture problem, not short speech.
      console.warn("alice-console enrollment: mic delivered no audio", JSON.stringify(clip.diag));
      const d = clip.diag;
      e.err = `${which}: the mic isn't picking anything up (${clip.secs.toFixed(1)} s, `
        + `session ${d.session}, audio ${d.ctx}, track ${d.track}${d.muted ? " muted" : ""}). `
        + "Check the mic permission, then record again.";
    } else if (clip.secs < 1.5) {
      e.err = `${which}: only ${clip.secs.toFixed(1)} s recorded. Read the whole sentence, then tap Stop.`;
    } else {
      e.clips[e.idx] = clip;
      const next = e.clips.findIndex((c) => !c);
      if (next >= 0) e.idx = next;
    }
    renderSpeakers();
  }

  async function saveEnroll() {
    const e = enrolling;
    if (!e) return;
    e.saving = true; e.err = ""; renderSpeakers();
    const fd = new FormData();
    e.clips.forEach((c, i) => fd.append("clips", c.blob, `clip${i + 1}.wav`));
    if (added.has(e.name)) fd.append("display", added.get(e.name));
    try {
      const r = await fetch(`/api/voice/speakers/${encodeURIComponent(e.name)}`,
        { method: "PUT", body: fd, credentials: "same-origin" });
      let j = {};
      try { j = await r.json(); } catch {}
      if (!r.ok) {
        e.saving = false;
        e.err = j.detail || r.statusText;
        const m = /clip (\d+)/.exec(e.err);
        if (m) { e.idx = Number(m[1]) - 1; e.clips[e.idx] = null; }
        renderSpeakers();
        return;
      }
      enrolling = null;
      const shown = added.get(e.name) || e.name.charAt(0).toUpperCase() + e.name.slice(1);
      added.delete(e.name);
      flash(true, `Enrolled ${shown}'s voice (${j.clips} clips).`);
      await loadSpeakers();
    } catch (err) {
      e.saving = false; e.err = "Save failed: " + err.message; renderSpeakers();
    }
  }

  async function deleteSpeaker(name, display) {
    if (!window.confirm(`Delete ${display}'s voice enrollment? Voice messages from ${display} will show as unrecognized until re-enrolled.`)) return;
    const r = await fetch(`/api/voice/speakers/${encodeURIComponent(name)}`,
      { method: "DELETE", credentials: "same-origin" });
    if (r.ok) flash(true, `Deleted ${display}'s voice enrollment.`);
    else flash(false, "Delete failed: " + r.status);
    await loadSpeakers();
  }

  async function deletePhone(name, display) {
    if (!window.confirm(`Delete what Alice learned of ${display}'s voice on the phone? The enrollment from the console stays.`)) return;
    const r = await fetch(`/api/voice/speakers/${encodeURIComponent(name)}/phone`,
      { method: "DELETE", credentials: "same-origin" });
    if (r.ok) flash(true, `Deleted what was learned of ${display} on the phone.`);
    else flash(false, "Delete failed: " + r.status);
    await loadSpeakers();
  }

  async function loadSpeakers() {
    try {
      const r = await fetch("/api/voice/speakers", { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status + " " + r.statusText);
      spk = await r.json();
      $("#speakersNote").textContent =
        `Voice messages are tagged with who spoke. Each person reads ${spk.prompts.length} short sentences once. `
        + `Clips under ${spk.min_speech_s} s of speech aren't identified. Stored as an averaged voiceprint in ${spk.path} (never served).`;
    } catch (e) {
      spk = { speakers: [], prompts: [], defaults: [], enabled: false };
      $("#speakerCards").textContent = "Speaker list unavailable: " + e.message;
      return;
    }
    renderSpeakers();
  }

  // ───────────── Who is this? (backend/clusters.py) ─────────────
  let clusterPlayer = null;
  const ago = (ts) => {
    const s = Math.max(0, Date.now() / 1000 - ts);
    return s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago"
      : s < 129600 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " days ago";
  };
  async function loadClusters() {
    const box = $("#clusterCards");
    if (!box) return;
    let j;
    try {
      const r = await fetch("/api/voice/clusters", { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status + " " + r.statusText);
      j = await r.json();
    } catch (e) {
      box.textContent = "Unavailable: " + e.message;
      return;
    }
    box.innerHTML = "";
    if (!j.clusters.length) {
      box.appendChild(el("p", { class: "muted", text: "No unrecognized voices so far." }));
      return;
    }
    for (const c of j.clusters) {
      const lab = c.label;
      const input = el("input", { class: "form-input cluster-name", type: "text", maxlength: "40",
        placeholder: "Who is it? (e.g. Junie)", "aria-label": "Name for this voice" });
      if (lab) input.value = lab.display;
      const card = el("div", { class: "voice-card cluster-card", "data-cluster": c.cid }, [
        el("div", { class: "voice-card-head" }, [
          el("h3", { text: lab ? `Says they're ${lab.display}` : "Unrecognized voice" }),
          lab ? el("span", { class: "voice-tag voice-tag--gpu", text: "unconfirmed" }) : null,
        ]),
        el("p", { class: "muted voice-meta",
          text: `${c.n} clip${c.n === 1 ? "" : "s"} · first ${ago(c.first)} · last ${ago(c.last)}` }),
      ]);
      const play = el("button", { class: "btn-link cluster-play", type: "button", text: "▶ Play sample" });
      if (!c.has_sample) play.disabled = true;
      play.addEventListener("click", () => {
        if (!clusterPlayer) clusterPlayer = new Audio();
        if (!clusterPlayer.paused && clusterPlayer.dataset.cid === c.cid) { clusterPlayer.pause(); play.textContent = "▶ Play sample"; return; }
        clusterPlayer.src = `/api/voice/clusters/${c.cid}/sample`;
        clusterPlayer.dataset.cid = c.cid;
        clusterPlayer.onended = () => { play.textContent = "▶ Play sample"; };
        play.textContent = "■ Stop";
        clusterPlayer.play().catch((e) => { play.textContent = "▶ Play sample"; flash(false, "Couldn't play: " + e.message); });
      });
      const confirmBtn = el("button", { class: "btn-primary cluster-confirm", type: "button",
        text: lab ? "Confirm" : "This is…" });
      confirmBtn.addEventListener("click", async () => {
        const display = input.value.trim();
        if (!display) { flash(false, "Type a name first."); input.focus(); return; }
        const r = await fetch(`/api/voice/clusters/${c.cid}/confirm`, { method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ display }) });
        let k = {};
        try { k = await r.json(); } catch {}
        if (!r.ok) { flash(false, "Couldn't save: " + (k.detail || r.status)); return; }
        flash(true, k.merged ? `Added these clips to ${display}'s voice.` : `${display}'s voice is now recognised.`);
        loadSpeakers(); loadClusters();
      });
      const ignoreBtn = el("button", { class: "btn-link cluster-ignore", type: "button", text: "Not a person" });
      ignoreBtn.addEventListener("click", async () => {
        const r = await fetch(`/api/voice/clusters/${c.cid}/ignore`, { method: "POST", credentials: "same-origin" });
        flash(r.ok, r.ok ? "Marked as not a person; it won't be sent or asked about." : "Failed: " + r.status);
        loadClusters();
      });
      card.appendChild(el("div", { class: "voice-actions" }, [play, input, confirmBtn, ignoreBtn]));
      box.appendChild(card);
    }
  }

  // ───────────── Voice clips (backend/clips.py) ─────────────
  const fmtBytes = (n) => n >= 1e9 ? (n / 1e9).toFixed(2) + " GB" : n >= 1e6 ? (n / 1e6).toFixed(1) + " MB"
    : Math.round(n / 1e3) + " KB";
  const clipCount = (n) => `${n} clip${n === 1 ? "" : "s"}`;
  // Kept for good (backend/kept_audio.py): what is said there has to be what happens.
  const keptNote = (k, cap) => "What you say to Alice on this page, in the app and on your own calls, and what she says to you there, is kept until you "
    + "delete it: the sound, its words, whose voice it was, when, and where you said it. Nothing of it is deleted by "
    + "itself. Never kept: Fireside, table mode, "
    + (k.with_notice ? "calls with others before she has told them, " : "calls with anybody else, ")
    + "the sentences she learns your voice from on a call, and what isn't meant for her while she waits for her name. On calls and in the app, a voice she knows to be "
    + "somebody else's isn't kept either; on this page it stays on this machine, like Transcribe sessions, up to "
    + `${fmtBytes(cap)}, and there the oldest go first.`;
  function keptLines(k) {
    const out = [];
    if (k.on || k.there || k.count) {
      out.push(`Kept until you delete them: ${clipCount(k.there)} on the NAS (${fmtBytes(k.there_bytes)}), `
        + `${clipCount(k.count)} still on this machine (${fmtBytes(k.bytes)} of ${fmtBytes(k.limit_bytes)})`);
    }
    if (k.deleting) out.push("Everything of yours on the NAS will be deleted as soon as it answers.");
    else if (k.on && k.away) {
      out.push("The NAS doesn't answer. New clips wait on this machine; once that is full, nothing new is kept until it is back.");
    }
    if (k.others) out.push(`Others have ${clipCount(k.others)} of their own. Only they can hear or delete them.`);
    if (k.missed) out.push(`${clipCount(k.missed)} couldn't be kept because this machine had no room left for them.`);
    return out;
  }
  let clipNote = null;
  let clipsKept = false;
  async function loadClips() {
    const box = $("#clipStats");
    if (!box) return;
    try {
      const r = await fetch("/api/voice/clips", { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status + " " + r.statusText);
      const j = await r.json();
      const k = j.kept || {};
      clipsKept = !!(k.there || k.count);
      const note = $("#clipNote");
      clipNote ??= note.textContent;
      note.textContent = k.on ? keptNote(k, j.cap_bytes) : clipNote;
      box.replaceChildren(...[...keptLines(k), j.count
        ? `${clipCount(j.count)} · ${fmtBytes(j.bytes)} of ${fmtBytes(j.cap_bytes)} · ${j.path}`
        : `No ${k.on ? "other " : ""}clips stored · cap ${fmtBytes(j.cap_bytes)} · ${j.path}`]
        .map((text) => el("div", { text })));
      $("#clipsDeleteBtn").disabled = !j.count && !clipsKept;
    } catch (e) {
      box.textContent = "Clip log unavailable: " + e.message;
    }
  }
  $("#clipsDeleteBtn")?.addEventListener("click", async () => {
    if (!window.confirm(`Delete every stored voice clip of yours${clipsKept ? ", on the NAS too" : ""}? This can't be undone.`)) return;
    const r = await fetch("/api/voice/clips", { method: "DELETE", credentials: "same-origin" });
    let j = {};
    try { j = await r.json(); } catch {}
    flash(r.ok, !r.ok ? "Delete failed: " + r.status
      : j.later ? "Deleted here. The NAS doesn't answer; what is there is deleted as soon as it does."
        : `Deleted ${j.deleted} clip(s).`);
    loadClips(); loadClusters();
  });

  $("#voiceReloadBtn")?.addEventListener("click", load);
  const _loadVoices = load;
  window.aliceVoiceConfig = {
    load: () => { _loadVoices(); loadSpeakers(); loadClusters(); loadClips(); },
    stopPreview,
  };
  // Module scripts run after app.js: if Config → Voice is already open, fill it.
  if (document.querySelector('.config-section-btn.active[data-section="voice"]')
      && document.querySelector('.tab.active[data-tab="config"]')) window.aliceVoiceConfig.load();
}
