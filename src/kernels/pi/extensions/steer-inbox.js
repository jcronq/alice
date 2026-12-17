// Alice mid-turn steering for pi (see src/kernels/pi/steer.py).
//
// The speaking daemon drops one JSON file per follow-up message
// ({"id", "text"}) into $ALICE_PI_STEER_DIR while a pi turn runs. While
// the agent is running we poll that dir, claim each file (rename →
// .claimed, so a message is injected at most once), and queue it with
// pi's steer semantics: delivered after the current assistant turn's
// tool calls finish, before the next LLM call. Never mid-tool.
//
// Delivery is confirmed Python-side from the user `message_end` event on
// pi's JSON stream; anything still queued when pi exits is flushed by
// the daemon as the next turn.
import fs from "node:fs";
import path from "node:path";

const POLL_MS = Number(process.env.ALICE_PI_STEER_POLL_MS || 250);

export default function aliceSteerInboxExtension(pi) {
	const dir = process.env.ALICE_PI_STEER_DIR;
	if (!dir) return;

	let running = false;
	let timer = null;

	const poll = () => {
		if (!running) return;
		let names;
		try {
			names = fs
				.readdirSync(dir)
				.filter((n) => n.endsWith(".json"))
				.sort();
		} catch {
			return;
		}
		for (const name of names) {
			if (!running) return;
			const file = path.join(dir, name);
			const claimed = `${file}.claimed`;
			try {
				fs.renameSync(file, claimed);
			} catch {
				continue; // gone or already claimed
			}
			let payload;
			try {
				payload = JSON.parse(fs.readFileSync(claimed, "utf8"));
			} catch (err) {
				console.error(`[alice-steer] unreadable ${name}: ${err}`);
				continue;
			}
			if (!payload || typeof payload.text !== "string" || !payload.text) continue;
			try {
				pi.sendUserMessage(payload.text, { deliverAs: "steer" });
			} catch (err) {
				console.error(`[alice-steer] sendUserMessage failed: ${err}`);
			}
		}
	};

	const stop = () => {
		running = false;
		if (timer) clearInterval(timer);
		timer = null;
	};

	pi.on("agent_start", () => {
		running = true;
		if (!timer) {
			timer = setInterval(poll, POLL_MS);
			// Never keep print mode alive just for this poller.
			timer.unref?.();
		}
		poll();
	});
	// After agent_end pi no longer drains its steering queue; leave any
	// unclaimed files for the daemon's turn-end flush.
	pi.on("agent_end", stop);
	pi.on("session_shutdown", stop);
}
