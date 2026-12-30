// "Model notes": every AI model we've tried, read from the notes files
// (backend/model_notes.py, GET /api/nav/model-notes). Read-only. Not to be
// confused with the System > Models tab, which is LiteLLM configuration.
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const el = (tag, cls, ...kids) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    n.append(...kids.filter(k => k !== null && k !== undefined && k !== ""));
    return n;
  };
  const TESTED = { tested: "Tested", used: "Used, not measured", none: "Not tested" };
  const SECTIONS = [["strengths", "Good at"], ["weaknesses", "Weak spots"], ["speed", "Speed"],
                    ["compared", "Compared with"], ["lessons", "Settings that matter"]];
  const FACTS = [["version", "Version"], ["size", "Size"], ["quantisation", "Quantisation"], ["memory", "Memory"],
                 ["runs_on", "Runs on"], ["licence", "Licence"], ["tried", "First tried"]];
  // "PR 12 · 2026-01-02", without repeating a date the source already carries.
  const cite = (c) => [c.source, c.source.includes(c.date) ? "" : c.date].filter(Boolean).join(" · ");
  const sentence = (t) => t.charAt(0).toUpperCase() + t.slice(1);
  let data = null;
  let filter = "all";

  const words = () => $("#mnSearch").value.toLowerCase().split(/\s+/).filter(Boolean);
  const has = (text, ws) => ws.every(w => text.includes(w));
  const textOf = (m) => JSON.stringify([m, data.titles[m.job], m.also.map(j => data.titles[j]), TESTED[m.tested]]).toLowerCase();

  function claim(c) {
    const src = el("span", "mn-src", c.basis === "maker" ? el("b", "", "The maker's claim, not tested by us. ") : null,
      cite(c));
    return el("li", c.basis === "maker" ? "mn-maker" : "", c.against ? el("b", "", `${c.against}: `) : null, c.text, src);
  }
  function modelRow(m) {
    const d = el("details", "mn-model");
    d.id = `mn-${m.id}`;
    const line = [m.size, m.runs_on].filter(Boolean).join(" · ");
    d.append(el("summary", "", el("span", "mn-name", m.name), el("span", "mn-tags",
      el("span", `mn-tag mn-${m.status.replace(/ /g, "-")}`, m.status),
      el("span", `mn-tag mn-t-${m.tested}`, TESTED[m.tested])),
      line ? el("span", "mn-line", line) : null));
    const body = el("div", "mn-body");
    if (m.status_note) body.append(el("p", "", sentence(m.status_note)));
    for (const [key, title] of SECTIONS) {
      if (m[key].length) body.append(el("h4", "", title), el("ul", "", ...m[key].map(claim)));
    }
    const facts = FACTS.filter(([k]) => m[k]).flatMap(([k, t]) => [el("dt", "", t), el("dd", "", m[k])]);
    if (m.also.length) facts.push(el("dt", "", "Also for"), el("dd", "", m.also.map(j => data.titles[j]).join(", ")));
    if (facts.length) body.append(el("h4", "", "Facts"), el("dl", "", ...facts));
    if (m.sources.length) body.append(el("h4", "", "More to read"), el("ul", "mn-more", ...m.sources.map(s => el("li", "", s))));
    d.append(body);
    return d;
  }
  function openModel(id) {
    const show = () => document.getElementById(`mn-${id}`);
    if (!show()) { $("#mnSearch").value = ""; filter = "all"; render(); }
    const d = show(); if (!d) return;
    d.open = true;
    d.scrollIntoView({ block: "start", behavior: "smooth" });
  }
  function jump(ref) {
    const b = el("button", "mn-jump", ref.name);
    b.type = "button";
    b.addEventListener("click", () => openModel(ref.id));
    return b;
  }
  function pickCard(p) {
    const card = el("li", "mn-pick", el("div", "mn-job", data.titles[p.job]));
    card.append(p.pick ? jump(p.pick) : el("span", "mn-nopick", "No pick yet"));
    if (p.reason) card.append(el("p", "", p.reason));
    if (p.runner_up) card.append(el("p", "mn-second", "Runner-up: ", jump(p.runner_up),
      p.runner_up_reason ? ` ${p.runner_up_reason}` : ""));
    if (p.source) card.append(el("span", "mn-src", cite(p)));
    return card;
  }
  function render() {
    const ws = words();
    const found = data.models.filter(m => !ws.length || has(textOf(m), ws));
    const shown = found.filter(m => filter === "all" || m.tested === filter);
    const count = (k) => found.filter(m => k === "all" || m.tested === k).length;
    $("#mnFilters").replaceChildren(...[["all", "All"], ...Object.entries(TESTED)].map(([k, t]) => {
      const b = el("button", `mn-chip${filter === k ? " on" : ""}`, `${t} `, el("span", "count", String(count(k))));
      b.type = "button"; b.dataset.filter = k; b.setAttribute("aria-pressed", String(filter === k));
      b.addEventListener("click", () => { filter = k; render(); });
      return b;
    }));
    // The picks answer "which one"; a filter on the list below doesn't change them, a search does.
    const picks = data.picks.filter(p => !ws.length || has(JSON.stringify([p, data.titles[p.job]]).toLowerCase(), ws));
    $("#mnPicksWrap").hidden = !picks.length;
    $("#mnPicks").replaceChildren(...picks.map(pickCard));
    $("#mnGroups").replaceChildren(...data.jobs.flatMap(j => {
      const rows = shown.filter(m => m.job === j.id);
      return rows.length ? [el("h3", "group-head", `${j.title} `, el("span", "count", String(rows.length))),
                            el("div", "mn-group", ...rows.map(modelRow))] : [];
    }));
    $("#mnEmpty").hidden = shown.length > 0;
    $("#mnEmpty").textContent = data.models.length ? "Nothing matches." : "No notes yet.";
  }
  async function load() {
    try {
      const r = await fetch("/api/nav/model-notes", { credentials: "same-origin" });
      if (!r.ok) throw new Error(`the console answered ${r.status}`);
      const next = await r.json();
      $("#mnErr").hidden = true;
      if (JSON.stringify(next) === JSON.stringify(data)) return;   // same notes: keep what's open
      data = next;
      render();
      window.consoleRead?.mount($("#mnRead"), data.models.length ? "models" : "");
    } catch (e) {
      $("#mnErr").hidden = false;
      $("#mnErr").textContent = `Couldn't load the notes: ${e.message}`;
    }
  }
  document.addEventListener("console-tab", (e) => { if (e.detail.name === "model-notes") load(); });
  document.addEventListener("DOMContentLoaded", () => {
    $("#mnSearch").addEventListener("input", () => { if (data) render(); });
  });
})();
