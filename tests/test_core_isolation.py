"""Phase 3 of plan 08: dependency-direction CI guard.

``core/`` is the kernel: it depends on Python stdlib, the
Claude Agent SDK, and itself — nothing else. The day a sibling
package leaks in (the obvious risk: a ``KernelSpec`` field typed
as ``Personae`` from ``alice_speaking``), this test fails before
merge.

The check: walk every ``.py`` under ``src/core/``, AST-parse
the import statements, assert the top-level module of every import
is in the allow-list. Stdlib is computed via
``sys.stdlib_module_names`` (Python 3.10+). The allow-list adds
``core`` itself + ``claude_agent_sdk``.
"""

from __future__ import annotations

import ast
import pathlib
import sys

import pytest


# Python's built-in registry of stdlib top-level module names.
# Available since 3.10 — alice's runtime targets 3.11+ so this is
# safe.
_STDLIB = set(sys.stdlib_module_names)

ALLOWED_TOPLEVEL = _STDLIB | {
    "core",
    "claude_agent_sdk",
    # ``yaml`` (PyYAML) is a config-format dep, like the SDK is a
    # transport dep — third-party but foundational. Config loaders
    # (auth, personae, model) use it to parse YAML files in the mind.
    # Sibling packages still aren't allowed.
    "yaml",
    # ``httpx`` is the async HTTP transport already pulled in by
    # claude_agent_sdk; core.llm_client uses it to speak OpenAI-schema
    # endpoints (Qwen via llama.cpp, OpenAI, Together, …). No stdlib
    # equivalent for async HTTP.
    "httpx",
    # ``cryptography`` checks the signature under the owner's yes
    # (core.approvals). The standard library can't: it has no public-key
    # signatures, and a shared secret would let whoever checks also sign.
    "cryptography",
}


CORE_DIR = pathlib.Path(__file__).resolve().parents[1] / "src" / "core"


def _core_python_files() -> list[pathlib.Path]:
    return sorted(p for p in CORE_DIR.rglob("*.py") if "__pycache__" not in p.parts)


def _toplevel_imports(tree: ast.AST) -> list[str]:
    """Pull the top-level module name from every Import / ImportFrom
    in ``tree``. Relative imports (``from . import x``) report
    nothing — they're internal-to-package and that's the point of
    the test."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.append(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                # Relative import — stays inside core. Skip.
                continue
            if node.module is None:
                continue
            names.append(node.module.split(".", 1)[0])
    return names


@pytest.mark.parametrize(
    "py_file",
    _core_python_files(),
    ids=lambda p: p.relative_to(CORE_DIR.parent.parent).as_posix(),
)
def test_core_imports_only_sdk_stdlib_or_self(py_file: pathlib.Path):
    """Every import in ``core/`` must resolve to stdlib, the
    Claude Agent SDK, or another ``core`` module. Sibling
    packages (``alice_speaking``, ``alice_thinking``, ``kernels``,
    ``viewer``, ``watchers``, ``prompts``, ``indexer``, ``skills``,
    ``alice_forge``, ``metrics``, ``eval``) are forbidden — the
    dependency direction is one-way."""
    tree = ast.parse(py_file.read_text())
    for name in _toplevel_imports(tree):
        assert name in ALLOWED_TOPLEVEL, (
            f"{py_file.relative_to(CORE_DIR.parent.parent)} imports "
            f"{name!r} — core must depend only on stdlib, "
            f"claude_agent_sdk, or itself."
        )


def test_allow_list_contains_expected_anchors():
    """Pin a few names so a future Python that drops a stdlib
    module surfaces here rather than as a mysterious test failure
    on the parametrized rows."""
    for required in ("os", "json", "pathlib", "logging", "asyncio", "typing"):
        assert required in ALLOWED_TOPLEVEL, (
            f"stdlib {required!r} missing from allow-list — "
            f"sys.stdlib_module_names regression?"
        )
    assert "core" in ALLOWED_TOPLEVEL
    assert "claude_agent_sdk" in ALLOWED_TOPLEVEL
