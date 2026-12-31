# Quickstart

## What you need

- A Linux computer that stays on (PC or Raspberry Pi, 64-bit), or a Mac.
  At least 4 GB of memory and 20 GB of free disk space.
- [Docker](https://docs.docker.com/engine/install/) with Compose, usable by
  your own user, plus `git`, `curl` and `python3`.
- A Claude subscription, an Anthropic API key, or a ChatGPT subscription. For
  ChatGPT, sign in with OpenAI's Codex on that computer first; see
  [Optional features](user/optional-features.md).
- For Signal: the Signal app on your phone.

## Install

On Ubuntu or Debian one line does all of it, Docker included; see
[Your first ten minutes](user/first-ten-minutes.md). Elsewhere, or if you like to
see each step:

```bash
git clone https://github.com/jcronq/alice.git ~/alice
cd ~/alice
./install.sh
```

The installer:

1. checks what's missing on your computer;
2. offers the newest release instead of the development version;
3. creates Alice's mind, a private git repository in `~/alice/data/alice-mind`;
4. asks how you pay for the model (Signal comes later, see below);
5. builds and starts Alice, and asks her to say hello.

The build takes 10 to 20 minutes on a PC. On a Raspberry Pi it can take hours,
because part of Signal has to be compiled there. You can run `./install.sh`
again at any time; it skips what is done.

For a Claude subscription it shows an address to sign in at, or takes a token from
`claude setup-token`. Alice's commands work in the next Terminal you open.

## Talk to her

In the browser, at the address the installer printed. `alice-app` shows it again.
In the terminal:

```bash
alice                 # interactive chat
alice -p "ping"       # one question
```

What she is doing in detail is on <http://localhost:7777>, on that computer.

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

Until the number is linked she runs without Signal, and the app says so.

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
- Email, Discord, GitHub, voice, the app on older installs:
  [user/optional-features.md](user/optional-features.md)

## Keep a copy of her mind elsewhere

Her mind is a git repository. Alice commits to it every 15 minutes, on this
computer only. If you give it a remote, she pushes there too. With the GitHub CLI:

```bash
cd ~/alice/data/alice-mind
gh repo create --private --source . --push
```
