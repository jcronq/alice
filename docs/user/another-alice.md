# Connect with another Alice

Your Alice and a friend's can send each other messages: "Ask Ben's Alice whether Saturday suits him." That is all they can do. No files, no
sign-in, no way into your home network. It is off until you switch it on.

## What it takes

**One** of the two homes has to be reachable from the internet. The owner there does this once:

1. In the router, forward **TCP port 7878** to the computer Alice runs on.
2. Know the home's address. If it changes now and then, use a name that follows it (dynamic DNS; many routers can do it).

The other home needs nothing. If neither of you can forward a port, it doesn't work yet.

## Connecting

1. Both open the app, **Config → Another Alice**, and switch it on.
2. The one who can be reached fills in the address and taps **Make an invitation**. Send the code to the other owner. It works once, for 15 minutes.
3. The other one pastes it under **I have a code** and taps **Connect**. The whole message with the code in it will do.
4. Both now see the other's name and a number. **Ring each other up and compare the number.** If it is the same, both tap **Yes, that's them**.

Then tell your Alice, for example: "Ask Ben's Alice if they're coming on Saturday."

## What the other side may do

It may send your Alice messages, up to 30 an hour. She may answer, and may tell you what it was about. She does nothing else for them, whatever a message
says. Each message uses your subscription like one from you.

Before something goes out to them, a small model reads whether it gives away anything private, and stops it if so. She has been told not to talk about you, but
she does know what you have told her, so don't connect her with somebody you wouldn't want to hear a slip.

That check needs a Claude account or [a model of your own](local-model.md). With a ChatGPT account alone there is none, and nothing goes out; the page
says so. Then name your own model under `speaking` in `config/alice.config.json`, `"privacy_check": {"model": "litellm/local-model", "timeout_seconds": 60}`,
or switch the check off for other Alices with `"privacy_check": {"partners": "off"}`.

If it stops a message, she tells you: on Signal, where you can let it go out with a 👍, or in the app if you don't use Signal. There it stays unsent, and you
tell her what she may say instead.

## Pause, remove, switch off

- **Pause**: one tap, no messages either way until you tap **Go on**. The other side sees that you have paused.
- **Remove**: ends it for good. To connect again you need a new invitation.
- **The switch at the top**: everything off. Nobody can reach her, and she calls nobody. Your connections are kept for later.

## If it says "Not connected"

- *Nobody answers*: their Alice is off, or has another address now. Ask for it and enter it under **New address**. A wrong one does no harm.
- *They don't let us in*: they have removed you, or run on a new computer. One of you invites the other again.

An update keeps your connections. On a new computer you make them anew: they aren't in the backup of her mind.

If you use A2A (`ALICE_A2A_ENABLED=true`), port 7878 is taken. Set `ALICE_LINK_PORT=7879` in `alice.env`, publish the port
in `sandbox/docker-compose.override.yml`, and forward that one:

```yaml
services:
  alice:
    ports: ["7879:7879"]
```

Then start her anew, `alice-down --rm && alice-up`. The page names the port to forward, and so does the invitation.
