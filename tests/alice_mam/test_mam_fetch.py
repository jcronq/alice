"""Offline tests for alice_mam.mam_fetch.

Zero requests to myanonamouse.net: every test injects a fake session and a
fake subprocess runner, and an autouse fixture makes any real socket
connection raise.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from alice_mam import mam_fetch
from alice_mam.mam_fetch import MamAuthError, MamClient, MamError

FIXTURE = Path(__file__).parent / "fixtures" / "sample_response.json"
TORRENT = b"d8:announce30:https://tracker.example/announce4:infod4:name4:booke"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted during mam_fetch tests")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(mam_fetch.subprocess, "run", refuse)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b"", set_mam_id=None):
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.cookies = requests.cookies.RequestsCookieJar()
        if set_mam_id:
            self.cookies.set("mam_id", set_mam_id)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now
        self.slept = []

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def __call__(self):
        return self.now


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "ledger.json"


def make_client(responses, ledger, clock=None, gap=60.0):
    clock = clock or FakeClock()
    session = FakeSession(responses)
    client = MamClient("secret-id", session=session, ledger_path=ledger,
                       cookie_state_path=ledger.parent / "cookie.json", sleep=clock.sleep, clock=clock, uniform=lambda lo, hi: gap)
    return client, session, clock


def ok_runner(calls):
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stderr=b"")
    return run


def sample_rows():
    return json.loads(FIXTURE.read_text())["data"]


def test_load_mam_id_seed_then_state(tmp_path):
    seed, state = tmp_path / "mam.yaml", tmp_path / "cookie.json"
    seed.write_text('mam_id: "abc123"\n')
    assert mam_fetch.load_mam_id(state, seed) == "abc123"
    mam_fetch.save_mam_id("rotated", state, 1.0)
    assert mam_fetch.load_mam_id(state, seed) == "rotated"
    seed.write_text("other: 1\n")
    state.unlink()
    with pytest.raises(ValueError):
        mam_fetch.load_mam_id(state, seed)


def test_client_sends_honest_user_agent_and_one_cookie(ledger):
    client, session, _ = make_client([FakeResponse(payload={"data": []})], ledger)
    mam_fetch.search(client, "a")
    assert session.headers["User-Agent"] == "alice-mam-fetch/1.0 (personal script)"
    assert session.calls[0][2]["headers"] == {"Cookie": "mam_id=secret-id"}


def test_rotated_cookie_is_used_and_saved_0600(ledger):
    state = ledger.parent / "cookie.json"
    client, session, _ = make_client([
        FakeResponse(payload={"data": sample_rows()}, set_mam_id="NEW-ID"),
        FakeResponse(content=TORRENT),
    ], ledger)
    rows = mam_fetch.search(client, "a")
    mam_fetch.download_torrent(client, mam_fetch.pick(rows))
    assert session.calls[1][2]["headers"] == {"Cookie": "mam_id=NEW-ID"}
    assert json.loads(state.read_text())["mam_id"] == "NEW-ID"
    assert "saved_at" in json.loads(state.read_text())
    assert state.stat().st_mode & 0o777 == 0o600
    assert not state.with_suffix(".tmp").exists()


def test_no_state_file_without_rotation(ledger):
    client, _, _ = make_client([FakeResponse(payload={"data": []})], ledger)
    mam_fetch.search(client, "a")
    assert not (ledger.parent / "cookie.json").exists()


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_raise_not_empty(status, ledger):
    client, _, _ = make_client([FakeResponse(status)], ledger)
    with pytest.raises(MamAuthError):
        mam_fetch.search(client, "anything")


@pytest.mark.parametrize("status", [302, 429, 500])
def test_other_http_statuses_stop(status, ledger):
    client, session, _ = make_client([FakeResponse(status)], ledger)
    with pytest.raises(MamError, match=str(status)):
        mam_fetch.search(client, "anything")
    assert session.calls[0][2]["allow_redirects"] is False


def test_transport_error_message_hides_url(ledger):
    exc = requests.ConnectionError("Max retries exceeded with url: /tor/download.php/SECRETHASH")
    client, _, _ = make_client([exc], ledger)
    with pytest.raises(MamError) as info:
        mam_fetch.download_torrent(client, {"id": 5, "dl": "SECRETHASH"})
    assert "SECRETHASH" not in str(info.value)


def test_one_search_per_run(ledger):
    client, session, _ = make_client([FakeResponse(payload={"data": []})] * 2, ledger)
    mam_fetch.search(client, "a")
    with pytest.raises(MamError, match="second search"):
        mam_fetch.search(client, "a")
    assert len(session.calls) == 1


def test_gap_enforced_across_runs(ledger):
    clock = FakeClock()
    first, _, _ = make_client([FakeResponse(payload={"data": []})], ledger, clock=clock)
    mam_fetch.search(first, "a")
    clock.now += 10
    second, _, _ = make_client([FakeResponse(payload={"data": []})], ledger, clock=clock, gap=55.0)
    mam_fetch.search(second, "a")
    assert clock.slept == [45.0]


def test_gap_is_drawn_from_40_to_80(ledger):
    seen = []
    client = MamClient("x", session=FakeSession([FakeResponse(payload={"data": []})]),
                       ledger_path=ledger, sleep=lambda s: None, clock=FakeClock(),
                       uniform=lambda lo, hi: seen.append((lo, hi)) or lo)
    ledger.write_text(json.dumps({"requests": [999_990.0]}))
    mam_fetch.search(client, "a")
    assert seen == [(40, 80)]


def test_no_wait_when_last_request_is_old(ledger):
    clock = FakeClock()
    ledger.write_text(json.dumps({"requests": [clock.now - 500]}))
    client, _, _ = make_client([FakeResponse(payload={"data": []})], ledger, clock=clock)
    mam_fetch.search(client, "a")
    assert clock.slept == []


def test_daily_cap_refuses_without_request(ledger):
    clock = FakeClock()
    stamps = [clock.now - 3600 - i for i in range(mam_fetch.DAILY_CAP)]
    ledger.write_text(json.dumps({"requests": stamps}))
    client, session, _ = make_client([FakeResponse(payload={"data": []})], ledger, clock=clock)
    with pytest.raises(MamError, match="daily cap"):
        mam_fetch.search(client, "a")
    assert session.calls == []


def test_old_ledger_entries_expire(ledger):
    clock = FakeClock()
    stamps = [clock.now - 25 * 3600] * mam_fetch.DAILY_CAP
    ledger.write_text(json.dumps({"requests": stamps}))
    client, _, _ = make_client([FakeResponse(payload={"data": []})], ledger, clock=clock)
    mam_fetch.search(client, "a")
    assert json.loads(ledger.read_text())["requests"] == [clock.now]


def test_failed_request_still_counts_in_ledger(ledger):
    client, _, _ = make_client([FakeResponse(500)], ledger)
    with pytest.raises(MamError):
        mam_fetch.search(client, "a")
    assert len(json.loads(ledger.read_text())["requests"]) == 1


def test_search_text_passed_unchanged(ledger):
    client, session, _ = make_client([FakeResponse(payload={"data": []})], ledger)
    mam_fetch.search(client, "The Twice-Dead King: Ruin  Nate Crowley")
    assert session.calls[0][2]["json"]["tor"]["text"] == "The Twice-Dead King: Ruin  Nate Crowley"


def test_search_nothing_returned_is_empty(ledger):
    client, _, _ = make_client([FakeResponse(payload={"error": "Nothing returned, out of 0"})], ledger)
    assert mam_fetch.search(client, "zzz") == []


def test_search_unknown_error_raises(ledger):
    client, _, _ = make_client([FakeResponse(payload={"error": "Error, you are not signed in"})], ledger)
    with pytest.raises(MamError):
        mam_fetch.search(client, "zzz")


def test_pick_prefers_freeleech_over_more_seeders():
    assert mam_fetch.pick(sample_rows())["id"] == 7781234  # FL, 42 seeders vs non-FL 128


def test_pick_allow_non_freeleech_takes_most_seeded():
    assert mam_fetch.pick(sample_rows(), allow_non_freeleech=True)["id"] == 7781235


def test_pick_drops_non_english_and_non_ebook():
    rows = [r for r in sample_rows() if r["id"] in (7781236, 7781237)]
    assert mam_fetch.pick(rows, allow_non_freeleech=True) is None


def test_download_rejects_non_torrent_body(ledger):
    client, _, _ = make_client([FakeResponse(content=b"<html>login</html>")], ledger)
    with pytest.raises(MamError) as info:
        mam_fetch.download_torrent(client, {"id": 1, "dl": "SECRETHASH"})
    assert "SECRETHASH" not in str(info.value)


def test_fetch_end_to_end_offline(ledger):
    client, session, clock = make_client([
        FakeResponse(payload={"data": sample_rows()}),
        FakeResponse(content=TORRENT),
    ], ledger)
    calls = []
    result = mam_fetch.fetch("The Twice-Dead King: Ruin", "Nate Crowley", client=client, run=ok_runner(calls))
    assert result["sent"] is True and result["chosen"]["id"] == 7781234
    assert [c[0] for c in session.calls] == ["POST", "GET"]
    assert session.calls[1][1].endswith("/download.php/AAA111FREELEECHHASH")
    assert clock.slept == [60.0]  # gap between search and download
    assert "AAA111FREELEECHHASH" not in json.dumps(result)
    cmd, kwargs = calls[0]
    assert cmd[:3] == ["ssh", "-o", "BatchMode=yes"] and cmd[3] == mam_fetch.BRIDGE_HOST
    assert kwargs["input"] == TORRENT
    assert result["dest"].startswith("seedbox:/home/prometheansun/watch/qbittorrent/")


def test_fetch_no_freeleech_does_not_download(ledger):
    rows = [r for r in sample_rows() if not mam_fetch.is_freeleech(r)]
    client, session, _ = make_client([FakeResponse(payload={"data": rows})], ledger)
    calls = []
    result = mam_fetch.fetch("t", "a", client=client, run=ok_runner(calls))
    assert result["sent"] is False and result["reason"] == "no_freeleech"
    assert len(session.calls) == 1 and calls == []


def test_seedbox_handoff_failure_raises():
    def failing(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stderr=b"boom")
    with pytest.raises(RuntimeError, match="rc=1"):
        mam_fetch.send_to_seedbox(TORRENT, "x", run=failing)


@pytest.mark.parametrize("exc,code,label", [
    (MamAuthError("HTTP 403"), 3, "AUTH ERROR"),
    (MamError("daily cap"), 4, "STOPPED"),
])
def test_main_error_exit_codes(monkeypatch, capsys, exc, code, label):
    def raise_it(*a, **k):
        raise exc
    monkeypatch.setattr(mam_fetch, "fetch", raise_it)
    assert mam_fetch.main(["t", "a"]) == code
    assert label in capsys.readouterr().err


def test_uppercase_lang_code_is_english():
    row = {"id": 1, "title": "x", "filetype": "epub", "lang_code": "ENG"}
    assert mam_fetch.is_english_ebook(row)


def test_no_candidates_reports_raw_row_count():
    class FakeClient:
        pass
    rows = [{"id": 1, "title": "x", "filetype": "epub", "lang_code": "FRA"}]
    orig = mam_fetch.search
    mam_fetch.search = lambda client, q: rows
    try:
        out = mam_fetch.fetch("t", "a", client=FakeClient())
    finally:
        mam_fetch.search = orig
    assert out == {"sent": False, "reason": "no_candidates", "raw_rows": 1, "top3": []}
