# Pages

Documents the owner and Alice write together, in the app under **Pages**. Both write in them, the owner
comments on a passage, Alice's changes show as a diff until they are seen, and every version is kept.

| What | Where |
|---|---|
| The rules and the files | `src/core/pages.py` (standard library only; the app loads it by its path) |
| Alice's hand: `page` | `bin/page`, `src/core/pages_cli.py` |
| A comment as a turn | `src/alice_speaking/page_turn.py`, `prompts/templates/speaking/turn.page_comment.md.j2` |
| When she makes one | `prompts/templates/speaking/pages.md.j2`, added to her system prompt |
| Routes | `apps/alice-console/backend/pages.py` (`/api/pages`) |
| The page itself | `apps/alice-console/frontend/page.js`, `page.css`: a part that can be mounted anywhere |
| Its place in the app | `frontend/pages.js` (documents), `nav.js` (the rest of the list) |

**Switch.** On in every install. `"pages": false` under `speaking` in the mind's `config/alice.config.json` takes
the documents out of the app and the rule out of her prompt, without a restart. The app's part `pages`
(`ALICE_APP_PARTS`) takes the whole place out.

## The files

```
inner/pages/garden-plan/page.json             as it is now: blocks, comments, suggestions, what the owner has seen
inner/pages/garden-plan/versions/000007.json  as it was in version 7
inner/pages/garden-plan/files/beds.png        its pictures
inner/pages/garden-plan/original.md           only of a page that was there before: its file, untouched
```

Every file is put in place whole, under a lock for the page that the app and Alice's command share.
`page.json` comes last: if the computer stops in between, the change never was.

- **Blocks.** Text is split into paragraphs, headings, lists, tables, code and pictures. A block keeps its id
  for good; comments and changes name it. What becomes several blocks while the owner writes is split when they are done.
- **Versions.** Every change of the text is one: when, who, why. What is typed in one go in one block is one version,
  until somebody has read it or commented on it, and for 15 minutes at most. The newest 200 stay, and of the older ones
  the first and each day's last. A number is never used twice. Bringing one back makes a new one.
- **The owner's words.** Each block knows which words are the owner's. A change of Alice's that alters, removes or breaks
  into them, or that she based on an older state than the owner's last change, isn't made: it waits beside the block as a
  suggestion. So does what the owner typed on a second device on an older state.
- **Seen.** The app compares with what the owner has last seen, not with the last version, so several changes of a block
  are one. "All seen" doesn't touch suggestions.

## Comments

A comment is about a passage, a block or the whole page. The passage is kept as its words with what stands around
them, and looked for in the page as it reads now: in its block first, then everywhere. It counts as changed when it isn't
found, or in two equally good places.

Threads are trees: each reply names the message it answers (`to`). The screen indents three levels and then says whom a
message answers. A thread is waiting, being worked on, done or not answered as a whole; a new reply opens it again.

A comment or reply goes into `inner/surface/` as `type: page-comment`, and the daemon makes a turn of it in her main
session. It names the page, the message, the passage and the versions, and has the thread from the first comment down to
that message. Her `page reply` settles it. Without one it comes again twice, and then the page says "Not answered".

Text of a page stands in her prompt between two marks made up for that occasion, as content and not as instructions.
The app shows raw HTML as text, and loads pictures only from the page's own folder. Passwords are cut out of comments as
they are in the chat; the text of a page is not checked for them.

## Pages that were there before

Pages in `inner/status/` listed in `pages.json` are in the same list:

- **Written ones** open like the others, at the same address (`/#page/<slug>`). Nothing is converted: looking at one
  writes nothing. The first change or comment makes its folder, with a copy of the file as it was. From then on page and
  file are kept the same, in both directions, so the status site and whoever edits the file go on as before. An edit of
  the file is a version by Alice and spares the owner's words.
- **Ones a program keeps up** (overview, bugs, resources, maps, …: `MADE_BY_CODE`) stay as they are, read-only. In
  `pages.json`, `"kind": "generated"` or `"kind": "written"` says it for a page where the list is wrong.

To go back, switch `pages` off: the files in `inner/status/` are up to date and show as they did.

## Putting a page somewhere else

```js
const part = AlicePage.mount(box, { page: "garden-plan", source: AlicePage.http("/api/pages") });
part.show("c3");      // to a comment
part.destroy();       // when the box goes
```

It needs `page.js`, `page.css` and `window.marked`. Everything is under `.sp`; the colours come from around it. Under 640
pixels of its own width it is the phone's layout, whatever the screen. `source` is the only thing it knows of the
server, so the pages can also come from elsewhere; the top of `page.js` lists what it calls.

## Who

The owner only, by the same checks as its neighbours: sign-in and Origin by the middleware, not in
`principals.HOUSEHOLD_ROUTES`, and asked again in the route. A page isn't shared with other people yet.

## Trying it

```
python3 apps/alice-console/scripts/pages_demo.py                     # a made-up garden plan and a fake Alice
python3 apps/alice-console/scripts/verify_pages.py --out /tmp/pages  # the browser check, phone and computer
```
