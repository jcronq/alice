import json

SCOPE = "mind"
DESCRIPTION = "Write down which Claude models Alice uses"

# What each half used when nothing was configured.
DEFAULTS = {
    "speaking": "claude-opus-4-7",
    "thinking": "claude-sonnet-4-6",
    "viewer": "claude-haiku-4-5-20251001",
}


def migrate(ctx):
    try:
        old = json.loads((ctx.mind / "config" / "alice.config.json").read_text())
    except (OSError, ValueError):
        old = {}
    env = ctx.env()
    api = env.get("ANTHROPIC_BASE_URL") or env.get("ANTHROPIC_API_KEY")
    backend = "api" if api else "subscription"
    lines = [
        "# Which model each part of Alice uses. Newer versions have no built-in",
        "# default; these are the ones you were already using. For the newest",
        "# model of a family, write opus-latest, sonnet-latest or haiku-latest.",
        "# All options: model.yml.example.",
    ]
    for part, model in DEFAULTS.items():
        block = old.get(part)
        if isinstance(block, dict) and isinstance(block.get("model"), str) and block["model"]:
            model = block["model"]
        lines += [f"{part}:", "  harness: claude-code", f"  backend: {backend}",
                  f"  model: {json.dumps(model)}"]
    ctx.add_file("config/model.yml", "\n".join(lines) + "\n")
