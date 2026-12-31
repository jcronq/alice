"""The net for passwords and keys in messages: what it cuts and what it leaves.

Everything here is made up. ``secret_net_messages`` was written by somebody who
didn't know the rules; the lists below are the cases thought of while making them.
"""

from __future__ import annotations

import logging
import time

import pytest

from core import secret_net
from core.secret_net import MARK, clean, clean_file, cut, enabled, note

from tests.secret_net_messages import MACHINE, ORDINARY, SECRETS

KEY = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU1vW3xY5zA7"
PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n" * 4 + "-----END " + "PRIVATE KEY-----"


def test_ordinary_messages_go_through_untouched():
    wrong = [t for t in ORDINARY if cut(t).text != t]
    assert len(ORDINARY) >= 200 and wrong == []


def test_how_many_secrets_are_caught():
    """All keys; of the passwords in people's own words most, not all."""
    missed = [any(v in cut(x["text"]).text for v in x["values"]) for x in SECRETS]
    assert len(SECRETS) >= 60 and MACHINE == 40
    assert not any(missed[:MACHINE])
    assert sum(missed[MACHINE:]) <= 11


@pytest.mark.parametrize("text", [
    "the password is wrong", "password is fine now thanks", "Password: still not working", "pwd is /home/robin",
    "password: see the note on the fridge", "GPIO pin: 1024 no such pin", "the pin is 12 on the esp32",
    "secret: github-token-2", "token: gpt-4o-2024-08-06", "password is 8 characters minimum",
    "password: 10-16 characters", "password = get_password()", 'password=os.environ["DB_PASSWORD"]',
    "password: ********", "password: <your password>", "API_KEY=${API_KEY}", "token is 128000 long",
    "I changed the password to something stronger", "password is 1Password's problem", "pass: 9726 failed: 6",
    "boarding pass: QX7K2M", "the private key is at ~/.ssh/id_ed25519", "password: 2026-03-04 changed",
    "the wifi password is on the router", "password: str, username: str", "key: F#m7b5add11 then G",
    "https://example.com/reset?token=8f3a9c2e1b7d4a60ff", "https://example.com/?password=hunter2abc",
    "The Password Is Swordfish is a great movie", "the door code is broken", "zip code is 14450",
    "ghp_" + "x" * 36, "AKIAIOSFODNN7" + "EXAMPLE", "it starts with -----BEGIN " + "PRIVATE KEY----- is that right?",
    # A link to sign in stays a link.
    "https://example.com/in?t=eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlLW1hZGUtdXA",
])
def test_left_alone(text):
    assert cut(text).text == text


@pytest.mark.parametrize("text, left", [
    ("password: hunter2", "password: {}"),
    ("the password is swordfish", "the password is {}"),
    ('the wifi password is "bluebird"', 'the wifi password is "{}"'),
    ("The password for the router is hunter2.", "The password for the router is {}."),
    ("changed the password to Sunfish88, ok?", "changed the password to {}, ok?"),
    ("password: correct horse battery staple\nbye", "password: {}\nbye"),
    ("password:\nhunter2", "password:\n{}"),
    ("pin is 4821", "pin is {}"),
    ("user: bob pass: hunter2", "user: bob pass: {}"),
    ("export DB_PASSWORD='hunter2'", "export DB_PASSWORD='{}'"),
    ('{"password": "hunter2", "a": 1}', '{{"password": "{}", "a": 1}}'),
    ("postgres://bob:hunter2@db.example.com/x", "postgres://bob:{}@db.example.com/x"),
    ("api key: 8f3a9c2e1b7d4a60ff", "api key: {}"),
    (f"here: {KEY} thanks", "here: {} thanks"),
    (f"key\n{PEM}\nok", "key\n{}\nok"),
    (f"cut off {PEM[:100]}", "cut off {}"),
])
def test_cut_out_and_nothing_else(text, left):
    once = cut(text).text
    assert once == left.format(MARK)
    assert cut(once).text == once  # the console and the status site may both do it


def test_it_never_takes_long():
    for text in ("password is " * 20000, "password for " * 9000, "a-" * 60000, "pass: user: " * 9000, "http://a:" * 20000,
                 "-----BEGIN " + "PRIVATE KEY-----" * 3000, "password: " + "abc " * 20000):
        began = time.monotonic()
        cut(text)
        assert time.monotonic() - began < 5, text[:20]


def test_everything_in_a_request():
    assert clean({"before": ["password: hunter2", 3], "quick": {"heard": None}}) == {
        "before": [f"password: {MARK}", 3], "quick": {"heard": None},
    }


def test_when_the_net_fails_the_message_still_arrives(monkeypatch, caplog, tmp_path):
    def fail(text, **_k):
        raise RuntimeError(f"can't read {text}")

    monkeypatch.setattr(secret_net, "cut", fail)
    file = tmp_path / "a.txt"
    file.write_text("password: hunter2")
    with caplog.at_level(logging.DEBUG):
        assert clean("password: hunter2") == "password: hunter2"
        assert clean_file(file) is False
    assert caplog.text.count("RuntimeError") == 2 and "hunter2" not in caplog.text


def test_files(tmp_path):
    env, story, picture, link = (tmp_path / n for n in ("a.env", "story.txt", "p.jpg", "link"))
    env.write_text(f"# mine\nDB_PASSWORD=hunter2\nKEY={KEY}\n")
    env.chmod(0o640)
    story.write_text("The password is swordfish, he whispered.")
    picture.write_bytes(b"\xff\xd8\0password: hunter2")
    link.symlink_to(env)
    assert not clean_file(link) and clean_file(env)
    assert env.read_text() == f"# mine\nDB_PASSWORD={MARK}\nKEY={MARK}\n" and env.stat().st_mode & 0o777 == 0o640
    assert not clean_file(story) and not clean_file(picture) and not clean_file(tmp_path / "none")
    assert picture.read_bytes().endswith(b"hunter2")


@pytest.mark.parametrize("content, on", [(None, True), ("on\n", True), ("", True), ("off\n", False), ("OFF", False)])
def test_the_switch(tmp_path, content, on):
    if content is not None:
        (tmp_path / "secret-net").write_text(content)
    assert enabled(tmp_path) is on


def test_only_the_owner_is_sent_to_the_page():
    assert "/#secrets" in note("Robin") and "only" not in note("Robin")
    other = note("Kim", owner="Robin")
    assert "/#secrets" not in other and "only Robin has the Secrets page" in other


def test_nobody_is_sent_to_a_page_that_isnt_there(monkeypatch):
    monkeypatch.setenv("ALICE_SECRETS_PAGE", "off")
    for text in (note("Robin"), note("Kim", owner="Robin", group=True)):
        assert "Secrets" not in text and "no safe place yet" in text and "don't ask for it again" in text
        assert "Robin enters it in the app, under their picture, then Credentials" in text
    assert "Say so to Kim" in text and "has to be changed" in text
