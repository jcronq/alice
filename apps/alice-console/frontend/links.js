// Config → Another Alice: messages between two households (backend/links_page.py, GET/POST /api/links).
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
    }
    n.append(...kids.filter(k => k !== null && k !== undefined && k !== ""));
    return n;
  };
  const visible = () => !!$('[data-panel="config"].active [data-section="links"].active');
  const when = (s) => new Date(s * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  let timer = null, busy = false, asks = 0, now = null, shown = "", leaving = "", moving = "";

  async function api(body) {
    const r = await fetch("/api/links", { credentials: "same-origin", ...(body ? {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) });
    if (r.status === 401) { location.href = `/login?next=${encodeURIComponent("/#config")}`; throw new Error("Signed out"); }
    const got = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(got.detail || r.statusText);
    return got;
  }

  async function load() {
    clearTimeout(timer);
    if (!visible()) return;
    const mine = ++asks;
    try {
      const got = await api();
      if (mine === asks && !busy) draw(got);
    } catch (e) {
      if (mine === asks && !busy) trouble(e.message);
    }
    clearTimeout(timer);
    timer = setTimeout(load, 3000);
  }

  // One request at a time. What it says goes beside ``at``, where the finger is.
  async function ask(body, at) {
    if (busy) return false;
    busy = true;
    asks += 1;                                // an answer on its way is out of date
    const say = at?.querySelector(".link-say");
    if (say) { say.className = "link-say"; say.textContent = body.do === "join" ? "Calling them…" : "One moment…"; }
    $("#linksRoot").setAttribute("aria-busy", "true");
    try {
      const got = await api(body);
      if (say) say.textContent = "";
      shown = "";
      draw(got);
      return true;
    } catch (e) {
      if (say) { say.className = "link-say err"; say.textContent = e.message; } else trouble(e.message);
      return false;
    } finally {
      busy = false;
      $("#linksRoot").removeAttribute("aria-busy");
      clearTimeout(timer);
      timer = setTimeout(load, 3000);
    }
  }

  const trouble = (text) => { $("#linksTrouble").textContent = text; $("#linksTrouble").hidden = !text; };
  const button = (text, cls, onclick) => el("button", { type: "button", class: cls, text, onclick });

  function draw(got) {
    now = got;
    trouble(got.unfit || got.warning || "");
    const sw = $("#linksSwitch");
    sw.setAttribute("aria-checked", String(got.on));
    sw.disabled = !!got.unfit;
    $("#linksState").textContent = got.on ? "On" : "Off";
    $("#linksState").className = `part-state ${got.on ? "running" : ""}`;
    $("#linksNew").hidden = !got.on;
    for (const id of ["#linkInviteName", "#linkJoinName"]) if (!$(id).value && document.activeElement !== $(id)) $(id).value = got.name;
    if (!$("#linkAddress").value && document.activeElement !== $("#linkAddress")) $("#linkAddress").value = got.address;
    if (got.port) $("#linkPort").textContent = got.port;
    drawInvitation(got.invitation);
    // Not drawn anew while nothing has changed: a finger or a screen reader may be on it.
    const next = JSON.stringify([got.on, got.partners, leaving, moving]);
    if (next === shown) return;
    if (moving && document.activeElement?.closest?.(".link-move")) return;
    shown = next;
    const focus = document.activeElement?.closest?.("#linksPartners [data-link]") && [document.activeElement.closest("[data-link]").dataset.link, document.activeElement.textContent];
    $("#linksPartners").replaceChildren(...got.partners.map(partner));
    if (focus) [...document.querySelectorAll(`#linksPartners [data-link="${CSS.escape(focus[0])}"] button`)].find(b => b.textContent === focus[1])?.focus();
  }

  function drawInvitation(i) {
    $("#linkInviteForm").hidden = !!i;
    $("#linkCode").hidden = !i;
    if (!i) return;
    if ($("#linkCodeText").textContent !== i.code) $("#linkCodeText").textContent = i.code;
    const min = Math.max(1, Math.ceil(i.left / 60));
    $("#linkCodeLeft").textContent = `It works once, for another ${min} ${min === 1 ? "minute" : "minutes"}. Their Alice will call yours at ${i.address}.`;
  }

  const CHIP = { up: ["Connected", "running"], down: ["Not connected", "failed"], off: ["Off", ""], paused: ["Paused", ""], paused_by_them: ["Paused by them", "starting"],
                 confirm: ["Is it them?", "starting"], waiting: ["Waiting for them", "starting"], ended: ["Ended by them", ""] };

  function partner(p) {
    const [word, colour] = CHIP[p.state] || [p.state, ""];
    const card = el("section", { class: "part link", "data-link": p.id },
      el("div", { class: "part-head" }, el("h3", { text: p.name }), el("span", { class: `part-state ${colour}`, text: word })));
    const line = (text, cls = "part-now") => card.append(el("p", { class: cls, text }));
    const say = el("p", { class: "link-say", role: "status" });
    const acts = el("div", { class: "link-acts" });
    const go = (body) => ask({ id: p.id, ...body }, card);

    if (p.state === "confirm" || p.state === "waiting") {
      line(p.state === "confirm" ? "They call themselves this. Ring the other owner up: do both of you see this number, and is the name right?"
        : "You have said yes. The other owner still has to, in their app. They see this number too:", "");
      card.append(el("p", { class: "link-number", text: p.number }));
      if (p.state === "confirm") {
        line("If the number is another one, somebody has got in between. Then tap No and make a new invitation.");
        acts.append(button("Yes, that's them", "btn-primary", () => go({ do: "confirm" })), button("No", "btn-link btn-danger", () => go({ do: "remove" })));
      } else acts.append(button("Cancel", "btn-link", () => go({ do: "remove" })));
    } else if (p.state === "ended") {
      line("They have ended the connection. For a new one, one of you invites the other again.");
      acts.append(button("Take it off the list", "btn-link", () => go({ do: "remove" })));
    } else {
      line(p.used ? `Last message: ${when(p.used)}.` : "No message yet.");
      if (!p.line && p.seen) line(`Last connected: ${when(p.seen)}.`);
      if (p.trouble) line(p.trouble);
      else if (p.state === "down") line(p.dials ? "Calling them…" : "Their Alice isn't calling in. She may be off, or have this switched off.");
      card.append(el("p", {}, el("strong", { text: "May: " }), "send your Alice messages, which she answers and may tell you about. "),
        el("p", {}, el("strong", { text: "May not: " }), "get files, use your Alice for anything, sign in, or reach your home network."));
      if (p.state !== "off") acts.append(p.paused ? button("Go on", "btn-primary", () => go({ do: "pause", on: false })) : button("Pause", "btn-link", () => go({ do: "pause", on: true })));
      if (p.dials && !p.line && p.state !== "off") acts.append(button("New address", "btn-link", () => { moving = moving === p.id ? "" : p.id; shown = ""; draw(now); $(".link-move input")?.focus(); }));
      acts.append(button("Remove", "btn-link btn-danger", () => { leaving = p.id; shown = ""; draw(now); $(".link-sure .btn-link")?.focus(); }));
    }
    if (moving === p.id && p.dials) {
      const box = el("input", { type: "text", value: p.address, "aria-label": "Their new address", autocapitalize: "off", autocorrect: "off", spellcheck: "false" });
      card.append(el("form", { class: "sec-form link-move", onsubmit: async (e) => {
        e.preventDefault();
        const to = box.value;
        box.blur();
        if (await go({ do: "move", address: to })) { moving = ""; shown = ""; draw(now); }
      } }, el("label", { text: "Their new address" }), box, el("button", { type: "submit", class: "btn-primary", text: "Save" })));
    }
    if (leaving === p.id && p.state !== "ended") {
      card.append(el("div", { class: "sec-ask link-sure" }, el("p", { text: `Remove ${p.name}? It ends at once. To connect again you need a new invitation.` }),
        el("div", { class: "link-acts" }, button("Yes, remove", "btn-link btn-danger", async () => { if (await go({ do: "remove" })) leaving = ""; }),
          button("Keep", "btn-link", () => { leaving = ""; shown = ""; draw(now); }))));
    } else card.append(acts);
    card.append(say);
    return card;
  }

  async function copy() {
    const text = $("#linkCodeText").textContent;
    let ok = false;
    try { await navigator.clipboard.writeText(text); ok = true; } catch {
      // Without https there is no clipboard: select it, so that it can be copied by hand.
      const range = document.createRange();
      range.selectNodeContents($("#linkCodeText"));
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      try { ok = document.execCommand("copy"); } catch { /* it stays selected */ }
    }
    $("#linkCopy").textContent = ok ? "Copied" : "Selected: copy it now";
    setTimeout(() => { $("#linkCopy").textContent = "Copy"; }, 3000);
  }

  $("#linksSwitch").addEventListener("click", () => { if (now) ask({ do: "switch", on: !now.on }, $("#linksMain")); });
  $("#linkInviteForm").addEventListener("submit", (e) => {
    e.preventDefault();
    ask({ do: "invite", name: $("#linkInviteName").value, address: $("#linkAddress").value }, $("#linkInvite"));
  });
  $("#linkJoinForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (await ask({ do: "join", name: $("#linkJoinName").value, code: $("#linkJoinCode").value }, $("#linkJoin"))) {
      $("#linkJoinCode").value = "";
      $("#linksPartners").scrollIntoView({ block: "start" });
    }
  });
  $("#linkCopy").addEventListener("click", copy);
  $("#linkWithdraw").addEventListener("click", () => ask({ do: "withdraw" }, $("#linkInvite")));
  document.addEventListener("console-tab", load);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  window.aliceLinks = { load };
})();
