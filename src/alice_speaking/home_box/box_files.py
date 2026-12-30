"""Runs in the inner box, for one file tool: what it can't open there, nobody opens. Standard library and grep only.

One argument, a JSON object: ``do`` and what it needs. The answer goes to stdout; a reason why not to stderr, with exit code 1.
"""

import fnmatch
import json
import os
import stat
import subprocess
import sys

MOST_OUT = 60_000


def _open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise OSError("that isn't a file")
    return os.fdopen(fd, "rb")


def read(given):
    with _open(given["path"]) as fh:
        data = fh.read(given["most"] + 1)
    if len(data) > given["most"]:
        raise OSError("the file is too large")
    sys.stdout.buffer.write(data)


def _put(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def write(given):
    data = sys.stdin.buffer.read()
    _put(given["path"], data)
    print(f"Written: {given['path']} ({len(data)} bytes).")


def edit(given):
    pairs = json.loads(sys.stdin.buffer.read())
    with _open(given["path"]) as fh:
        text = fh.read().decode("utf-8")
    n = 0
    for old, new, everywhere in pairs:
        found = text.count(old) if old else 0
        if not found:
            raise OSError("the old text isn't in the file")
        if found > 1 and not everywhere:
            raise OSError(f"the old text is there {found} times; give more of it, or replace all")
        text, n = text.replace(old, new) if everywhere else text.replace(old, new, 1), n + (found if everywhere else 1)
    _put(given["path"], text.encode("utf-8"))
    print(f"Edited: {given['path']} ({n} replacement{'' if n == 1 else 's'}).")


def _files(path):
    for folder, folders, names in os.walk(path):
        folders[:] = sorted(d for d in folders if d not in (".git", "node_modules"))
        for name in names:
            yield os.path.join(folder, name)


def glob(given):
    base, pattern = given["path"], str(given.get("pattern") or "*")
    if os.path.isabs(pattern):
        base, pattern = "/", pattern.lstrip("/")
    found = [f for f in _files(base) for r in [os.path.relpath(f, base)]
             if fnmatch.fnmatch(r, pattern) or pattern.startswith("**/") and fnmatch.fnmatch(r, pattern[3:]) or "/" not in pattern and fnmatch.fnmatch(os.path.basename(f), pattern)]
    found.sort(key=lambda f: -os.lstat(f).st_mtime)
    _say("\n".join(found[:int(given.get("limit") or 100)]) or "No files found.")


def list_(given):
    _say("\n".join(sorted(e.name + ("/" if e.is_dir(follow_symlinks=False) else "") for e in os.scandir(given["path"]))) or "(empty)")


def grep(given):
    how = given.get("output_mode") or "files_with_matches"
    args = ["grep", "-rIs", "--exclude-dir=.git", "--exclude-dir=node_modules", "-F" if given.get("literal") else "-P"]
    args += {"files_with_matches": ["-l"], "count": ["-c"]}.get(how, ["-n"])
    if given.get("-i") or given.get("ignoreCase"):
        args.append("-i")
    if how == "content":
        for flag, key in (("-A", "-A"), ("-B", "-B"), ("-C", "-C"), ("-C", "context")):
            if given.get(key):
                args.append(f"{flag}{int(given[key])}")
    if given.get("glob"):
        args.append(f"--include={given['glob']}")
    done = subprocess.run([*args, "-e", str(given.get("pattern") or ""), "--", given["path"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if done.returncode > 1:
        raise OSError(done.stderr.decode("utf-8", "replace").strip() or "the pattern can't be used")
    lines = done.stdout.decode("utf-8", "replace").splitlines()
    if how == "count":
        lines = [x for x in lines if not x.endswith(":0")]
    skip, most = int(given.get("offset") or 0), int(given.get("head_limit") or given.get("limit") or 250)
    _say("\n".join(lines[skip:skip + most]) or "No matches found.")


def _say(text):
    print(text if len(text) <= MOST_OUT else text[:MOST_OUT] + "\n(cut off here)")


def main():
    given = json.loads(sys.argv[1])
    try:
        {"read": read, "write": write, "edit": edit, "glob": glob, "list": list_, "grep": grep}[given["do"]](given)
    except (OSError, ValueError) as exc:
        print(getattr(exc, "strerror", None) or exc, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
