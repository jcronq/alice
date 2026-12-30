# events.jsonl schema

Append-only structured event stream. One JSON object per line.

## Shape

```json
{
  "ts": "2026-04-21T14:32:00-04:00",
  "type": "meal",
  "subject": "user",
  "data": { "...": "type-specific payload" },
  "source": "signal-msg"
}
```

## Fields

- `ts` — ISO-8601 timestamp with timezone offset: when it happened. MUST be set;
  defaults to `now()` when using the `event-log` CLI. An event made from a note
  has the time the note names, else the time it was told.
- `type` — coarse event category. See [types](#types) below.
- `subject` — who/what the event is about: the person's id (`of:` in the note it
  came from), `system`, or `unknown` when nobody can tell whose it is. Never
  the owner by default. `user` in older events is the owner.
- `of` — only when the note was from several people: all of them. `subject` is
  then `unknown`.
- `heard` — where it was said, as in the note: `alone`, `group`, `call`, `voice` …
- `from_note` — the file name of the note it came from (`…#2` for a second event of
  the same note). One note makes the same event only once.
- `ring`, `between_us`, `confidential` — how far out it may go, as in the note.
- `data` — type-specific object. Schema per type below. An event made from a note
  always has `text`: what was said, whole. Nothing of the note's own header
  (`note_type`, `tag`, `title`) belongs here.
- `source` — where the event came from. Free-form; common values:
  `manual`, `signal-msg`, `apple_health`, `google_calendar`.

## Types

Extend this list for your use. Built-in examples:

### `meal`
User ate something. Fields:
- `meal` (string) — `breakfast` | `lunch` | `dinner` | `snack` | `shake`
- `items` (string, optional) — comma-joined food items
- `kcal` (number, optional) — estimated calories
- `protein_g` (number, optional) — protein in grams

### `workout`
User completed a workout. Fields:
- `split` (string) — `upper`, `lower`, `full`, etc.
- `completed` (bool) — did it actually finish
- `duration_min` (number, optional)
- `notes` (string, optional)

### `weight`
Body-weight reading.
- `lbs` OR `kg` (number)
- `scale` (string, optional) — which device reported it

### `reminder`
A timed reminder was fired.
- `text` (string)
- `for_ts` (string, optional) — when it was supposed to fire

### `error`
Something failed.
- `component` (string)
- `message` (string)

### `note`
Catch-all. `{"topic": "...", "summary": "..."}` works.

### `correction`
Overrides a prior event. Include `refers_to_ts` pointing at the original.

### `session_close_flush_start`
Emitted by Speaking when a conversational `(transport, address)` pair has
been silent for `session_close_timeout_minutes` (default 10) and the
idle watcher fires a silent session-close flush turn. Issue #373; design:
`cortex-memory/research/2026-04-29-session-close-flush-design.md`.

```json
{"ts": "...", "type": "session_close_flush_start", "turn_id": "...", "sender_name": "...", "idle_minutes": 12}
```

- `turn_id` (string) — opaque per-turn correlation id.
- `sender_name` (string) — display name of the principal whose channel went quiet.
- `idle_minutes` (number) — elapsed minutes between the last inbound and the flush turn start.

### `session_close_flush_end`
Companion to `session_close_flush_start`. Emitted after the silent flush
turn closes (success, no-op, or error).

```json
{"ts": "...", "type": "session_close_flush_end", "turn_id": "...", "sender_name": "...", "idle_minutes": 12, "error": null, "duration_ms": 4200}
```

- `turn_id`, `sender_name`, `idle_minutes` — same as `_start`.
- `error` (string or null) — `null` on success / no-op; `"<ExcType>: <message>"` when the turn raised.
- `duration_ms` (number) — wall-clock duration from `_start` to `_end`.

## Appending

Never edit events.jsonl in place. Append via the `event-log` CLI:

```bash
event-log meal user meal=breakfast items="yogurt,granola" kcal=350 protein_g=26
event-log weight user lbs=180.0 scale=hume --source apple_health
event-log note system topic=deploy summary="rolled out v0.4"
```

An event from a note in `inner/notes/` is written by
`python3 -m alice_thinking.note_event <note> --type meal`, which also puts the
line into the daily of that day. Both or neither, and never twice:

```json
{"ts": "2026-01-31T08:15:00-05:00", "type": "meal", "subject": "pat", "data": {"text": "Breakfast at 8:15 am: yogurt and granola, 350 kcal, 26 g protein.", "meal": "breakfast", "kcal": 350, "protein_g": 26}, "source": "thinking", "from_note": "2026-01-31-134000-meal.md", "heard": "alone", "ring": "home"}
```

## Why append-only

- Trivially git-mergeable — no edit conflicts
- Full history is the audit log
- Easy to analyze: `jq -c 'select(.type == "meal")' events.jsonl`
