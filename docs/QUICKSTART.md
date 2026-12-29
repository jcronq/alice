# Quickstart

## What you need

- A Linux computer that stays on (PC or Raspberry Pi, 64-bit), or a Mac.
  At least 4 GB of memory and 20 GB of free disk space.
- [Docker](https://docs.docker.com/engine/install/) with Compose, usable by
  your own user, plus `git`, `curl` and `python3`.
- A Claude subscription, an Anthropic API key, or a ChatGPT subscription.
- For Signal: the Signal app on your phone.

Use a network you trust. Anyone who can reach ports 7777, 8080 and 4000 on
this computer can read Alice's activity, send Signal messages as her, or use
your models.

## Install

```bash
git clone https://github.com/jcronq/alice.git ~/alice
cd ~/alice
./install.sh
```

The installer:

1. checks what's missing on your computer;
2. offers the newest release instead of the development version;
3. creates Alice's mind, a private git repository in `~/alice/data/alice-mind`;
4. asks how you pay for the model, and optionally about Signal;
5. builds and starts Alice, and asks her to say hello.

The build takes 10 to 20 minutes on a PC. On a Raspberry Pi it can take hours,
because part of Signal has to be compiled there. You can run `./install.sh`
again at any time; it skips what is done.

For a Claude subscription you need a token. Run `claude setup-token` on any
computer that has Claude Code and a browser, and paste the result.

Then add Alice's commands to your shell (put this in `~/.bashrc` or `~/.zshrc`):

```bash
export PATH="$HOME/alice/bin:$PATH"
```

## Talk to her

```bash
alice                 # interactive chat
alice -p "ping"       # one question
```

What she is doing is on <http://localhost:7777>.

To make her yours, edit `IDENTITY.md`, `USER.md` and `personae.yml` in
`~/alice/data/alice-mind`. How she is with people is in `soul/` there. She
works that out and keeps it up herself; see
[soul pages](user/optional-features.md#soul-pages).

## Add Signal

1. In `~/.config/alice/alice.env`, set the number Alice sends from and who may
   write to her:

   ```
   SIGNAL_ACCOUNT=+15555550100
   ALLOWED_SENDERS=+15555550101:Sam
   ```

2. Link her to that number:

   ```bash
   docker exec -it -u alice alice signal-cli link -n "Alice"
   ```

   This prints a link starting with `sgnl://`. Turn it into a QR code, for
   example with `qrencode -t ANSI '<the link>'`, while the command is still
   running. On your phone, open Signal > Settings > Linked devices and scan it.
   Keep `-u alice`: without it the link is stored where Alice can't see it.

3. Restart her: `alice-down --rm && alice-up`.

If Alice shares your own number, also set `SIGNAL_NOTE_TO_SELF=1` and write to
her through Note to Self.

## Everyday commands

```bash
alice-down            # stop her (nothing is lost)
alice-up              # start her
alice-update          # move to a newer release
alice-shell           # a shell inside her container
```

- Updating: [user/updating.md](user/updating.md)
- Email, Discord, GitHub, chat in the browser, voice:
  [user/optional-features.md](user/optional-features.md)

## Keep a copy of her mind elsewhere

Her mind is a git repository. Alice commits to it every 15 minutes, on this
computer only. If you give it a remote, she pushes there too. With the GitHub CLI:

```bash
cd ~/alice/data/alice-mind
gh repo create --private --source . --push
```
