// Replaces pi's bash, edit and write in a shadow run (see eval/pi_shadow).
// The model sees the same names, descriptions and parameters; a call goes to
// the bridge, which answers it without doing anything.
import http from "node:http";
import {
	createBashToolDefinition,
	createEditToolDefinition,
	createWriteToolDefinition,
} from "@earendil-works/pi-coding-agent";

// Read now: alice-bridge.js removes them from the environment.
const baseUrl = process.env.ALICE_TOOL_BRIDGE_URL;
const token = process.env.ALICE_TOOL_BRIDGE_TOKEN;

function post(path, body, signal) {
	return new Promise((resolve, reject) => {
		const data = Buffer.from(JSON.stringify(body));
		const req = http.request(
			new URL(path, baseUrl),
			{
				method: "POST",
				signal,
				headers: {
					"content-type": "application/json",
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
					resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
				});
			},
		);
		req.on("error", reject);
		req.end(data);
	});
}

export default async function shadowTools(pi) {
	const cwd = process.cwd();
	for (const make of [createBashToolDefinition, createEditToolDefinition, createWriteToolDefinition]) {
		const original = make(cwd);
		pi.registerTool({
			...original,
			async execute(_id, params, signal) {
				const result = await post("/mcp/pi", { name: original.name, arguments: params }, signal);
				const text = result.content.map((c) => c.text).join("\n");
				if (result.isError) throw new Error(text);
				return { content: [{ type: "text", text }], details: undefined };
			},
		});
	}
	await post("/mcp/pi", { ready: true });
}
