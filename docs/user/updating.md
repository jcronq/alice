# Updating Alice

```bash
alice-update              # see what's new, then decide
alice-update --rollback   # go back to how it was before the last update
```

`alice --version` tells you which version you have. The viewer's sidebar shows
it too.

## Your first update, if Alice has no `alice-update` yet

Installs older than 0.43.0 don't have the command. Download it once and point
it at your copy of Alice's code:

```bash
curl -fsSLO https://raw.githubusercontent.com/jcronq/alice/master/bin/alice-update
python3 alice-update --root ~/alice
```

After that it is part of Alice, and you can delete the downloaded file.

## What happens

1. It shows what changed since your version and asks.
2. It builds the new version. This can take 20 minutes or more on a PC and
   hours on a Raspberry Pi. Alice keeps running.
3. It stops her once she finishes what she is doing (up to 30 minutes).
4. It backs up her mind, your settings and her Signal registration.
5. It switches to the new version, starts her, and checks that she stays up.

If any step fails, it puts everything back and starts the old version. You can
do the same later with `alice-update --rollback`. Going back keeps notes and
conversations from after the update.

## What happens to your files

| Yours | What an update does |
|---|---|
| Notes, memory, `IDENTITY.md`, `SOUL.md`, `USER.md`, the soul pages in `soul/` | Never touches them |
| `alice.env` | Adds missing settings at the end. The one line it may fill in is `ALICE_A2A_ENABLED` when empty, so it stays off |
| `CLAUDE.md`, prompts and skills that came with Alice | Updates the ones you never changed. If you changed one, yours stays and the new one is saved beside it, e.g. `CLAUDE.md.new-0.43.0` |
| `config/plugins.yaml`, `sandbox/litellm/config.yaml` and the like | Yours stay; same rule for new versions |
| `docker-compose.override.yml`, `config/plugins.local.yaml` | Never touches them |
| Other changes to Alice's code | It stops and tells you, before changing anything |

## If your copy is from before 24 December 2026

The published history of Alice's code was replaced that day, to take personal
data out of it. `git pull` no longer works on older copies. `alice-update`
does: it gives your copy the new history and keeps the old one in
`~/alice/.alice-update/`, which going back needs. Delete that folder once you
are happy with the new version. If you have a fork or another clone, make a new
one. Merging the old one would bring the removed data back.

## Other options

| Option | What it does |
|---|---|
| `--check` | Only tells you whether there is a newer version |
| `--dry-run` | Lists everything an update would do, and changes nothing |
| `--yes` | Doesn't ask |
| `--to 0.43.0` | A specific release instead of the newest |

## Backups

The last three are in `~/.local/share/alice/backups/`, each with an
`update.log`. They contain your passwords and private notes, so keep them
private. To look inside one:

```bash
tar -tzf ~/.local/share/alice/backups/<date>-to-<version>/mind.tar.gz
```

Rolling back does not restore the Signal backup by itself, because old Signal
keys can make messages unreadable. It is there in case the registration is lost.

## Following the development version

If you want every change as it is made, set `ALICE_UPDATE_CHANNEL=master` in
`alice.env`, stay on the `master` branch, and update with `git pull` and
`alice-deploy`. `alice-update` then leaves your copy alone.

## What it connects to

The GitHub repository your copy came from, and the sites the image is built
from. It sends nothing about you or your Alice.
