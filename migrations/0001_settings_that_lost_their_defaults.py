SCOPE = "settings"
DESCRIPTION = "Fill in settings that newer versions no longer guess"

# Values Alice used before the names moved out of the code and into alice.env.
MODELS = {
    "ALICE_RUN_SUMMARY_MODEL": "claude-haiku-4-5",
    "ALICE_VIEWER_NARRATIVE_MODEL": "claude-sonnet-5",
    "ALICE_VIEWER_BUCKET_MODEL": "claude-haiku-4-5",
    "ALICE_AGENT_DEFAULT_MODEL": "claude-opus-4-7",
    "ALICE_AGENT_REVIEWER_MODEL": "claude-sonnet-5",
    "ALICE_DESIGN_REVIEWER_MODEL": "claude-sonnet-5",
    "ALICE_EXPERIMENT_SUBAGENT_MODEL": "claude-sonnet-5",
    "ALICE_THINKING_RUNTIME_LABEL": "claude-agent-sdk:opus",
    "ALICE_SPEAKING_RUNTIME_LABEL": "claude-agent-sdk:opus",
    "ALICE_REVIEWER_RUNTIME_LABEL": "claude-agent-sdk:sonnet",
    "ALICE_DESIGN_REVIEWER_RUNTIME_LABEL": "claude-agent-sdk:opus",
    "ALICE_SPEAKING_PERISSUE_MODEL": "claude-opus-4-7",
    "ALICE_SPEAKING_REVIEW_MODEL": "claude-opus-4-7",
    "ALICE_THINKING_PERISSUE_MODEL": "claude-sonnet-5",
    "ALICE_THINKING_STATUS_MODEL": "claude-haiku-4-5",
}


def migrate(ctx):
    ctx.add_settings(MODELS, "Models for Alice's background jobs")
    # Empty used to mean off. It now means on, which would open a port.
    ctx.fill_blank_setting("ALICE_A2A_ENABLED", "false")
    ctx.add_settings({"ALICE_A2A_ENABLED": "false"}, "Messages from other agents; off as before")
    if "ALICE_FORGE_REPOS" not in ctx.env():
        ctx.note(
            "If you use Alice's GitHub features, tell her which repositories are "
            "yours: set ALICE_FORGE_REPOS and ALICE_TRUSTED_AUTHORS in alice.env. "
            "Skip this if you only chat with her."
        )
