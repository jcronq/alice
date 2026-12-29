"""Phase A of the personae plan: ``core.config.personae``.

Covers the loader's parsing surface end-to-end:

- minimal load (only required fields → defaults fill in)
- full load (every field present + parsed)
- missing-required-field raises a clear error
- malformed YAML raises a clear error
- ``placeholder()`` matches today's defaults

The downstream rendering (``meta.system_persona`` template) is
exercised separately in :mod:`tests.test_personae_template`.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from core.config.personae import (
    AgentPersona,
    Personae,
    PersonaeError,
    UserPersona,
    from_mapping,
    load,
    placeholder,
)


def _write(mind: pathlib.Path, body: str) -> pathlib.Path:
    mind.mkdir(parents=True, exist_ok=True)
    path = mind / "personae.yml"
    path.write_text(body)
    return path


def test_load_minimal_personae(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        """
        agent:
          name: Eve
        user:
          name: Jordan
        """,
    )
    p = load(tmp_path)
    assert p.agent == AgentPersona(name="Eve")
    assert p.user == UserPersona(name="Jordan", addressing="first name")


def test_load_full_personae(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        """
        agent:
          name: Alice
          pronouns: she/her
          tagline: concise assistant
          lineage: Named for A.L.I.C.E., the 1995 chatbot.
          voice:
            summary: Executive-level assistant.
            rules:
              - Be helpful.
              - Have opinions.
        user:
          name: Jeremy
          pronouns: he/him
          addressing: first name
          relationship: friend
          about:
            - Software engineer.
            - EDT timezone.
        """,
    )
    p = load(tmp_path)
    assert p.agent.name == "Alice"
    assert p.agent.pronouns == "she/her"
    assert p.agent.tagline == "concise assistant"
    assert p.agent.lineage.startswith("Named for A.L.I.C.E.")
    assert p.agent.voice_summary == "Executive-level assistant."
    assert p.agent.voice_rules == ("Be helpful.", "Have opinions.")
    assert p.user.name == "Jeremy"
    assert p.user.pronouns == "he/him"
    assert p.user.relationship == "friend"
    assert p.user.about == ("Software engineer.", "EDT timezone.")


def test_load_missing_required_agent_name(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        """
        agent: {}
        user:
          name: Jordan
        """,
    )
    with pytest.raises(PersonaeError, match="agent.name"):
        load(tmp_path)


def test_load_missing_required_user_name(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        """
        agent:
          name: Alice
        user: {}
        """,
    )
    with pytest.raises(PersonaeError, match="user.name"):
        load(tmp_path)


def test_load_missing_file_raises_filenotfound(tmp_path: pathlib.Path) -> None:
    with pytest.raises(FileNotFoundError):
        load(tmp_path)


def test_load_yaml_parse_error(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "agent: {name: : :")
    with pytest.raises(PersonaeError, match="failed to parse"):
        load(tmp_path)


def test_placeholder_matches_default_defaults() -> None:
    p = placeholder()
    assert p.agent.name == "Alice"
    assert p.user.name == "the operator"


def test_from_mapping_voice_rules_must_be_list() -> None:
    with pytest.raises(PersonaeError, match="agent.voice.rules"):
        from_mapping(
            {
                "agent": {"name": "Alice", "voice": {"rules": "not a list"}},
                "user": {"name": "Jordan"},
            }
        )


def test_as_template_context_shape() -> None:
    p = Personae(
        agent=AgentPersona(name="Eve", pronouns="she/her", voice_rules=("a", "b")),
        user=UserPersona(name="Jordan", about=("note",)),
    )
    ctx = p.as_template_context()
    assert ctx["agent"]["name"] == "Eve"
    assert ctx["agent"]["pronouns"] == "she/her"
    assert ctx["agent"]["voice_rules"] == ["a", "b"]
    assert ctx["user"]["name"] == "Jordan"
    assert ctx["user"]["about"] == ["note"]


def test_system_persona_template_renders_with_personae() -> None:
    """The meta.system_persona template renders cleanly given a
    full Personae's context. Smoke-checks the template + loader
    integration end-to-end."""
    from prompts import load as load_prompt

    p = Personae(
        agent=AgentPersona(
            name="Eve",
            pronouns="she/her",
            tagline="terse assistant",
            voice_rules=("Be brief.", "No fluff."),
        ),
        user=UserPersona(name="Jordan", relationship="friend"),
    )
    out = load_prompt("meta.system_persona", **p.as_template_context())
    assert "Eve" in out
    assert "terse assistant" in out
    assert "Be brief." in out
    assert "Jordan" in out
    # Default Alice/operator placeholders must NOT leak through:
    assert "Alice" not in out
    assert "the operator" not in out


def test_safe_load_via_yaml_module_directly_smoke(tmp_path: pathlib.Path) -> None:
    """Sanity: yaml.safe_load on a string round-trips. Catches the
    case where pyyaml is unavailable in the test env (the recurring
    worker-Dockerfile trap from earlier plans)."""
    body = "agent:\n  name: Alice\nuser:\n  name: Friend\n"
    parsed = yaml.safe_load(body)
    assert parsed == {"agent": {"name": "Alice"}, "user": {"name": "Friend"}}


# ---------------------------------------------------------------------------
# agent.works_for


def _render(agent: dict, user: dict) -> str:
    from prompts import load as load_prompt

    personae = from_mapping({"agent": agent, "user": user})
    # What every instance is told the same way comes last; the tests here are about who.
    who, same = load_prompt("meta.system_persona", **personae.as_template_context()).split(_FOR_ALL)
    assert "a decision that is theirs, their hands" in same and same.rstrip().endswith("needs a yes first.")
    return who.rstrip("\n") + "\n"


_FOR_ALL = "Do things yourself instead of making people do them:\n"
_SAYS_WHO = "Each message from a person says who it is from, as far as that is known."
_JORDAN = {
    "name": "Jordan",
    "pronouns": "they/them",
    "relationship": "principal",
    "about": ["Software engineer."],
}


@pytest.mark.parametrize(
    ("names", "said"),
    [
        (["Jordan"], "Jordan"),
        (["Jordan", "Sam"], "Jordan and Sam"),
        (["Jordan", " Sam ", "Robin"], "Jordan, Sam and Robin"),
    ],
)
def test_works_for_names_everyone(names: list[str], said: str) -> None:
    assert _render({"name": "Eve", "works_for": names}, _JORDAN) == (
        "You are Eve.\n"
        f"You work for {said}. {_SAYS_WHO}\n"
        "About Jordan (they/them):\n"
        "- Software engineer.\n"
    )


def test_works_for_keeps_pronouns_without_about() -> None:
    out = _render(
        {"name": "Eve", "works_for": ["Jordan"]},
        {"name": "Jordan", "pronouns": "they/them"},
    )
    assert out == (
        f"You are Eve.\nYou work for Jordan. {_SAYS_WHO}\n"
        "About Jordan (they/them).\n"
    )


GOLDEN_FULL = (
    "You are Eve — terse.\n"
    "Pronouns: she/her.\n"
    "Named for someone.\n"
    "Calm.\n"
    "Voice:\n"
    "- Be brief.\n"
    "- No fluff.\n"
    "You are talking with Jordan — principal (they/them).\n"
    "About Jordan:\n"
    "- Software engineer.\n"
)
GOLDEN_MINIMAL = (
    "You are Eve.\n"
    "You are talking with Jordan.\n"
)


@pytest.mark.parametrize("unset", [{}, {"works_for": None}, {"works_for": []}])
def test_without_works_for_the_prompt_is_unchanged(unset: dict) -> None:
    """Byte for byte what installs without the field have always had."""
    full = {
        "name": "Eve",
        "pronouns": "she/her",
        "tagline": "terse",
        "lineage": "Named for someone.",
        "voice": {"summary": "Calm.", "rules": ["Be brief.", "No fluff."]},
    }
    assert _render({**full, **unset}, _JORDAN) == GOLDEN_FULL
    assert _render({"name": "Eve", **unset}, {"name": "Jordan"}) == GOLDEN_MINIMAL


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("Jordan", r"'agent\.works_for' must be a list of strings \(got str\)"),
        ({"a": "b"}, r"'agent\.works_for' must be a list of strings \(got dict\)"),
        (["Jordan", 3], r"agent\.works_for\[1\] must be a string \(got int\)"),
        (["Jordan", "  "], r"agent\.works_for\[1\] must be a non-empty string"),
    ],
)
def test_works_for_invalid(value: object, message: str) -> None:
    with pytest.raises(PersonaeError, match=message):
        from_mapping(
            {"agent": {"name": "Eve", "works_for": value}, "user": {"name": "Jordan"}}
        )


def test_works_for_reaches_the_eval_prompt(tmp_path: pathlib.Path) -> None:
    from eval.prompt import build_system_prompt

    path = _write(
        tmp_path, "agent: {name: Eve, works_for: [Jordan, Sam]}\nuser: {name: Jordan}\n"
    )
    assert build_system_prompt(personae_path=path).startswith(
        f"You are Eve.\nYou work for Jordan and Sam. {_SAYS_WHO}\n"
    )
