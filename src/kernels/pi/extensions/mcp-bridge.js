// Alice pi extension: bridge streamable-HTTP MCP servers into pi tools.
//
// Pi has no MCP client. This extension reads a Claude-Code-style
// `.mcp.json` config ({"mcpServers": {"<name>": {"type": "http", "url":
// "...", "headers": {...}}}}) from $ALICE_PI_MCP_CONFIG (fallback
// $HOME/alice-mind/config/mcp-servers.json), runs the MCP handshake
// against each http server, and registers every remote tool as
// `mcp__<server>__<tool>`. PiKernel adds the same names to `--tools`
// (pi filters extension tools against that allowlist); see
// src/kernels/pi/mcp_bridge.py. A server that is down is skipped with a
// stderr warning — it never breaks pi startup.
//
// Progress (2026-12-19): every tools/call carries `_meta.progressToken`.
// A server that answers with `text/event-stream` may interleave MCP
// `notifications/progress` before the response; each one is forwarded
// to pi as an `onUpdate` partial result whose `details.alice_progress`
// = {progress, total, message}. Pi emits that as `tool_execution_update`
// (the kernel's stall watchdog counts it as activity; the console shows
// `message`, e.g. "waiting on ComfyUI · position 7"). Servers that reply
// with plain JSON are unaffected. Per-call budget:
// $ALICE_PI_MCP_CALL_TIMEOUT_MS (default 600000).

import { readFileSync } from "node:fs";
import { join } from "node:path";

const PROTOCOL_VERSION = "2025-06-18";
const LIST_TIMEOUT_MS = 5_000;
const CALL_TIMEOUT_MS = (() => {
	const v = Number(process.env.ALICE_PI_MCP_CALL_TIMEOUT_MS);
	return Number.isFinite(v) && v > 0 ? v : 600_000;
})();
const PROGRESS_MESSAGE_CAP = 120;

function warn(msg) {
	process.stderr.write(`[alice-mcp-bridge] ${msg}\n`);
}

// Must match kernels.pi.mcp_bridge.pi_tool_name.
function sanitize(name) {
	return String(name).replace(/[^A-Za-z0-9_-]/g, "_");
}

function loadConfig() {
	const path =
		process.env.ALICE_PI_MCP_CONFIG ||
		join(process.env.HOME || "/home/alice", "alice-mind", "config", "mcp-servers.json");
	let data;
	try {
		data = JSON.parse(readFileSync(path, "utf8"));
	} catch (err) {
		if (err && err.code !== "ENOENT") warn(`cannot read ${path}: ${err.message}`);
		return {};
	}
	const servers = data && typeof data === "object" ? data.mcpServers : undefined;
	return servers && typeof servers === "object" ? servers : {};
}

function combineSignals(signal, timeoutMs) {
	const t = AbortSignal.timeout(timeoutMs);
	return signal ? AbortSignal.any([signal, t]) : t;
}

class McpHttpClient {
	constructor(name, url, headers) {
		this.name = name;
		this.url = url;
		this.headers = headers || {};
		this.sessionId = undefined;
		this.nextId = 1;
		this.instructions = undefined;
	}

	_headers() {
		const h = {
			"Content-Type": "application/json",
			Accept: "application/json, text/event-stream",
			...this.headers,
		};
		if (this.sessionId) {
			h["Mcp-Session-Id"] = this.sessionId;
			h["MCP-Protocol-Version"] = PROTOCOL_VERSION;
		}
		return h;
	}

	async _post(body, signal) {
		return fetch(this.url, {
			method: "POST",
			headers: this._headers(),
			body: JSON.stringify(body),
			signal,
		});
	}

	async request(method, params, { timeoutMs, signal, onNotification } = {}) {
		const id = this.nextId++;
		const res = await this._post(
			{ jsonrpc: "2.0", id, method, params: params ?? {} },
			combineSignals(signal, timeoutMs ?? LIST_TIMEOUT_MS),
		);
		if (!res.ok) {
			const text = await res.text().catch(() => "");
			const err = new Error(`${method}: HTTP ${res.status} ${text.slice(0, 300)}`);
			err.status = res.status;
			throw err;
		}
		const sid = res.headers.get("mcp-session-id");
		if (sid) this.sessionId = sid;
		const ctype = res.headers.get("content-type") || "";
		let messages = [];
		if (ctype.includes("text/event-stream")) {
			// Read the stream incrementally so progress notifications
			// reach pi while the call is still running.
			const handle = (payload) => {
				let m;
				try {
					m = JSON.parse(payload);
				} catch {
					return; // ignore non-JSON SSE data
				}
				if (m && m.id === undefined && typeof m.method === "string") {
					if (onNotification) {
						try {
							onNotification(m);
						} catch (err) {
							warn(`${this.name}: notification handler failed: ${err.message}`);
						}
					}
					return;
				}
				messages.push(m);
			};
			let buf = "";
			let data = [];
			const flushEvent = () => {
				if (data.length) handle(data.join("\n"));
				data = [];
			};
			const decoder = new TextDecoder();
			for await (const chunk of res.body) {
				buf += decoder.decode(chunk, { stream: true });
				let nl;
				while ((nl = buf.search(/\r?\n/)) >= 0) {
					const line = buf.slice(0, nl);
					buf = buf.slice(buf[nl] === "\r" ? nl + 2 : nl + 1);
					if (line === "") flushEvent();
					else if (line.startsWith("data:")) data.push(line.slice(5).trim());
				}
				if (messages.some((m) => m && m.id === id)) break;
			}
			buf += decoder.decode();
			for (const line of buf.split(/\r?\n/)) {
				if (line.startsWith("data:")) data.push(line.slice(5).trim());
			}
			flushEvent();
		} else {
			const text = await res.text();
			const parsed = JSON.parse(text);
			messages = Array.isArray(parsed) ? parsed : [parsed];
		}
		const msg = messages.find((m) => m && m.id === id);
		if (!msg) throw new Error(`${method}: no JSON-RPC response in body`);
		if (msg.error) {
			throw new Error(`${method}: ${msg.error.message ?? JSON.stringify(msg.error)}`);
		}
		return msg.result ?? {};
	}

	async notify(method, params) {
		try {
			await this._post(
				{ jsonrpc: "2.0", method, ...(params ? { params } : {}) },
				AbortSignal.timeout(LIST_TIMEOUT_MS),
			);
		} catch (err) {
			warn(`${this.name}: ${method} failed: ${err.message}`);
		}
	}

	async initialize() {
		this.sessionId = undefined;
		const result = await this.request("initialize", {
			protocolVersion: PROTOCOL_VERSION,
			capabilities: {},
			clientInfo: { name: "alice-pi-mcp-bridge", version: "1" },
		});
		if (typeof result.instructions === "string" && result.instructions.trim()) {
			this.instructions = result.instructions.trim();
		}
		await this.notify("notifications/initialized");
	}

	async listTools() {
		const tools = [];
		let cursor;
		for (let page = 0; page < 50; page++) {
			const result = await this.request("tools/list", cursor ? { cursor } : {});
			for (const t of result.tools ?? []) {
				if (t && typeof t.name === "string") tools.push(t);
			}
			cursor = result.nextCursor;
			if (!cursor) break;
		}
		return tools;
	}

	async callTool(name, args, signal, onProgress) {
		const token = `alice-${process.pid}-${this.nextId}`;
		const params = { name, arguments: args ?? {}, _meta: { progressToken: token } };
		const onNotification = (m) => {
			if (m.method !== "notifications/progress" || !onProgress) return;
			const p = m.params || {};
			if (p.progressToken !== undefined && p.progressToken !== token) return;
			onProgress(p);
		};
		const opts = { timeoutMs: CALL_TIMEOUT_MS, signal, onNotification };
		try {
			return await this.request("tools/call", params, opts);
		} catch (err) {
			// 404 on a session-bearing request = session expired
			// (server restart). Re-handshake once and retry.
			if (err.status === 404 && this.sessionId) {
				await this.initialize();
				return await this.request("tools/call", params, opts);
			}
			throw err;
		}
	}
}

// Metadata-only progress line for pi's onUpdate (see header comment).
function progressUpdate(p) {
	let message = typeof p.message === "string" ? p.message.replace(/\s+/g, " ").trim() : "";
	if (message.length > PROGRESS_MESSAGE_CAP) message = `${message.slice(0, PROGRESS_MESSAGE_CAP - 1)}…`;
	const prog = {};
	if (typeof p.progress === "number") prog.progress = p.progress;
	if (typeof p.total === "number") prog.total = p.total;
	if (message) prog.message = message;
	return {
		content: [{ type: "text", text: message || "working…" }],
		details: { alice_progress: prog },
	};
}

// MCP inputSchema is plain JSON Schema. pi-ai validates tool arguments
// with TypeBox's Compile(), which accepts raw JSON Schema objects, so
// no Type.Unsafe wrapping is needed — just guarantee an object schema.
function toParameters(inputSchema) {
	const schema =
		inputSchema && typeof inputSchema === "object" ? { ...inputSchema } : {};
	delete schema.$schema;
	if (!schema.type) schema.type = "object";
	if (schema.type === "object" && !schema.properties) schema.properties = {};
	return schema;
}

function toPiContent(result) {
	const out = [];
	for (const item of result.content ?? []) {
		if (!item || typeof item !== "object") continue;
		if (item.type === "text") {
			out.push({ type: "text", text: String(item.text ?? "") });
		} else if (item.type === "image" && item.data) {
			out.push({ type: "image", data: item.data, mimeType: item.mimeType || "image/png" });
		} else if (item.type === "resource" && item.resource) {
			const r = item.resource;
			out.push({
				type: "text",
				text: typeof r.text === "string" ? r.text : `[resource ${r.uri ?? ""} (${r.mimeType ?? "binary"})]`,
			});
		} else if (item.type === "resource_link") {
			out.push({ type: "text", text: `[resource link ${item.uri ?? ""}${item.name ? ` ${item.name}` : ""}]` });
		} else if (item.type === "audio") {
			out.push({ type: "text", text: `[audio content (${item.mimeType ?? "unknown"}) omitted]` });
		}
	}
	if (out.length === 0 && result.structuredContent !== undefined) {
		out.push({ type: "text", text: JSON.stringify(result.structuredContent) });
	}
	if (out.length === 0) out.push({ type: "text", text: "(no content)" });
	return out;
}

function firstLine(text, max = 160) {
	const line = String(text ?? "").split("\n").find((l) => l.trim()) ?? "";
	return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}

async function bridgeServer(pi, name, cfg) {
	const client = new McpHttpClient(name, cfg.url, cfg.headers);
	await client.initialize();
	const tools = await client.listTools();
	let first = true;
	for (const tool of tools) {
		const piName = `mcp__${sanitize(name)}__${sanitize(tool.name)}`;
		const description = tool.description || `MCP tool ${tool.name} from server ${name}.`;
		const def = {
			name: piName,
			label: `${name}: ${tool.title || tool.annotations?.title || tool.name}`,
			description,
			promptSnippet: firstLine(description),
			parameters: toParameters(tool.inputSchema),
			async execute(_toolCallId, params, signal, onUpdate) {
				const onProgress = onUpdate ? (p) => onUpdate(progressUpdate(p)) : undefined;
				const result = await client.callTool(tool.name, params, signal, onProgress);
				const content = toPiContent(result);
				if (result.isError) {
					const msg = content
						.filter((c) => c.type === "text")
						.map((c) => c.text)
						.join("\n");
					throw new Error(msg || `${piName} failed`);
				}
				return { content, details: { server: name, tool: tool.name } };
			},
		};
		if (first && client.instructions) {
			// Pi appends guidelines flat with no tool prefix — name the server.
			def.promptGuidelines = [`MCP server "${name}" (tools prefixed ${`mcp__${sanitize(name)}__`}): ${client.instructions}`];
		}
		first = false;
		pi.registerTool(def);
	}
	return tools.length;
}

export default async function aliceMcpBridgeExtension(pi) {
	const servers = loadConfig();
	await Promise.all(
		Object.entries(servers).map(async ([name, cfg]) => {
			if (!cfg || typeof cfg !== "object") return;
			if (cfg.type !== "http") {
				warn(`skipping server "${name}": unsupported type ${JSON.stringify(cfg.type)} (only "http")`);
				return;
			}
			if (typeof cfg.url !== "string" || !cfg.url) {
				warn(`skipping server "${name}": missing url`);
				return;
			}
			try {
				const n = await bridgeServer(pi, name, cfg);
				warn(`server "${name}": registered ${n} tool(s)`);
			} catch (err) {
				warn(`skipping server "${name}" (${cfg.url}): ${err.message}`);
			}
		}),
	);
}
