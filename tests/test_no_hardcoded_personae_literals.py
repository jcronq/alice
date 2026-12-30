"""Phase M of plan 05: AST literal walker forbids hardcoded
``"Alice"`` / ``"owner"`` outside an explicit allowlist.

The point: code paths the agent eventually sees (tool descriptions,
system prompts, recipient examples) must derive identity from
:mod:`core.config.personae` rather than baking in the
runtime's default. New offenses fail in CI before merge.

The walker is intentionally simple:

- ``ast.parse`` every ``.py`` under ``src/``.
- Walk every ``ast.Constant`` whose ``value`` is a string.
- Skip module / class / function docstrings (the first ``Expr``
  whose value is a string in those bodies — Python's documented
  docstring shape).
- Skip nodes inside an explicit ``ALLOWLIST_FILES`` set: files where
  the literal exists for a legitimate, audited reason (default
  fallback values, scaffold templates, etc.).

Comments aren't in the AST, so they don't trip the walker.
Identifiers + import names also don't appear as ``ast.Constant``
nodes — only string *literals* do.
"""

from __future__ import annotations

import ast
import pathlib

import pytest


SRC_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src"
FORBIDDEN = ("Alice", "owner", "Owner")


# Files where the literal is intentional + audited. Each entry is a
# repo-relative path under ``src/``. Keep this small + reviewed.
ALLOWLIST_FILES: frozenset[str] = frozenset(
    {
        # The placeholder personae is the source of the runtime default.
        "core/config/personae.py",
        # Speaking-quality eval harness hardcodes a fallback persona
        # for when the mind-scaffold personae.yml isn't on disk
        # (offline / test environments). The runtime path loads the
        # scaffold; this is the explicit "last resort" branch.
        "eval/prompt.py",
        # Rating UI's embedded HTML template uses "Alice" in the
        # page <title> and headline. The rating UI is offline-only
        # static markup, not part of the agent's prompt surface;
        # substituting from personae here adds no value because the
        # eval ships against the specific agent named in personae.yml
        # already.
        "eval/rating_ui.py",
        # The package-level prompt loader's stand-in personae — same
        # role, mirrored across packages so cold-imports stay clean.
        "prompts/__init__.py",
        # The closed room: "the owner" is the role in the record of people
        # (whose turn it is, who says yes), as against another home admin.
        # No name stands in for anybody's.
        *(f"alice_speaking/home_box/{n}.py" for n in ("gate", "harness", "rights", "steps", "whose")),
        # principals.load() takes 'owner' as the legacy default fallback;
        # personae overrides it when supplied (Phase L).
        "alice_speaking/domain/principals.py",
        # A2A AgentCard's agent_name kwarg default — the daemon overrides
        # it from personae in production, but the SDK-side default must
        # remain a literal string.
        "alice_speaking/transports/a2a.py",
        # Gmail transport's outbound Subject fallback ("Message from
        # Alice") when an inbound thread carries no subject. This is a
        # human-facing email header the recipient reads, not an agent
        # prompt surface — same rationale as rating_ui.py. send() has no
        # personae handle, so it's a genuine default fallback literal.
        "alice_speaking/transports/gmail.py",
        # Haiku-tier run-summary prompt template: names the agent
        # descriptively inside the system prompt ("the agent (named
        # Alice)…", "Write the summary in third person ('Alice did X')").
        # These are descriptive prose for the summariser model, not
        # config defaults — substituting from personae would hurt prompt
        # quality without changing behaviour.
        "viewer/run_summary.py",
        # Face-caption summariser system prompt — same shape as
        # viewer/run_summary.py: descriptive prose addressed to the
        # summariser model ("Summarize what Alice's thinking process
        # is currently working on…"). Verbatim per the driver spec;
        # the summary is rendered onto the alice-face LCD, not fed
        # back through personae substitution. Routes through the
        # alice-litellm proxy to ``qwen-local`` by default.
        "alice_speaking/infra/face_caption.py",
        # The privacy check: "owner" is one of the model's three answers to
        # "whose matter is it", and a word in notices. Names come from the
        # personae; the literals are the last resort. The eval uses invented
        # people and that same vocabulary.
        "alice_speaking/outbound_privacy/guard.py",
        "alice_speaking/outbound_privacy/judge.py",
        "alice_speaking/outbound_privacy/sources.py",
        "eval/outbound_privacy.py",
        # The record of the people: "owner" is a key of its file and a role in it,
        # and a word in what its tool prints. The person's name comes from the file.
        "core/people/edit.py",
        "core/people/from_lists.py",
        "core/people/record.py",
    }
)


def _python_files() -> list[pathlib.Path]:
    return sorted(p for p in SRC_ROOT.rglob("*.py") if "__pycache__" not in p.parts)


def _docstring_constants(tree: ast.AST) -> set[int]:
    """Collect ``id(node)`` for every Constant that is a docstring —
    Python's documented shape: the first statement in a Module /
    ClassDef / FunctionDef / AsyncFunctionDef body, where that
    statement is ``Expr(value=Constant(str))``."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            ids.add(id(first.value))
    return ids


def _violations_in(py_file: pathlib.Path) -> list[tuple[int, str]]:
    """Return ``(lineno, value)`` pairs for every offending literal in
    ``py_file`` (excluding docstrings)."""
    tree = ast.parse(py_file.read_text())
    docstring_ids = _docstring_constants(tree)
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant):
            continue
        if not isinstance(node.value, str):
            continue
        if id(node) in docstring_ids:
            continue
        if not any(token in node.value for token in FORBIDDEN):
            continue
        out.append((node.lineno, node.value))
    return out


@pytest.mark.parametrize(
    "py_file",
    _python_files(),
    ids=lambda p: p.relative_to(SRC_ROOT).as_posix(),
)
def test_no_hardcoded_personae_literals(py_file: pathlib.Path) -> None:
    rel = py_file.relative_to(SRC_ROOT).as_posix()
    if rel in ALLOWLIST_FILES:
        return
    violations = _violations_in(py_file)
    assert not violations, (
        f"{rel} contains hardcoded persona literals: "
        + ", ".join(f"line {ln}: {v!r}" for ln, v in violations[:5])
        + "\nUse core.config.personae instead, or extend the "
        "allowlist in tests/test_no_hardcoded_personae_literals.py "
        "if the literal is genuinely a default fallback."
    )


def test_allowlist_files_actually_exist() -> None:
    """Pin: every entry in ALLOWLIST_FILES corresponds to a real file
    under ``src/``. So a refactor that moves a file shows up here as a
    test failure rather than silently letting the allowlist rot."""
    for rel in ALLOWLIST_FILES:
        assert (SRC_ROOT / rel).is_file(), (
            f"allowlist entry {rel!r} doesn't resolve under src/; "
            "remove or update the allowlist."
        )
