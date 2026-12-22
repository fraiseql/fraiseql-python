"""Declared floors for packages with published security advisories.

A `uv.lock` bump fixes *our* installs. It does nothing for a downstream resolver,
which reads `pyproject.toml` — so every advisory we close has to move the declared
floor too, or the next person to `pip install fraiseql` under their own constraints
can resolve straight back onto the vulnerable version.

The floors below are the Dependabot alerts open on `dev` at 1.23.12, cleared in 1.24.0.
Each entry names why the package is in the tree, because the exposure differs: a
core dependency of every install is not the same finding as an optional extra.
"""

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

# package -> (first patched version, why it is in the tree)
REQUIRED_FLOORS = {
    "sqlparse": ("0.6.0", "dev-only: used by scripts/, imported nowhere in src/"),
    "nltk": ("3.10.4", "optional: transitive through the llamaindex extra"),
    "cryptography": ("50.0.0", "core in practice: pulled in by pyjwt[crypto]"),
    "aiohttp": ("3.14.4", "optional: dev extra, and transitive via llama-index-core"),
    # Not a Dependabot alert — found by making the pip-audit CI gate authoritative,
    # which is the point of that change. `click.edit()` is a command injection, and
    # FraiseQL's CLI never calls it; the floor moves because the package is core.
    "click": ("8.3.3", "core: the CLI's argument parser"),
    # Also found by the pip-audit gate (GHSA-x8wg-4xgc-vr54): a path traversal in
    # `DirectoryPromptRegistry.set()`, which llama-index-core does not use; the floor
    # moves because the extra declares the package.
    "banks": ("2.4.5", "optional: declared by the llamaindex extra"),
    # The pip-audit gate on 1.31.0 (2026-10-26).
    "pillow": ("13.0.0", "optional: declared by the llamaindex extra"),
    "opentelemetry-api": ("1.45.1", "optional: declared by the tracing and all extras"),
    "black": ("26.10.1", "dev-only: the dev extra"),
    "filelock": ("4.2.1", "dev-only: the dev extra, and transitive via tox and virtualenv"),
    # The pip-audit gate on 1.31.1 (2026-11-05).
    "pypdf": ("6.21.4", "optional: declared by the llamaindex extra"),
    # The pip-audit gate on 1.32.0 (2026-12-22): no orjson release fixes its
    # advisories; these are the first versions that depend on meteorjson instead.
    "langsmith": ("0.16.11", "optional: declared by the langchain extra"),
    "langgraph-sdk": ("0.4.16", "optional: declared by the langchain extra, via langgraph"),
}


@pytest.fixture(scope="module")
def pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text())


def _declarations(pyproject: dict, package: str) -> list[tuple[str, Requirement]]:
    """Every place *package* is declared, as (location, requirement)."""
    found: list[tuple[str, Requirement]] = []

    def scan(location: str, requirements: list[str]) -> None:
        for raw in requirements:
            req = Requirement(raw)
            if req.name.lower() == package:
                found.append((location, req))

    project = pyproject["project"]
    scan("project.dependencies", project.get("dependencies", []))
    for extra, requirements in project.get("optional-dependencies", {}).items():
        scan(f"project.optional-dependencies.{extra}", requirements)
    for group, requirements in pyproject.get("dependency-groups", {}).items():
        scan(f"dependency-groups.{group}", requirements)
    return found


def _floor(specifier: SpecifierSet) -> Version | None:
    """The lowest version the specifier admits, as declared by its `>=` / `==` bound."""
    lower = [Version(s.version) for s in specifier if s.operator in (">=", "==")]
    return max(lower) if lower else None


@pytest.mark.parametrize(("package", "fixed", "why"), [(p, *v) for p, v in REQUIRED_FLOORS.items()])
def test_every_declaration_is_at_or_above_the_fixed_version(
    pyproject: dict, package: str, fixed: str, why: str
) -> None:
    declarations = _declarations(pyproject, package)
    assert declarations, f"{package} is no longer declared anywhere ({why})"

    for location, req in declarations:
        floor = _floor(req.specifier)
        assert floor is not None, f"{location}: {req} has no lower bound ({why})"
        assert floor >= Version(fixed), (
            f"{location}: {req} admits a version below the fixed {fixed} ({why})"
        )


def test_sqlparse_is_not_a_runtime_dependency(pyproject: dict) -> None:
    """It is imported nowhere in ``src/`` — only by ``scripts/validate_code_examples.py``,
    which already degrades gracefully when it is absent.

    Declaring it under ``project.dependencies`` put four advisories in the runtime
    surface of every install for a script-only tool. It is now declared only in the
    ``dev`` dependency group, and nothing in the runtime dependencies or the extras
    pulls it in (``fraiseql-confiture``, the ``migrate`` extra, no longer does).
    """
    runtime = [name for name, _ in _declarations(pyproject, "sqlparse")]
    assert "project.dependencies" not in runtime


def test_cryptography_floor_is_declared_on_the_default_install(pyproject: dict) -> None:
    """``pyjwt[crypto]`` is a core dependency, so cryptography is installed by default.

    The advisory (a Bleichenbacher oracle in PKCS#7 ``EnvelopedData`` decryption) is
    not code FraiseQL calls, but the package is in every install's tree and the
    ``kms`` extras are the only place a floor was declared. An extras-only floor
    leaves a default install free to resolve a vulnerable version.
    """
    runtime = [name for name, _ in _declarations(pyproject, "cryptography")]
    assert "project.dependencies" in runtime


def test_graphql_core_excludes_the_release_that_leaks_aborted_validations(pyproject: dict) -> None:
    """GHSA-mpqx-q82w-9x46: graphql-core 3.3.0 keeps every validation aborted by
    ``max_errors`` alive through a shared exception's traceback, so any client can
    exhaust memory with small invalid documents. 3.2 creates a new error each time
    and is not affected, so the 3.2 line stays allowed and only 3.3.0 is excluded.
    """
    declarations = _declarations(pyproject, "graphql-core")
    assert declarations, "graphql-core is no longer declared"

    for location, req in declarations:
        assert not req.specifier.contains("3.3.0"), f"{location}: {req} admits 3.3.0"
        assert req.specifier.contains("3.3.1"), f"{location}: {req} rejects the fix"
