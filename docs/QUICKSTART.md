# Quickstart

## What you need

- A Linux computer that stays on (PC or Raspberry Pi, 64-bit), or a Mac.
  At least 4 GB of memory and 20 GB of free disk space.
- [Docker](https://docs.docker.com/engine/install/) with Compose, usable by
  your own user, plus `git`, `curl` and `python3`.
- An AI model, one of these:
  - a Claude subscription, an Anthropic API key, or a ChatGPT subscription. For
    ChatGPT, sign in with OpenAI's Codex on that computer first; see
    [Optional features](user/optional-features.md);
  - or a model on a computer of your own, without any account. See
    [below](#a-model-of-your-own).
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
4. asks whether you have a model of your own, and if so sets it up and tries it;
5. asks how you pay for the model, unless yours is enough (Signal comes later, see below);
6. builds and starts Alice, and asks her to say hello.

The build takes 10 to 20 minutes on a PC. On a Raspberry Pi it can take hours,
because part of Signal has to be compiled there. You can run `./install.sh`
again at any time; it skips what is done.

For a Claude subscription it shows an address to sign in at, or takes a token from
`claude setup-token`. Alice's commands work in the next Terminal you open.

## A model of your own

Alice can use a model that runs on your own computer, with Ollama, llama.cpp, LM Studio
or vLLM. The short version; all of it is in [A model of your own](user/local-model.md).

- **On the computer with the model:** let the server listen on your home network
  (`OLLAMA_HOST=0.0.0.0`, or `--host 0.0.0.0` in llama.cpp), and give it a context
  window of 65,536 tokens (`OLLAMA_CONTEXT_LENGTH=65536`, or `--ctx-size 65536 --jinja`).
  Less than 49,152 doesn't work: her instructions and tools take 10,500 before you have said
  much, measured on a new install. The model has to be one that can use tools.
- **In the installer:** answer `y` to "Do you have a model running that she should use?",
  then type the address, such as `192.168.1.50:11434`, and choose the model. The
  installer sends it one short message and shows the answer.
- **To check it later:** `./install.sh` again, or `alice -p "ping"`.

Such a server has no password. Keep it on your home network, never open to the internet.
And expect less: a model at home makes more mistakes with Alice's tools and instructions
than the large ones, takes longer, and holds shorter conversations. Work on GitHub issues
needs a Claude account.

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
