// Alice's own tools and permission gate for pi (see src/kernels/tool_bridge.py).
//
// Registers every tool the bridge serves as `mcp__<server>__<tool>`, and asks
// the daemon's PreToolUse hooks before ANY tool runs, built-in ones included.
// Fails closed: no answer, a bad answer or a missing bridge blocks the call.
import http from "node:http";

const baseUrl = process.env.ALICE_TOOL_BRIDGE_URL;
const token = process.env.ALICE_TOOL_BRIDGE_TOKEN;
// Commands pi starts inherit its environment; they have no business here.
delete process.env.ALICE_TOOL_BRIDGE_URL;
delete process.env.ALICE_TOOL_BRIDGE_TOKEN;

// node:http, not fetch: fetch gives up after 5 minutes without headers, and
// some of these tools legitimately run longer. The kernel's inactivity
// watchdog bounds them instead.
function post(path, body, signal) {
	return new Promise((resolve, reject) => {
		if (!baseUrl || !token) return reject(new Error("no bridge configured"));
		const data = Buffer.from(JSON.stringify(body));
		const req = http.request(
			new URL(path, baseUrl),
			{
				method: "POST",
				signal,
				headers: {
					"content-type": "application/json",
					accept: "application/json, text/event-stream",
					"content-length": data.length,
					authorization: `Bearer ${token}`,
				},
			},
			(res) => {
				const chunks = [];
				res.on("data", (c) => chunks.push(c));
				res.on("error", reject);
				res.on("end", () => {
					if (res.statusCode !== 200) return reject(new Error(`bridge answered ${res.statusCode}`));
					try {
						resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
					} catch (err) {
						reject(err);
					}
				});
			},
		);
		req.on("error", reject);
		req.end(data);
	});
}

let nextId = 1;
async function rpc(server, method, params, signal) {
	const reply = await post(
		`/mcp/${encodeURIComponent(server)}`,
		{ jsonrpc: "2.0", id: nextId++, method, params },
		signal,
	);
	if (reply.error) throw new Error(reply.error.message);
	return reply.result;
}

function toPiContent(result) {
	const content = (result.content || []).map((c) =>
		c.type === "image"
			? { type: "image", data: c.data, mimeType: c.mimeType }
			: { type: "text", text: c.type === "text" ? c.text : JSON.stringify(c) },
	);
	return content.length ? content : [{ type: "text", text: "(no output)" }];
}

export default async function aliceBridgeExtension(pi) {
	// First, so a failure below leaves the gate closed rather than absent.
	pi.on("tool_call", async (event) => {
		try {
			const verdict = await post("/gate", {
				tool_name: event.toolName,
				tool_input: event.input,
				tool_use_id: event.toolCallId,
			});
			if (verdict && verdict.allow === true) return undefined;
			return { block: true, reason: (verdict && verdict.reason) || "Blocked by the permission rules." };
		} catch (err) {
			return { block: true, reason: `Blocked: the permission check could not run (${err.message}).` };
		}
	});

	const hello = await post("/hello", {});
	for (const server of hello.servers) {
		const { tools } = await rpc(server, "tools/list", {});
		for (const tool of tools) {
			const name = `mcp__${server}__${tool.name}`;
			const definition = {
				name,
				label: tool.name,
				description: tool.description || tool.name,
				parameters: tool.inputSchema || { type: "object", properties: {} },
				async execute(_id, params, signal) {
					const result = await rpc(server, "tools/call", { name: tool.name, arguments: params || {} }, signal);
					const content = toPiContent(result);
					if (result.isError) {
						// pi marks a call as failed only when it throws.
						throw new Error(content.map((c) => c.text || "").join("\n") || "tool failed");
					}
					return { content, details: { server, tool: tool.name } };
				},
			};
			pi.registerTool(definition);
			// Alice's instructions use the short name (_SEND_MESSAGE in kernel.py).
			if (name === "mcp__alice__send_message") {
				pi.registerTool({ ...definition, name: tool.name, description: `The same as ${name}.` });
			}
		}
	}
	await post("/ready", {});
}
