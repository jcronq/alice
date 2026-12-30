SCOPE = "mind"
DESCRIPTION = "Write down that thinking and memory go on as before"

MODEL_YML, CONFIG = "config/model.yml", "config/alice.config.json"

WHY = """\
# Thinking runs only if it is switched on here. It was running before that was so.
"""


def migrate(ctx):
    """Until 0.43.0 both ran if nothing was said, and memory also merged and combined notes. From 0.43.1
    on, thinking is off and memory does less unless somebody says otherwise. So say it, for who had it."""
    thinking(ctx)
    memory(ctx)


def thinking(ctx):
    path = ctx.mind / MODEL_YML
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if any(line.split("#")[0].strip(" -\r") for line in text.splitlines()):
            ctx.write_down(MODEL_YML, "thinking", "enabled", True)
            return
        # No such file, or nothing in it: then it went by how the owner pays.
        env = ctx.env()
        api = any(env.get(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))
        backend = "api" if api else "subscription"
        lines = [WHY.rstrip()]
        for part in ("speaking", "thinking", "viewer"):
            lines += [f"{part}:", "  harness: claude-code", f"  backend: {backend}"]
            lines += ["  enabled: true"] if part == "thinking" else []
        if path.exists():
            raise ValueError("the file is empty")
        ctx.add_file(MODEL_YML, "\n".join(lines) + "\n")
    except (OSError, ValueError) as exc:
        ctx.note(f"config/model.yml couldn't be changed ({exc}). Thinking is off from now on unless "
                 "you write `enabled: true` below `thinking:` in it.")


def memory(ctx):
    try:
        if not (ctx.mind / CONFIG).exists():
            ctx.add_file(CONFIG, '{\n  "memory_worker": {\n    "enabled": true,\n    "tidying": "full"\n  }\n}\n')
            return
        ctx.write_down(CONFIG, "memory_worker", "enabled", True)
        ctx.write_down(CONFIG, "memory_worker", "tidying", "full")
    except (OSError, ValueError) as exc:
        ctx.note(f"config/alice.config.json couldn't be read ({exc}). Memory goes on filing notes, but no "
                 "longer merges or combines them.")
