// The console inside Alice's iPhone app (github jcronq/alice-ios, ios/App/Pages.swift).
//
// The app shows each view in a web view of its own, under its own title bar, and
// is known by its user agent. Here that means: no header and tab bar (style.css,
// html.in-app), and a link to another view is handed to the app, which opens it as
// the next screen, so that swiping back returns to this one as it was. Loaded in
// <head>, before anything is drawn. In a browser this file does nothing.
//
// To the app:    {title} the view's name; {open} an address of ours to open next.
// From the app:  consoleApp.talking(on), a conversation with Alice began or ended;
//                consoleApp.saying({full, said}), her answer and how much of it was heard; null: she is silent.
(() => {
  "use strict";
  if (!/\bAliceApp\/\d/.test(navigator.userAgent)) return;
  const root = document.documentElement;
  root.classList.add("in-app", "in-app-starting");
  const tell = (m) => { try { window.webkit.messageHandlers.alice.postMessage(m); } catch { /* not in the app */ } };
  const HAND = "aliceAppHand", HAND_MS = 10000;
  const opened = location.pathname + (location.hash || (location.pathname === "/" ? "#chat" : ""));
  let there = false;   // the view the app asked for is showing; until then the page is starting

  function ready() { there = true; root.classList.remove("in-app-starting"); }

  window.consoleApp = {
    // Asked before a view is shown. True: the app opens it, this page stays as it is.
    // ``hand``: what the next screen should do there (it is another page, and
    // sessionStorage isn't shared between web views).
    opens(url, hand) {
      if (url === opened) { ready(); return false; }
      if (!there) return false;
      try {
        if (hand) localStorage.setItem(HAND, JSON.stringify({ at: Date.now(), ...hand }));
        else localStorage.removeItem(HAND);
      } catch { /* full or off: it opens without */ }
      tell({ open: url });
      return true;
    },
    handed() {
      let h = null;
      try { h = JSON.parse(localStorage.getItem(HAND) || "null"); localStorage.removeItem(HAND); } catch { /* nothing */ }
      return h && Date.now() - h.at < HAND_MS ? h : null;
    },
    // The chat isn't ahead of her voice (web_components/alice_chat, ``saying``).
    // A chat that is only being opened asks for ``said`` itself.
    said: null,
    saying(x) { this.said = x; try { document.querySelector("alice-chat")?.saying?.(x); } catch { /* not drawn yet */ } },
    // During a conversation the app has the microphone and the loudspeaker. "ambient" lets a
    // sound here mix with that instead of taking the loudspeaker away from it.
    talking(on) { try { if (navigator.audioSession) navigator.audioSession.type = on ? "ambient" : "auto"; } catch { /* older iOS */ } },
  };

  document.addEventListener("DOMContentLoaded", () => {
    const title = document.getElementById("mobileTitle");
    const say = () => { if (there) tell({ title: title.textContent }); };
    new MutationObserver(say).observe(title, { childList: true, characterData: true, subtree: true });
    say();
    setTimeout(() => { ready(); say(); }, 1500);   // an address that is no view: show what there is
  });
})();
