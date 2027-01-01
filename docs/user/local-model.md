# A model of your own

Alice can use an AI model that runs on a computer of yours. With one she needs no
account with Anthropic or OpenAI, and what you write to her isn't sent to either of them.
Or you have both: an account she talks with, and your model for small jobs.

## What you need

- **A computer with a model server.** It can be the one Alice runs on, or another
  at home. Anything that speaks OpenAI's language will do: Ollama, llama.cpp,
  LM Studio, vLLM.
- **A model that can use tools** ("tools" or "function calling" in its
  description). Alice does everything with tools, also answering you on Signal.
- **A context window of 49,152 tokens or more, better 65,536.** That is how much
  the model holds at once. Many servers start with far less, whatever the
  model could do. Why so much: see below.
- In practice a graphics card, or a computer with fast shared memory. Before its
  first word, the model reads about 10,000 tokens of instructions and tools. A
  server that reads 1,000 tokens a second needs 10 seconds for that, one that
  reads 50 needs more than three minutes. Most servers remember what they have read,
  so the next answers start sooner.

## Everything on one computer, from nothing

For Ubuntu, with the model on the same computer as Alice. Copy each line into the program
*Terminal* and press Enter.

1. Install Ollama: `curl -fsSL https://ollama.com/install.sh | sh`
2. Fetch a model that can use tools. Which ones can is on <https://ollama.com/search?c=tools>;
   take one that fits into your graphics card's memory with a few GB to spare. An example:
   `ollama pull qwen3.5:4b`
3. Copy the four lines for Ollama from the next section.
4. Install Alice:
   `bash -c "$(wget -qO- https://raw.githubusercontent.com/jcronq/alice/master/get-alice.sh)"`
5. Say `y` to "Do you have a model running that she should use?". The address is
   `localhost:11434`, and a key isn't needed: press Enter.

This was tried with `qwen3.5:4b` in an Ubuntu 24.04 without a graphics card. It works, but
an answer takes minutes there, and so small a model is for trying out, not for every day.

## Start the server

It has to listen on your home network, not only to its own computer, and have a
context window that is large enough.

**Ollama:** two settings for the server, then start it again:

```
OLLAMA_HOST=0.0.0.0
OLLAMA_CONTEXT_LENGTH=65536
```

On Linux, where Ollama is a service, copy these four lines into a Terminal:

```bash
F=/etc/systemd/system/ollama.service.d/zz-alice.conf
sudo mkdir -p ${F%/*}
printf '[Service]\nEnvironment=OLLAMA_HOST=0.0.0.0 OLLAMA_CONTEXT_LENGTH=65536\n' | sudo tee $F
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

Without the second setting Ollama may cut the beginning off long texts and say nothing
about it, and Alice forgets who she is.

Ollama forgets a model after five quiet minutes. The next message then waits until it is
loaded and has read everything again. If nothing else needs that memory, add
`OLLAMA_KEEP_ALIVE=24h` behind the other two, with a space in front.

**llama.cpp:**

```
llama-server -m your-model.gguf --host 0.0.0.0 --port 8080 --ctx-size 65536 --jinja
```

`--jinja` is what makes tools work. With `--parallel 2`, each of the two gets half of
`--ctx-size`.

**Such a server has no password.** Whoever reaches it can use it. Keep it on your home
network: no port forwarding in the router, and not in a Wi-Fi you share with
strangers. If you give it a key (`--api-key` in llama.cpp), the installer asks for it.

## Tell the installer

`./install.sh` on the computer Alice runs on asks, before anything about accounts:

```
Do you have a model running that she should use? [n]:
```

Say `y`. It starts LiteLLM, the part of Alice that talks to models, and asks for

1. the address, `192.168.1.50:11434` for example, with or without `http://` and
   `/v1`. For a server on the same computer: `localhost:11434`;
2. the model, from the list the server offers;
3. the server's key, if it has one.

Then it sends the model one short message, shows what came back, and looks how large the
context window is. If something is wrong it says what, and you try again, type
something else, or go on without it. When it works:

```
Add an account as well? [n]:
```

| | No | Yes |
|---|---|---|
| Talking to you, workers, the viewer's summaries | your model | your account |
| Thinking by herself (off until you switch it on) | your model | your model |
| Small jobs: names for groups of notes, and the like | your model | your model |

Later you can give any of these another model in the app, under Config, or in
`config/model.yml` in her mind. There yours is called `litellm/local-model`:

```yaml
speaking:
  harness: pi-mono
  backend: pi
  model: litellm/local-model
```

## Check it

On the computer Alice runs on:

```bash
./install.sh          # in Alice's folder. Changes nothing that is done; says if the model is there
alice -p "ping"
```

Whether tools work, you see best by asking for something that needs one: "Make a note
that I like oolong tea. What did you write down, and where?"

## Another model later

The list is in `~/.config/alice/litellm.yaml`. It is yours, and updates leave it
alone. Alice always says `local-model`; the real name stands only there. Change it, then:

```bash
docker restart alice-litellm
```

If the new one has another context window, change `contextWindow` in
`config/pi-models.json` in her mind too. `context_compaction_threshold` in
`config/alice.config.json` is where she sums up a long conversation: seven eighths of
what remains after taking 16,384 from the window.

The server's key is `ALICE_LOCAL_MODEL_KEY` in `~/.config/alice/alice.env`. After
changing that: `alice-down --rm && alice-up`.

**An install you already have** isn't asked. By hand: write
`~/.config/alice/litellm.yaml` after the example in `sandbox/litellm/config.yaml`, name
it in `alice.env` as `ALICE_LITELLM_CONFIG`, list the model in `config/pi-models.json`,
and point `config/model.yml` at it.

## What is weaker than with an account

- **Judgement.** Alice's instructions were written for, and tried with, large models. A
  small one forgets parts of them, picks the wrong tool, or says that it did
  something it didn't do. The larger the model, the less of it.
- **Long conversations.** With 65,536 tokens she sums up a conversation much
  sooner than with an account, and details get lost in that.
- **Time.** One computer does everything in turn. While she thinks by herself
  or a worker is busy, you wait longer.
- **The check before messages to groups** on Signal is done by your model too, and how
  well yours does it nobody has measured. If it gives no clear answer, the message is held
  back. See [outbound privacy](../components/outbound_privacy.md).
- **Pictures** only if the server says that the model can see (Ollama and
  llama.cpp do). Otherwise add `"image"` to `input` in `config/pi-models.json`.
- **Not without an account:** working on GitHub issues, and the experiments she
  can run while thinking. Both are done by Claude Code. They are switched off.

## If it doesn't work

| | |
|---|---|
| "nothing listens at that address" | The server isn't running, has another port, or listens only to its own computer |
| "No answer from there" | Computer off or asleep, another network, a wrong address, or a firewall |
| Your computer reaches it, Alice doesn't | With `localhost`: the server listens only to programs directly on the computer. Inside Alice's container `localhost` is the container, so the installer uses the name `host.docker.internal` for your computer. With a name: use the number |
| She says she can't reach the model | `./install.sh` says why. Also: `docker logs --tail 50 alice-litellm` |
| "more than your own AI model can hold" | A larger context window, see above |
| She answers, but nonsense, or does nothing | Mostly a context window that is smaller in truth than the server says, or a model that isn't good with tools |

## How large the context window has to be

Counted on a new install of version 0.44.0 by writing down what reached the model server
(tokens as OpenAI's `cl100k_base` counts them; your model's count differs somewhat):

| | Tokens |
|---|---|
| Her instructions | 4,100 |
| Her 34 tools | 6,000 |
| Your first message with what goes around it | 450 |
| **The first message in a conversation** | **10,500** |
| **The beginning of one round of thinking** | **14,100** |

Her own notes about you and the house come on top, and grow. What she reads during a
turn comes on top as well. And pi, the program between Alice and the model, keeps
16,384 tokens free for the answer and, when it shortens a conversation, holds on to
the newest 20,000. Together that is about 47,000, so below 49,152 she would be busy
shortening all the time. The installer refuses less.
