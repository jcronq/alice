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
| `docker-compose.override.yml`, `config/plugins.local.yaml`, `config/before-replace.local`, `config/after-replace.local` | Never touches them |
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

## If you keep things inside her container

Updating, `alice-deploy` and `alice-down --rm` throw Alice's container away and
make a new one. Her mind and your settings are on your computer and stay.
Programs you installed inside the container and files outside the shared folders
are gone. If you have any that matter, add one or both of these scripts to the
directory of Alice's code and make them executable. Git ignores them.

| Script | When it runs | If it fails |
|---|---|---|
| `config/before-replace.local` | Before an existing container is stopped to be replaced or removed | Nothing is replaced, and the container goes on as it was |
| `config/after-replace.local` | When a new container is up and has passed its checks | You are told, and the command ends with an error. The new container stays |

For example, to save a folder first:

```bash
#!/usr/bin/env bash
set -euo pipefail
mkdir -p ~/alice-saved
docker cp "$ALICE_CONTAINER:/home/alice/my-folder" ~/alice-saved/
```

They run on your computer, not in the container, from the directory of Alice's
code. `ALICE_CONTAINER` holds the container's name. The first one also runs when
the container is stopped, because a stopped container still has its files.

- Whatever is written in the container after your script has saved it and before
  Alice stops is still lost. That can be a while if she is busy.
- To go on without the first script: `ALICE_SKIP_BEFORE_REPLACE=1 alice-deploy`.
- They run for `alice-deploy` (also `--rollback`), `alice-update` (also
  `--rollback`), `alice-down --rm` (only the first) and an `alice-up` that makes
  a new container (only the second). A plain restart, `alice-down` and
  `alice-up` keep the container, so nothing runs.
- If a new version does not start and `alice-update` goes back by itself, the
  first script does not run again for the container that failed.
- Nothing runs when you use `docker rm` or `docker compose` yourself. Run
  `bin/_alice-replace-hook before` first and stop if it fails, and
  `bin/_alice-replace-hook after` when she is up.

## Following the development version

If you want every change as it is made, set `ALICE_UPDATE_CHANNEL=master` in
`alice.env`, stay on the `master` branch, and update with `git pull` and
`alice-deploy`. `alice-update` then leaves your copy alone, and nothing changes
your settings for you either. Since 0.43.1 thinking is off unless
`config/model.yml` says `enabled: true` below `thinking:`; `alice-parts thinking on`
writes that.

## What it connects to

The GitHub repository your copy came from, and the sites the image is built
from. It sends nothing about you or your Alice.
