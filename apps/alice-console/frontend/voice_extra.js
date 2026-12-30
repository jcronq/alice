// Settings → Talking: voice as an extra the owner switches on (backend/voice_extra.py).
// Only the owner's app loads this (backend/parts.py).
(() => {
  "use strict";
  const make = (tag, cls, text) => Object.assign(document.createElement(tag), { className: cls || "", textContent: text || "" });
  const call = async (what, method = "POST") => {
    const r = await fetch(`/api/voice-extra${what}`, { method, credentials: "same-origin" });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || "That didn't work.");
    return j;
  };
  const size = (mb) => (mb >= 1000 ? `${(mb / 1000).toFixed(1)} GB` : `${mb} MB`);
  let box, body, timer = null, address = "";

  const EXPECT = {
    good: "This computer is fast enough. She answers a spoken sentence about as quickly as a written one.",
    ok: "This computer can do it, with a pause: about five seconds to understand a sentence and begin to speak, longer when it is busy.",
    slow: "This computer is too slow to talk with comfortably. Having replies read aloud works, but takes a while.",
  };

  function button(text, cls, act) {
    const b = make("button", cls, text);
    b.type = "button";
    b.addEventListener("click", async () => {
      b.disabled = true;
      try { await act(); } catch (e) { body.append(Object.assign(make("p", "form-error", e.message), { role: "alert" })); b.disabled = false; }
    });
    return b;
  }

  function aboutMicrophone() {
    if (window.isSecureContext) return make("p", "muted", "The microphone works on this address.");
    const p = make("p", "voice-extra-note");
    p.append(make("strong", "", "On this address the microphone stays off. "),
      "Phones and browsers only allow it on a secure address (https). She can read her replies to you here all the same. ",
      address ? `Your secure address: ${address}` : "How to get a secure address is in “Your first ten minutes”, step “Away from home”.");
    return p;
  }

  function show(v) {
    clearTimeout(timer);
    body.replaceChildren();
    const m = v.measured;
    if (v.state === "working") {
      body.append(make("p", "", v.step === "models" ? "Fetching her voice and ears, then trying them…" : "Fetching the programs for speech…"));
      const bar = Object.assign(make("progress", "voice-extra-bar"), { max: 100, value: v.percent });
      bar.setAttribute("aria-label", "Download");
      body.append(bar, make("p", "muted", `${v.percent} % of ${size(v.disk_mb)}. You can close this page; it goes on.`));
      timer = setTimeout(load, 2000);
      return;
    }
    if (v.state === "on") {
      body.append(make("p", "", "On. Next to the message box there is a microphone, and her replies can be read aloud."));
      if (m) body.append(make("p", "muted", `Measured here: ${m.hear} seconds to understand and ${m.say} seconds to speak a sentence of ${Math.round(m.seconds)} seconds.`));
      body.append(aboutMicrophone(), button("Switch off", "btn-link", async () => { await call("/off"); await anew(); }));
      return;
    }
    if (v.state === "failed") body.append(Object.assign(make("p", "form-error", `${v.why} Nothing else is affected. What was fetched is kept, so trying again is quicker.`), { role: "alert" }));
    body.append(make("p", "", "Talk to Alice instead of typing, and have her answers read aloud. What you say is turned into text on this computer and nowhere else."));
    const facts = make("ul", "voice-extra-facts");
    facts.append(make("li", "", v.have ? "Everything is on this computer already; nothing to download." : `To download: about ${size(v.download_mb)}. On the disk: ${size(v.disk_mb)}.`));
    if (v.machine.too_old) facts.append(make("li", "", "This computer's processor is too old for it. Everything else works."));
    else if (v.verdict) facts.append(make("li", "", EXPECT[v.verdict]));
    body.append(facts, aboutMicrophone());
    if (v.machine.too_old) return;
    if (v.verdict) body.append(button(v.state === "failed" ? "Try again" : "Switch on", "btn-primary", async () => show(await call("/on"))));
    else {
      const b = button("Is this computer fast enough?", "btn-primary", async () => { b.textContent = "Testing, a few seconds…"; show(await call("/test")); });
      body.append(b);
    }
  }

  // The app starts anew: wait until it has gone and is back, then load everything fresh.
  async function anew() {
    body.replaceChildren(make("p", "", "The app starts anew. This takes a few seconds…"));
    await new Promise(r => setTimeout(r, 3000));
    for (let i = 0; i < 60; i++) {
      try { if ((await fetch("/healthz", { cache: "no-store" })).ok) break; } catch { /* not yet */ }
      await new Promise(r => setTimeout(r, 1000));
    }
    location.reload();
  }

  let was = "";
  async function load() {
    let v;
    try { v = await call("", "GET"); }
    catch { if (was === "working") return anew(); body.replaceChildren(make("p", "form-error", "Couldn't load this just now.")); return; }
    if (was === "working" && v.state === "on") return location.reload();
    was = v.state;
    show(v);
  }

  document.addEventListener("DOMContentLoaded", () => {
    const nav = document.querySelector(".config-sections"), shell = document.querySelector(".config-form-shell");
    if (!nav || !shell) return;
    const tab = make("button", "config-section-btn", "Talking ");
    tab.dataset.section = "talking";
    tab.append(make("span", "dim", "· microphone and voice"));
    box = make("section", "config-section");
    box.dataset.section = "talking";
    const head = make("header", "config-section-head");
    head.append(make("h2", "", "Talking with Alice"));
    body = make("div", "voice-extra");
    box.append(head, body);
    nav.append(tab); shell.append(box);
    tab.addEventListener("click", () => {
      document.querySelectorAll(".config-section-btn").forEach(b => b.classList.toggle("active", b === tab));
      document.querySelectorAll(".config-section").forEach(s => s.classList.toggle("active", s === box));
      load();
    });
    fetch("/api/app", { credentials: "same-origin" }).then(r => r.json()).then(a => { address = a.address || ""; }).catch(() => {});
  });
})();
