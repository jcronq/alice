# Subject agents

Agents that look after one subject each. Why they are built like this: [`../designs/subject-agents.md`](../designs/subject-agents.md).
Code: `src/alice_subject/` (the service), `src/alice_speaking/subject_agents.py` (the household's side). Tests: `tests/test_subject_agents.py`.

**Off by default.** One setting switches all of it: `"speaking": { "subject_agents": true }` in `alice.config.json`.
Off, there are no tools, no process but a waiting shell, and nothing is read.

## Settings

`config/subject-agents.yaml` in the mind; `subject-agents.yaml.example` beside it explains each line. A mistake in it stops no agent that is running.
Changes count within half a minute. An agent that was changed is started again; its request goes on afterwards.

Who may ask for what is in the record of people (`core.people`): permissions like `game.look`, `game.change`. As long as that isn't there or isn't
switched `on`, only the owner gets in, and only from Signal or the console.

## Where things are

| | |
|---|---|
| `/state/subjects/<name>/box/` | What she can open: `vault/` (her notes, each turn a commit), `repo/`, `scratch/`, `session/` |
| `/state/subjects/<name>/kept/` | What she can't: `requests/`, `log.jsonl` (all she does), `looked.jsonl`, the key for tickets, `mirror.git` |
| `/state/worker/subject-agents-stderr.log` | Why one doesn't run |

`/state` isn't in the backup of the mind. Give her vault a remote of its own if it should be.

## The first start

1. The container needs an image with the service `alice-subject-agents` (a rebuild; a reload isn't enough). Until then nothing changes.
2. Copy the example to `subject-agents.yaml`, and fill it in. Leave `own_turns_per_day` at 0.
3. `python -m alice_subject check` in the container (with `PYTHONPATH=/home/alice/alice/src`). It builds the box and tries it, copies the repository, looks for the model. It asks no model anything.
4. Set `speaking.subject_agents` to `true` and reload the daemon once, so that Alice gets her tools. The service begins by itself.
5. The owner asks for something that changes nothing ("what does she know about the bridge?"). Her vault is empty: the first request can be to read the design documents and
   set up `vault/index.md`.
6. Then one small change, up to the draft pull request.

**What to watch** in the first days, in `kept/log.jsonl`: `subject_ticket_refused` (should never come), `subject_request_broke_off`, `result` with the tokens of each turn, `subject_session_cleared` (is what she needs in
the vault afterwards?), "Permission denied" in her tool results (something she needs isn't in the box), and in Alice's chats, whether each result reaches whoever asked.

**Back:** the setting to `false`. A request that is running is cut off and kept; it goes on when she is switched on again.

## What it costs

A request costs what a worker costs that does the same: each step reads her context again. Two things keep it down: above `session_tokens` (150,000) she writes down what she needs
and begins a new session, and there are no turns of her own unless they are set. The household's Alice pays for handing over and for telling the result, each time with *her* whole context.
