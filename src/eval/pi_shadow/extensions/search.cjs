// In place of rg and fd in a shadow run. The kernel's lock withholds some files
// (see eval/pi_shadow/confine.py). rg and fd name every one of them as an error,
// and pi then drops the matches and shows the errors instead: thousands of lines
// for a search in the mind. Here such files are as good as not there.
const { spawn } = require("node:child_process");
const readline = require("node:readline");

const real = PROGRAM;
const args = process.argv.slice(2);
const child = spawn(real, args, { stdio: ["ignore", "inherit", "pipe"] });
for (const name of ["SIGTERM", "SIGINT"]) process.on(name, () => child.kill(name));

// A file asked for by name may be refused aloud.
const oneFile = real.endsWith("rg") && args.at(-1) !== ".";
let withheld = 0;
let other = 0;
readline.createInterface({ input: child.stderr }).on("line", (line) => {
	if (!oneFile && line.includes("Permission denied (os error 13)")) withheld++;
	else {
		other++;
		process.stderr.write(`${line}\n`);
	}
});
child.on("close", (code, signal) => {
	process.exitCode = signal ? 143 : withheld && !other ? 0 : code;
});
