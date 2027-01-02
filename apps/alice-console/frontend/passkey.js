// alice-console passkeys (WebAuthn). Shared by the login page and the
// Account tab: window.alicePasskey = {supported, register, login}.
// Server: backend/security.py + setup_links.py (py_webauthn). Passkeys need
// a secure context: console.jcronq.com (or break-glass console-home) over https, or
// http://localhost in tests.
(() => {
  "use strict";
  const b64uToBuf = (s) => {
    const pad = "=".repeat((4 - (s.length % 4)) % 4);
    const bin = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  };
  const bufToB64u = (buf) => {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (const b of bytes) bin += String.fromCharCode(b);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  const post = async (url, body, signal) => {
    const r = await fetch(url, {
      method: "POST",
      signal,
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? "{}" : JSON.stringify(body),
    });
    let j = null;
    try { j = await r.json(); } catch {}
    if (!r.ok) {
      if (r.status === 429) throw new Error("Too many attempts — wait a few minutes and try again.");
      throw new Error((j && j.detail) || `request failed (${r.status})`);
    }
    return j;
  };
  const credToJSON = (c) => {
    const resp = c.response;
    const out = {
      id: c.id,
      rawId: bufToB64u(c.rawId),
      type: c.type,
      clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {},
      authenticatorAttachment: c.authenticatorAttachment || undefined,
      response: { clientDataJSON: bufToB64u(resp.clientDataJSON) },
    };
    if (resp.attestationObject) {
      out.response.attestationObject = bufToB64u(resp.attestationObject);
      if (resp.getTransports) out.response.transports = resp.getTransports();
    } else {
      out.response.authenticatorData = bufToB64u(resp.authenticatorData);
      out.response.signature = bufToB64u(resp.signature);
      if (resp.userHandle) out.response.userHandle = bufToB64u(resp.userHandle);
    }
    return out;
  };

  async function register(label) {
    const o = await post("/api/account/passkeys/register/options");
    const publicKey = {
      ...o,
      challenge: b64uToBuf(o.challenge),
      user: { ...o.user, id: b64uToBuf(o.user.id) },
      excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: b64uToBuf(c.id) })),
    };
    const cred = await navigator.credentials.create({ publicKey });
    return post("/api/account/passkeys/register/verify", { credential: credToJSON(cred), label });
  }

  async function setup(token, label) {
    const o = await post("/setup/passkey/options", { token });
    const publicKey = {
      ...o,
      challenge: b64uToBuf(o.challenge),
      user: { ...o.user, id: b64uToBuf(o.user.id) },
      excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: b64uToBuf(c.id) })),
    };
    const cred = await navigator.credentials.create({ publicKey });
    return post("/setup/passkey/verify", { token, credential: credToJSON(cred), label });
  }

  const login = () => prove("/login/passkey");
  // The same, while signed in: for what needs a sign-in from the last minutes.
  // ``signal`` ends the wait: a passkey window that never opens says nothing.
  const fresh = (signal) => prove("/api/account/fresh", signal);

  async function prove(at, signal) {
    return post(`${at}/verify`, await answer(at, signal), signal);
  }

  // The answer alone, for a request that takes it along with what it is for.
  async function answer(at = "/api/account/fresh", signal) {
    const o = await post(`${at}/options`, undefined, signal);
    const publicKey = {
      ...o,
      challenge: b64uToBuf(o.challenge),
      allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: b64uToBuf(c.id) })),
    };
    const cred = await navigator.credentials.get(signal ? { publicKey, signal } : { publicKey });
    return credToJSON(cred);
  }

  window.alicePasskey = {
    supported: () => window.isSecureContext && typeof window.PublicKeyCredential === "function",
    register,
    setup,
    login,
    fresh,
    answer,
  };
})();
