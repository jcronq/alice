"""tools/wakeword/record.py: what it keeps, and whom it answers."""

from __future__ import annotations

import http.client
import sys
import threading
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "wakeword"))
import record  # noqa: E402


@pytest.fixture
def server(tmp_path):
    s = record.serve(tmp_path / "takes", "Alice", 20, 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s, tmp_path / "takes"
    s.shutdown()
    s.server_close()


def ask(s, method, path, body=None, **headers):
    c = http.client.HTTPConnection("127.0.0.1", s.server_port, timeout=5)
    c.request(method, path, body, headers)
    r = c.getresponse()
    return r.status, r.read().decode()


def test_only_this_computer(server):
    assert server[0].server_address[0] == "127.0.0.1"


def test_the_page_says_what_it_keeps(server):
    code, text = ask(server[0], "GET", "/")
    assert code == 200 and str(server[1]) in text and "Nothing is sent anywhere" in text
    assert (
        "src=" not in text.replace("src=ctx", "")
        and "http://" not in text
        and "https://" not in text
    )


def test_a_take_is_one_wav_and_nothing_else(server):
    s, folder = server
    pcm = b"\x01\x00" * 16000
    code, text = ask(
        s, "POST", "/take?label=A&kind=near&n=3", pcm, **{"X-Wakeword": "1"}
    )
    assert (code, text) == (200, "A/near-03.wav")
    assert [str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()] == [
        "A/near-03.wav"
    ]
    with wave.open(str(folder / "A" / "near-03.wav")) as w:
        assert (w.getframerate(), w.getnchannels(), w.getnframes()) == (16000, 1, 16000)


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/take?label=..%2Fx&kind=near&n=1", {"X-Wakeword": "1"}),
        ("/take?label=A&kind=else&n=1", {"X-Wakeword": "1"}),
        ("/take?label=A&kind=near&n=x", {"X-Wakeword": "1"}),
        ("/take?label=A&kind=near&n=1", {}),  # what another website's form would send
        ("/take?label=A&kind=near&n=1", {"X-Wakeword": "1", "Host": "evil.example"}),
    ],
)
def test_everything_else_is_refused(server, path, headers):
    code, _ = ask(server[0], "POST", path, b"\0\0" * 100, **headers)
    assert code == 400 and not server[1].exists()
