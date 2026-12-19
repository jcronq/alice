// alice-console — pi model registry (pi-models.json) form helpers.
//
// Pure functions only (no DOM): number parsing/formatting, the per-field
// help text and the model ⇄ payload serialisation used by the Providers
// editor in app.js. Loaded as a classic script (window.PiModelsForm) and
// required directly by the node unit tests (module.exports).
//
// Help text is grounded in pi-coding-agent 0.71.0 (the version pinned in
// sandbox/Dockerfile): core/model-registry.js, core/agent-session.js,
// core/compaction/compaction.js, pi-ai providers/openai-completions.js,
// providers/simple-options.js, providers/transform-messages.js, models.js
// — and apps/alice-llm-proxy (model/alias routing).

(function (root) {
  "use strict";

  // pi's own value when the key is absent from the model entry.
  const PI_DEFAULTS = { contextWindow: 128000, maxTokens: 16384 };

  const HELP = {
    id:
      "The model name pi puts in every request. alice-llm-proxy must know it " +
      "(a name or alias in its config.yaml) or the request fails with " +
      "\"Invalid model name\"; the proxy then swaps in the llama-server's own " +
      "model. Model settings pick it as <provider>/<id>, so renaming it breaks them.",
    name:
      "Label only, shown in pi's model lists. Never sent to the server. " +
      "Blank uses the ID.",
    contextWindow:
      "How many tokens pi believes the model can hold. pi compacts the " +
      "conversation (summarises older history) once it passes this minus a " +
      "16,384-token reserve, and compacts + retries once on an overflow error. " +
      "Keep it at or below llama-server's per-slot context (\"ctx\" on the " +
      "Inference tab): larger risks overflow errors. Unset = 128,000.",
    maxTokens:
      "Per-reply generation cap, sent as max_completion_tokens. On reasoning " +
      "models it covers thinking plus the answer, so too low cuts replies off. " +
      "pi never sends more than 32,000 whatever is set here. Shows as " +
      "\"gen n / N\" on the Inference tab. Unset = 16,384.",
    reasoning:
      "Whether pi treats this as a thinking model. Off forces pi's thinking " +
      "level to \"off\" and sends no thinking/effort parameters. On lets " +
      "Alice's reasoning-effort setting through, and sends the system prompt " +
      "as a \"developer\" message. Thinking the server returns is shown " +
      "separately from the reply either way.",
    input:
      "Content types the model accepts. Image on: pasted images and images " +
      "from pi's read tool are sent to the model. Off: pi replaces them with " +
      "a \"model does not support images\" note. Text is always sent.",
    cost:
      "Accounting only: dollars per 1 million tokens, used for pi's usage " +
      "cost totals. Never sent to the server. 0 for local models.",
  };

  const DIGITS = /^[0-9]+$/;

  /** "262,144" / "262 144" / "262144" → 262144; "" → null; junk → NaN. */
  function parseIntInput(text) {
    const s = String(text == null ? "" : text).replace(/[,\s_'’]/g, "");
    if (s === "") return null;
    if (!DIGITS.test(s)) return NaN;
    return Number(s);
  }

  /** "0.15" / "1,000" / "" → number (≥0); junk → NaN. */
  function parseCostInput(text) {
    const s = String(text == null ? "" : text).replace(/[,\s_]/g, "");
    if (s === "") return 0;
    if (!/^(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(s)) return NaN;
    return Number(s);
  }

  /** 262144 → "262,144" (en-US grouping, independent of browser locale). */
  function formatInt(n) {
    if (n == null || n === "" || !Number.isFinite(Number(n))) return n == null ? "" : String(n);
    return Math.trunc(Number(n)).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  /** Validation for one model's edit state → list of messages. */
  function validateModel(m) {
    const errs = [];
    if (!String(m.id || "").trim()) errs.push("ID is required");
    for (const [k, label] of [["contextWindow", "Context window"], ["maxTokens", "Max output"]]) {
      const v = m[k];
      if (!(Number.isInteger(v) && v > 0)) errs.push(`${label} must be a whole number above 0`);
    }
    for (const k of ["input_cost", "output_cost", "cache_read_cost", "cache_write_cost"]) {
      const v = m[k];
      if (!(typeof v === "number" && Number.isFinite(v) && v >= 0)) errs.push("Costs must be numbers ≥ 0");
    }
    if (!Array.isArray(m.input)) errs.push("Input must be a list");
    return [...new Set(errs)];
  }

  /** Structured model from /api/config/pi-models/structured → edit state. */
  function toEditState(m) {
    return {
      ...m,
      input: Array.isArray(m.input) ? m.input.slice() : ["text"],
      contextWindow: m.contextWindow == null ? PI_DEFAULTS.contextWindow : m.contextWindow,
      maxTokens: m.maxTokens == null ? PI_DEFAULTS.maxTokens : m.maxTokens,
      input_cost: m.input_cost ?? 0,
      output_cost: m.output_cost ?? 0,
      cache_read_cost: m.cache_read_cost ?? 0,
      cache_write_cost: m.cache_write_cost ?? 0,
      reasoning: !!m.reasoning,
    };
  }

  /** Edit state → apply payload. Keeps _raw/_extras so nothing is lost. */
  function toPayload(m) {
    const out = {};
    for (const [k, v] of Object.entries(m)) {
      if (k.startsWith("_ui")) continue;  // UI-only scratch (raw input text)
      out[k] = v;
    }
    out.id = String(m.id || "").trim();
    out.name = String(m.name || "").trim();
    return out;
  }

  /** Toggle an input kind, keeping the existing order. */
  function setInputKind(list, kind, on) {
    const cur = Array.isArray(list) ? list.slice() : ["text"];
    const has = cur.includes(kind);
    if (on && !has) cur.push(kind);
    if (!on && has) cur.splice(cur.indexOf(kind), 1);
    return cur;
  }

  function newModel() {
    return {
      id: "", name: "", reasoning: false, input: ["text"],
      contextWindow: 32768, maxTokens: 8192,
      input_cost: 0, output_cost: 0, cache_read_cost: 0, cache_write_cost: 0,
      _extras: {},
    };
  }

  const api = {
    PI_DEFAULTS, HELP, parseIntInput, parseCostInput, formatInt,
    validateModel, toEditState, toPayload, setInputKind, newModel,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.PiModelsForm = api;
})(typeof window !== "undefined" ? window : globalThis);
