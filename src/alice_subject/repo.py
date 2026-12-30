"""The way from her copy of the repository to the server.

She commits in her copy and asks for it to be put up. Code outside the box does that, because it needs the login she
doesn't have. It never runs git in a folder she can write in, where the folder's own settings could make it start
a program: the box packs the commits into one file, and only that is read here.

What goes up is a branch ``agent/<name>/…`` and a draft pull request. No merging, no release, no other branch.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import pathlib
import re
import shutil
from typing import Awaitable, Callable, Optional, Sequence

from .box import Box
from .settings import Subject

Run = Callable[..., Awaitable[tuple[int, str]]]
_BRANCH = re.compile(r"[a-z0-9][a-z0-9-]{1,60}")
MAX_BUNDLE = 200 << 20


class RepoError(RuntimeError):
    """In words she can do something with."""


async def run(*command: str, cwd: Optional[pathlib.Path] = None, given: str = "") -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    proc = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(given.encode()), 600)
    return proc.returncode or 0, out.decode("utf-8", "replace")


def fits(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


class Repo:
    def __init__(self, subject: Subject, box: Box, *, run: Run = run) -> None:
        self._subject, self._box, self._run = subject, box, run

    async def _git(self, *args: str) -> str:
        code, out = await self._run("git", "-c", "core.hooksPath=/dev/null", "-c", "fetch.fsckObjects=true",
                                    f"--git-dir={self._box.mirror}", *args)
        if code != 0:
            raise RepoError(f"git {args[0]} didn't work: {out.strip()[-400:]}")
        return out

    async def refresh(self) -> None:
        """The state on the server, for her to fetch from."""
        if not self._subject.repo:
            return
        if not (self._box.mirror / "HEAD").exists():
            code, out = await self._run("git", "init", "--quiet", "--bare", str(self._box.mirror))
            if code != 0:
                raise RepoError(out.strip()[-400:])
            await self._git("symbolic-ref", "HEAD", f"refs/heads/{self._subject.branch}")
        await self._git("fetch", "--quiet", "--prune", "--no-tags", self._subject.repo, "+refs/heads/*:refs/heads/*")
        if not (self._box.repo / ".git").exists():
            code, out = await self._box.run("git", "clone", "--quiet", "--no-hardlinks", str(self._box.mirror), str(self._box.repo))
            if code != 0:
                raise RepoError(f"her copy couldn't be made: {out.strip()[-400:]}")

    async def publish(self, branch: str, title: str, text: str, allowed: Sequence[str]) -> str:
        """Puts ``branch`` of her copy up. ``allowed``: which files this request may change. The address of the pull request."""
        if not self._subject.repo:
            raise RepoError("this subject has no repository")
        if not allowed:
            raise RepoError("this request may not change anything")
        if not _BRANCH.fullmatch(branch):
            raise RepoError("a branch has small letters, digits and hyphens")
        if not title.strip():
            raise RepoError("it needs a title")
        await self.refresh()
        base = f"refs/heads/{self._subject.branch}"
        packed = self._box.root / "tmp" / "up.bundle"
        code, out = await self._box.run("git", "bundle", "create", str(packed), f"refs/heads/{branch}", cwd=self._box.repo)
        if code != 0:
            raise RepoError(f"branch {branch} couldn't be packed: {out.strip()[-300:]}")
        incoming, ref = self._subject.kept / "up.bundle", f"refs/incoming/{branch}"
        self._take(packed, incoming)
        try:
            await self._git("fetch", "--quiet", "--no-tags", str(incoming), f"+refs/heads/{branch}:{ref}")
        finally:
            incoming.unlink(missing_ok=True)
        changed = [p for p in (await self._git("diff", "--name-only", "--no-renames", "-z", f"{base}...{ref}")).split("\0") if p]
        if not changed:
            raise RepoError("there is nothing new on that branch")
        # Every commit, not only the sum: what one adds and the next takes away would go up, too. Of a merge, what it
        # took from neither side (-c): the rest is in the commits themselves, or on the server already.
        log = await self._git("log", "--format=", "--name-only", "--no-renames", "-c", "-z", f"{base}..{ref}")
        touched = sorted({p for p in log.split("\0") if p} | set(changed))
        if odd := [p for p in touched if fits(p, self._subject.never) or not fits(p, allowed)]:
            raise RepoError("this request may not change " + ", ".join(odd[:10]) + (" and more" if len(odd) > 10 else ""))
        target = f"agent/{self._subject.name}/{branch}"
        await self._git("push", "--quiet", self._subject.repo, f"{ref}:refs/heads/{target}")
        return await self._pull_request(target, title.strip()[:200], text)

    async def holds(self, branch: str, path: str) -> bool:
        """Is this file in what was put up?"""
        code, _ = await self._run("git", f"--git-dir={self._box.mirror}", "cat-file", "-e", f"refs/incoming/{branch}:{path}")
        return code == 0

    @staticmethod
    def _take(packed: pathlib.Path, to: pathlib.Path) -> None:
        """Copies the file itself: a link in its place could lead anywhere."""
        with os.fdopen(os.open(packed, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
            if os.fstat(src.fileno()).st_size > MAX_BUNDLE:
                raise RepoError("that is too large")
            with to.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        packed.unlink(missing_ok=True)

    async def _pull_request(self, branch: str, title: str, text: str) -> str:
        where = ("--repo", self._subject.repo.removesuffix(".git").removeprefix("https://github.com/"))
        code, out = await self._run("gh", "pr", "view", branch, *where, "--json", "url,state", "-q", 'select(.state=="OPEN").url')
        if code == 0 and out.strip():
            return out.strip()
        code, out = await self._run("gh", "pr", "create", "--draft", *where, "--head", branch, "--base", self._subject.branch,
                                    "--title", title, "--body-file", "-", given=text)
        if code != 0:
            raise RepoError(f"the branch is up as {branch}, but not the pull request: {out.strip()[-300:]}")
        return out.strip().splitlines()[-1]
