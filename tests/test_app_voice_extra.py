"""Voice as something the owner switches on in the app."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "tests"), str(REPO / "apps/alice-console")]

main = pytest.importorskip("backend.main")
from backend import first_run, parts, voice_extra  # noqa: E402
from backend import security as sec  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

HOME = frozenset({"chat", "config"})


@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_DIR", str(tmp_path / "voice"))
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(parts, "PARTS", HOME)
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    return tmp_path / "voice"


def ready(place: Path, **more) -> None:
    (place / "packages").mkdir(parents=True)
    voice_extra.save(fits=voice_extra._fits(), engine="whisper", **more)


def test_only_the_owner_and_only_in_an_owners_app(place, monkeypatch) -> None:
    c = TestClient(main.app, client=("192.168.1.9", 1), base_url="http://192.168.1.5:8089")
    assert c.get("/api/voice-extra").status_code == 401
    c.post("/api/first-run", json={"code": first_run.mint(main.AUTH_FILE), "name": "Robin", "password": "four words in a row"})
    got = c.get("/api/voice-extra").json()
    assert got["state"] == "off" and got["download_mb"] > 500 and "verdict" not in got
    monkeypatch.setattr(parts, "PARTS", None)
    assert c.get("/api/voice-extra").status_code == 404


def test_it_starts_with_voice_only_when_all_is_there(place, monkeypatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(os, "environ", dict(os.environ))
    os.environ["ALICE_CONSOLE_PARTS"] = "chat,config"
    assert not voice_extra.prepare()                              # never switched on
    ready(place, on=False)
    assert not voice_extra.prepare()
    voice_extra.save(on=True, fits="3.1-other")
    assert not voice_extra.prepare()                              # packages of another Python
    voice_extra.save(fits=voice_extra._fits())
    assert voice_extra.prepare()
    assert os.environ["ALICE_CONSOLE_VOICE"] == "local" and os.environ["ALICE_CONSOLE_PARTS"] == "chat,config,voice"
    assert os.environ["ALICE_CONSOLE_STT"] == "whisper" and sys.path[-1] == str(place / "packages")
    assert os.environ["TMPDIR"] == str(place / "run") and (place / "run").is_dir()       # /tmp is noexec there
    del os.environ["ALICE_CONSOLE_PARTS"]                         # the author's hosts
    assert not voice_extra.prepare()


@pytest.mark.parametrize("flags, engine, too_old", [
    ({"sse2", "avx", "avx2", "avx_vnni"}, "parakeet", False), ({"sse2", "avx"}, "whisper", False),
    ({"sse2", "sse4_2"}, "whisper", True), ({"asimd"}, "whisper", False),
])
def test_what_this_processor_can_do(place, monkeypatch, flags, engine, too_old) -> None:
    monkeypatch.setattr(voice_extra, "_cpu_flags", lambda: flags)
    m = voice_extra.machine()
    assert (m["engine"], m["too_old"]) == (engine, too_old)


def fake_fetch(monkeypatch, script: str) -> None:
    """The process that downloads, played by ``script``."""
    real = voice_extra.asyncio.create_subprocess_exec

    async def run(*args, **kw):
        if "fetch" in args:
            args = (sys.executable, "-c", script)
        return await real(*args, **kw)

    monkeypatch.setattr(voice_extra.asyncio, "create_subprocess_exec", run)


def until(what, seconds=10):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end
        time.sleep(0.05)


def signed_in(c: TestClient) -> TestClient:
    c.post("/api/first-run", json={"code": first_run.mint(main.AUTH_FILE), "name": "Robin", "password": "four words in a row"})
    return c


def client() -> TestClient:
    return TestClient(main.app, client=("192.168.1.9", 1), base_url="http://192.168.1.5:8089")


def test_switching_on(place, monkeypatch) -> None:
    anew = []
    monkeypatch.setattr(voice_extra, "start_anew", lambda: anew.append(1))
    monkeypatch.setattr(voice_extra.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10**12})())
    fake_fetch(monkeypatch, 'import json,time\nprint(json.dumps({"step":"models"}),flush=True)\ntime.sleep(1)\nprint(json.dumps({"step":"done"}))')
    with client() as c:
        signed_in(c)
        assert c.post("/api/voice-extra/on").json()["state"] == "working"
        until(lambda: c.get("/api/voice-extra").json().get("step") == "models")
        assert 0 <= c.get("/api/voice-extra").json()["percent"] <= 99
        until(lambda: anew)
    assert json.loads((place / "extra.json").read_text())["on"] is True


def test_a_download_that_fails_leaves_everything_as_it_was(place, monkeypatch) -> None:
    monkeypatch.setattr(voice_extra, "start_anew", lambda: pytest.fail("started anew"))
    monkeypatch.setattr(voice_extra.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10**12})())
    fake_fetch(monkeypatch, 'import json,sys\nprint(json.dumps({"step":"failed","why":"No network."}));sys.exit(1)')
    with client() as c:
        signed_in(c)
        c.post("/api/voice-extra/on")
        until(lambda: c.get("/api/voice-extra").json()["state"] == "failed")
        assert c.get("/api/voice-extra").json()["why"] == "No network."
    assert not voice_extra.settings().get("on")


def test_no_room_no_start(place, monkeypatch) -> None:
    monkeypatch.setattr(voice_extra.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10**8})())
    with client() as c:
        signed_in(c)
        r = c.post("/api/voice-extra/on")
        assert r.status_code == 409 and "space" in r.json()["detail"]


def test_the_test_runs_here() -> None:
    out = subprocess.run([sys.executable, "-c", voice_extra._TEST], capture_output=True, text=True, timeout=60)
    assert float(out.stdout) > 0
    assert [voice_extra.verdict(x, "parakeet") for x in (0, 100, 1000)] == ["slow", "ok", "good"]
    assert [voice_extra.verdict(x, "whisper") for x in (0, 100, 1000)] == ["slow", "slow", "ok"]     # never promises too much


def test_an_owner_hears_a_neutral_sample(tmp_path) -> None:
    code = "import sys; sys.path.insert(0, sys.argv[1]); from backend import voice; print(voice.PREVIEW_TEXT, [v['id'] for v in voice.VOICES if not v['live']])"
    for env, name in (({"ALICE_CONSOLE_PARTS": "chat,voice"}, False), ({}, True)):
        out = subprocess.run([sys.executable, "-c", code, str(REPO / "apps/alice-console")], capture_output=True, text=True,
                             check=True, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ALICE_CONSOLE_VOICE": "off", **env}).stdout
        assert ("Jason" in out) is name and ("[]" in out) is not name
