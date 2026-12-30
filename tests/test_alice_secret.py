"""The files behind the console's Secrets page, and ``alice-secret``. Every value is made up."""
from __future__ import annotations

import base64
import os
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "alice-console"))

from backend import secret_store  # noqa: E402
from backend.secret_store import Exists, Masker, SecretError, SecretStore, tidy  # noqa: E402

VALUE = "made-up/Zq7v+T4nK9wX2b L5cR8"
KEY = "-----BEGIN MADE UP KEY-----\nqW3eR5tY7u\niO9pA1sD3f\n-----END MADE UP KEY-----"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def store(tmp_path) -> SecretStore:
    return SecretStore(tmp_path / "secrets")


# -- the files --------------------------------------------------------------


def test_new_replaced_and_back(store):
    mask = os.umask(0)
    try:
        assert store.put("a", b"one") == "new"
        with pytest.raises(Exists):
            store.put("a", b"two")
        assert store.read("a") == b"one"
        assert store.put("a", b"two", replace=True) == "replaced"
        assert store.put("a", b"three", replace=True) == "replaced"
    finally:
        os.umask(mask)
    assert (store.read("a"), (store.previous / "a").read_bytes()) == (b"three", b"two")
    assert mode(store.root) == mode(store.previous) == 0o700
    assert mode(store.root / "a") == mode(store.previous / "a") == 0o600
    store.restore("a")
    assert (store.read("a"), (store.previous / "a").read_bytes()) == (b"two", b"three")
    store.remove("a")
    assert store.names() == []
    store.restore("a")
    assert store.read("a") == b"two"
    assert not [p for p in store.root.rglob(".new-*")]


def test_the_same_again_does_not_lose_the_one_before(store):
    for v in (b"one", b"two", b"two"):
        store.put("a", v, replace=True)
    assert (store.previous / "a").read_bytes() == b"one"


def test_the_old_one_stays_when_the_new_one_cannot_be_written(store, monkeypatch):
    store.put("a", b"one")
    monkeypatch.setattr(secret_store.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        store.put("a", b"two", replace=True)
    assert store.read("a") == b"one"
    assert sorted(p.name for p in store.root.iterdir()) == [".previous", "a"]


def test_an_open_folder_is_closed_and_a_link_is_not_followed(store, tmp_path):
    store.root.mkdir(mode=0o755)
    other = tmp_path / "other"
    other.write_text("x")
    (store.root / "a").symlink_to(other)
    with pytest.raises(SecretError):
        store.put("a", b"one", replace=True)
    assert other.read_text() == "x" and mode(store.root) == 0o700 and store.names() == []


@pytest.mark.parametrize("name", ["", "../x", "a/b", ".hidden", "a b", "a\n", "x" * 65, None, 3])
def test_names(store, name):
    with pytest.raises(SecretError):
        store.put(name, b"x")
    assert not store.root.exists()


def test_the_list_opens_nothing(store, monkeypatch):
    store.put("b", b"12345")
    store.put("a.yaml", b"1")
    monkeypatch.setattr(Path, "open", None)
    monkeypatch.setattr(Path, "read_bytes", None)
    assert [(s["name"], s["bytes"]) for s in store.names()] == [("a.yaml", 1), ("b", 5)]


def test_a_pasted_value():
    assert tidy(f"  {VALUE}\r\n") == VALUE.encode()
    assert tidy(KEY.replace("\n", "\r\n")) == f"{KEY}\n".encode()
    for bad in ("", " \n", "a\0b", "\ud800", "x" * (secret_store.MAX_BYTES + 1)):
        with pytest.raises(SecretError) as e:
            tidy(bad)
        assert "xx" not in str(e.value)


# -- what a command prints --------------------------------------------------


@pytest.mark.parametrize("size", [1, 2, 7, 1000])
@pytest.mark.parametrize("value", [VALUE, KEY + "\n", "abcabcabd", "aaaaaaaa"])
def test_the_value_is_taken_out_wherever_the_stream_is_cut(value, size):
    v = value.strip()
    basic = base64.b64encode(f"user:{v}".encode()).decode()
    text = f"<{v}> {v}{v} Basic {basic} {quote(v, safe='')} end{v[:5]}".encode()
    m = Masker(value.encode())
    out = b"".join(m.feed(text[i:i + size]) for i in range(0, len(text), size)) + m.feed(b"", last=True)
    assert v.encode() not in out and quote(v, safe="").encode() not in out
    assert out.startswith(b"<[secret]") and out.endswith(b"end" + v[:5].encode())
    assert basic[8:-4].encode() not in out


def test_other_output_is_untouched_and_not_held_back():
    m = Masker(VALUE.encode())
    assert m.feed(b"\x00\xff progress 50%") == b"\x00\xff progress 50%"
    assert m.feed(b"made") == b""  # might be the beginning of it
    assert m.feed(b" of wood") == b"made of wood"


# -- the command ------------------------------------------------------------


def run(folder: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(folder.parent), "ALICE_SECRETS_DIR": str(folder)}
    return subprocess.run([str(ROOT / "bin/alice-secret"), *args], capture_output=True, text=True, env=env, timeout=30, **kw)


SHOW = "import os,sys; v = {}; print(len(v), v); print('oh', v, file=sys.stderr); sys.exit(7)"


@pytest.fixture
def folder(store) -> Path:
    store.put("token", tidy(VALUE))
    store.put("key.pem", tidy(KEY))
    return store.root


@pytest.mark.parametrize("how, code", [([], "sys.stdin.read()"), (["--env", "MADE_UP"], "os.environ['MADE_UP']")])
def test_use(folder, how, code):
    r = run(folder, "use", "token", *how, "--", sys.executable, "-c", SHOW.format(code))
    assert (r.returncode, r.stdout, r.stderr) == (7, f"{len(VALUE)} [secret]\n", "oh [secret]\n")
    r = run(folder, "use", "key.pem", *how, "--", sys.executable, "-c", SHOW.format(code))
    assert r.returncode == 7 and "qW3eR5tY7u" not in r.stdout + r.stderr


def test_nothing_else_reaches_the_command(folder):
    r = run(folder, "use", "token", "--env", "MADE_UP", "--", "sh", "-c", 'echo "$0 $* $PYTHONPATH"; cat; tr "\\0" " " < /proc/$PPID/cmdline', input="typed")
    assert r.returncode == 0 and VALUE not in r.stdout and r.stdout.startswith("sh  \ntyped")


def test_a_command_that_does_not_read_or_goes_away(folder):
    assert run(folder, "use", "token", "--", "true").returncode == 0
    assert run(folder, "use", "token", "--", "sh", "-c", "kill -9 $$").returncode == 137
    r = run(folder, "use", "token", "--", "no-such-command-here")
    assert r.returncode == 2 and "can't be run" in r.stderr and "Traceback" not in r.stderr


def test_list_remove_restore(folder):
    r = run(folder, "list")
    assert [line.split()[0] for line in r.stdout.splitlines()] == ["key.pem", "token"]
    assert f"{len(VALUE)} bytes" in r.stdout and VALUE not in r.stdout
    assert run(folder, "remove", "token").returncode == 0 and not (folder / "token").exists()
    assert run(folder, "restore", "token").returncode == 0 and (folder / "token").read_text() == VALUE
    for args in (("remove", "nothing"), ("use", "nothing", "--", "true"), ("use", "token"), ("use", "token", "--env", "A=B", "--", "true"), ("show", "token")):
        r = run(folder, *args)
        assert r.returncode == 2 and "Traceback" not in r.stderr and VALUE not in r.stdout + r.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_folder_that_is_read_only_here(folder):
    folder.chmod(0o500)
    (folder / ".previous").chmod(0o500)
    try:
        assert run(folder, "use", "token", "--", "true").returncode == 0 and "token" in run(folder, "list").stdout
    finally:
        folder.chmod(0o700)
