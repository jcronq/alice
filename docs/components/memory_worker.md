# The memory worker

On or off: `enabled`, in the console under Config → Background or with `bin/alice-parts memory off` (`src/core/config/parts.py`).
Off, the notes wait and keep their date. New installs have it on, with `stage_d.enabled` off.

Every half hour (`memory_worker.cadence_minutes`) it files what Alice noted down, and tidies the vault. Plain code,
except for one step that asks the local model. `src/alice_thinking/memory_worker/`, service `alice-memory-worker`.

## One run

`replay` → `stage_b` (files the notes) → `thalamus` → `read_vault` → `corrections` → `stage_c` (tidies) → `stage_d`
(puts decayed notes away, combines two) → `task_reindex`.

The vault is read **once**, in `read_vault`, and that `VaultIndex` answers all questions after it (who links here, whose
name is that, which notes say this). Never read all files for one note: on 7,700 notes that is 1.3 seconds each, and from
October to December 2026 no run came to its end because of it. A step that changes a note reads it again under its lock
and calls `index.refresh`. A run of 7,700 notes takes 6 seconds and 160 MB.

## Is it working?

`/state/worker/memory-worker.log` gets a `memory_worker_stage` line after each step (`stage`, `seconds`, `next`,
`error`), and `memory_worker_heartbeat` with all counts when a run is through. A run that is stuck or was killed ends with
the line that names the step in `next`. The file `memory-worker-complete` is touched by a whole run only,
`memory-worker-alive` when one begins. On, and no whole run for two hours: `memory_worker_stall.py` (in the watchdog's
tick) tells Alice, again after a day.

## Which page a note is for

`target:` in its frontmatter, or `Target: page` in its first ten lines. The text may go on behind the page, after a stop,
comma, colon, dash or bracket: `Target: barn. 2026-01-02: it is red`. Then only if there is exactly one page of that name
outside `archive/`, and no second page is named with it. Otherwise the note goes the way of its tag.

## Two folders of notes

`cortex-memory/` holds what Alice looks things up in. `cortex-memory-research/`, beside it, holds the pages in which she studies
her own memory: decay, links, measurements of her searches, notes made by combining two. There are thousands of those, and in
the everyday lookup they are in the way. The second folder is optional: without it everything works as if there were no
such thing, and as soon as it is there it is used. `src/indexer/folders.py` is the one place that knows the names; everybody
else asks it.

| Who | First folder | Second folder |
|---|---|---|
| automatic lookup before a turn | yes | never |
| `search_notes`, `read_memory` | yes | on request (`self_study`, a path that begins with the folder), or when the first has nothing. The same rules on who may see a note |
| thinking | reads and writes | reads, and writes new self-study there |
| tidying | changes | only reads: its links count, links to it aren't broken. `corrections` finds a corrected note there |
| an addition noted for a page (`Target:`) | goes on the page | goes on the page |
| `stage_d` (combining two notes) | reads | reads, and writes the new note there |
| viewer, design and workflow checks | yes | yes |
| `metrics.vault_health` | counts its notes | its links count. The rate of new research and the tier-1 ratio are over both. `notes_elsewhere` says how many are there |

* Links go by a page's name and work across the two. If both have a page of one name, the first folder's is meant.
* A copy that a page of the second folder links to isn't merged away: that link couldn't be changed.
* Each folder has an index of its own, `inner/state/cortex-index.db` and `cortex-research-index.db`. `indexer.build_index` makes both
  in one run. The `links` table of each has the links of all notes, so counts of who links to a note are right in both; the
  table `elsewhere` lists the notes of the other folder. If the folder goes away, so does its index.
* To move a page, move the file, and keep its times: thinking takes a new time for a note that was worked on.

## Settings

In `alice.config.json` under `memory_worker`; read at each run.

| Setting | Says |
|---|---|
| `stage_c.max_items_per_category` | how many of each kind in one run (20). 0: nothing |
| `stage_c.max_items` | the same for single steps: `atomize`, `archive`, `corrections`, `archive_stale_open`, `dedupe_merge`, `orphan_resolve` |
| `stage_c.archive_stale_open_dry_run` | only log which open notes nobody ever read (true) |
| `stage_d.archive_enabled`, `stage_d.max_archive` | put decayed notes that are done away (true), so many a run (20) |
| `stage_d.enabled`, `stage_d.max_per_day` | ask the model what two notes have in common (true), so often a day (48) |

## What the steps do

* `archive`: dailies older than 90 days go to `archive/dailies/<year>/`.
* `atomize`: a note of more than 250 lines (200 if decayed) with at least two sections comes apart into notes of its
  sections. Short ones, and "Related", "Summary" and the like, stay. A piece isn't split again. It keeps whose the note is and
  what it says of itself: `topics`, `kind`, `state`, `replaced_by`, `summary`.
* `dedupe_merge`: two notes become one if the title is nearly the same, the numbers in it are, and so are nine words in
  ten of the text. A like title alone means little: "night 7" and "night 9" are two reports. The page that stays gets the
  topics of both, and what it doesn't say of itself from the other.
* `orphan_resolve`: a note nothing links to is listed on the one page its tags name. If there is none, it goes once on
  `inner/orphans-pending.md`, up to 100.
* `corrections`: who cites a note that was corrected gets a link to the correction.

All of them change only the frontmatter lines they mean to: read and written again as a whole, a nested block is lost.
