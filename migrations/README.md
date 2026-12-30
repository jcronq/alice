# Migrations

A migration changes an owner's settings or mind so they keep working with a
new release. `bin/alice-migrate` runs each one once per install, in number
order, while Alice is stopped, and records it in `~/.config/alice/migrations.json`
(settings) or `<mind>/.alice/migrations.json` (mind).

To add one, create `NNNN_short_name.py`:

```python
SCOPE = "settings"            # or "mind"
DESCRIPTION = "One plain sentence the owner will read."

def migrate(ctx):
    ctx.add_settings({"NEW_KEY": "value"}, "What it is for")
```

If a release changes what a setting means when it isn't there, say in the
owner's file what it meant before: `ctx.write_down("config/model.yml",
"thinking", "enabled", True)`. It never changes a value that is there. A new
install has to have the new value written out from the start, or its first update
takes it for an old one.

Rules:

- Use only the methods on `ctx`. They save the old content first, so a failed
  update can be undone. There is no way to overwrite a file, on purpose.
- It must be safe to run twice, and on an install of any age.
- Never edit a migration that has been released. Add another.
- Keep the behaviour owners had. If they must act, say so with `ctx.note(...)`
  and in `CHANGELOG.md`.

Files shipped into the mind (`CLAUDE.md`, prompts, skills) need no migration:
they are refreshed on every update unless the owner changed them.
`shipped-hashes.json` lists every version ever shipped, so "changed" can be
told from "old". `bin/alice-release` keeps it current.
