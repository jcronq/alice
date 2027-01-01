# Releasing Alice

Two kinds of install exist:

- **The author's own** follows `master` and picks up every merged change.
- **Everyone else's** follows releases. `alice-update` looks for tags named
  `vX.Y.Z` in the repository. Pushing such a tag is the release.

There is one line of versions, and for now all of them are experimental. We
recommend always taking the newest one. A release has to pass the checks below,
but it doesn't have to prove itself for days first. If one is bad, the next one
fixes it, and `alice-update --rollback` takes an owner back until then.

## Version numbers

`VERSION` at the top of the repository is the only place the version is set.
The Python package, the viewer's sidebar, `alice --version` and `alice-update`
all read it.

| Change | Example | Means for owners |
|---|---|---|
| last number | 0.43.0 to 0.43.1 | fixes only, nothing to do |
| middle number | 0.43.1 to 0.44.0 | new features, perhaps something small to do |
| first number | 0.44.0 to 1.0.0 | the update needs real work from them |

## Before a release

All of this has to be true:

- [ ] The exact commit runs on the author's own Alice, with no crash loop, no failed health check, and no restart by hand.
- [ ] She answered on every channel in daily use, and one background job finished.
- [ ] Thinking and the memory worker ran without errors in their logs.
- [ ] The image was built from scratch from this commit, not patched in a running container.
- [ ] A clean machine with no access to private repositories went through `install.sh` and got a reply.
- [ ] A copy of the previous release, with notes and changed settings in it, updated with `alice-update`.
- [ ] That same copy went back with `alice-update --rollback`, and its notes and settings were still there.
- [ ] If the Dockerfile changed, the image also builds on arm64.
- [ ] Anything owners must do is under "What you have to do" in the changelog, and someone else could follow it.

## What "stable" will mean one day

No version is called stable yet, and these two don't hold up a release. They will
decide it once we start calling versions stable, on top of the list above:

- The exact commit has run on the author's own Alice for at least 3 days without trouble.
- Someone else's Alice has run it for a day.

## Making a release

1. In a pull request, write the `## X.Y.Z - not released yet` section of
   `CHANGELOG.md`. It is for owners: what's new, what changes for you, what
   you have to do. Leave out anything they can't notice.
2. Run `bin/alice-release --prepare X.Y.Z` in the same pull request. It sets
   `VERSION`, dates the changelog and records the files shipped into minds.
   If something must land before the release, add a
   `<!-- release-blocker: why -->` comment to the section. `alice-release`
   refuses until it is gone.
3. Merge, then put it on the author's Alice and go through the list above.
4. On an up-to-date `master`, run `bin/alice-release`. It runs the checks, lint
   and the full test suite, shows the list above, asks you to type the version,
   and then tags and publishes. The release page begins by saying that
   Alice is experimental, that the newest version is the one to take, and how to
   go back.

It works from any machine with `git`, `gh` and `uv`, and does not need GitHub
Actions. It refuses if the tests fail, and has no option to skip them.
`bin/alice-release --check` does everything except publish.

## A fix without everything new on master

When master holds things that aren't ready, make the fix on the branch
`release/X.Y`, which starts at the last release's tag (`git branch release/0.43
v0.43.0`). Steps 1 to 4 are the same with that branch in place of `master`. The
same change goes to `master` in a pull request of its own.

## If a release turns out to be bad

Don't move or delete the tag: some people already have it. Fix the problem and
release the next number. Owners who are stuck can run `alice-update --rollback`.
