"""Lockfile-backed Python inventory for the deterministic SBOM (#763).

The Python inventory has two modes:

* with ``--python-lock uv.lock`` every Python component comes from the resolved
  lockfile entry (``janus:version_source == "lockfile"`` and a versioned
  ``pkg:pypi/<name>@<version>`` purl), and the root package is described by
  ``metadata.component`` instead of being listed as a dependency;
* without the flag the generator keeps the declared constraints from
  ``pyproject.toml`` (``janus:version_source == "declared-constraint"``), the
  contract pinned by ``tests/test_sbom.py``.

Determinism is checked on bytes: two builds over the same tree must have the
same sha256, and mutating the lockfile must change it.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from scripts.generate_sbom import SbomError, build_document, render

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "generate_sbom.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"
NPM_LOCK = REPO_ROOT / "dsh-plugin" / "package-lock.json"
UV_LOCK = REPO_ROOT / "uv.lock"


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip("-").lower()


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )


def _digest(document: dict[str, Any]) -> str:
    return hashlib.sha256(render(document).encode("utf-8")).hexdigest()


def _props(component: dict[str, Any]) -> dict[str, str]:
    return {
        str(item["name"]): str(item["value"])
        for item in component.get("properties", [])
    }


def _python_components(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        component
        for component in document["components"]
        if str(component.get("purl", "")).startswith("pkg:pypi/")
    ]


def _lock_packages() -> list[dict[str, Any]]:
    data = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    packages = data.get("package")
    assert isinstance(packages, list), "uv.lock has no [[package]] array"
    return packages


def _expected_lock_components() -> list[tuple[str, str]]:
    expected: list[tuple[str, str]] = []
    for entry in _lock_packages():
        source = entry.get("source")
        if isinstance(source, dict) and "editable" in source:
            continue
        expected.append((_normalise(str(entry["name"])), str(entry["version"])))
    return sorted(expected)


def _declared_python_names() -> set[str]:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    requirements = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        requirements.extend(group)
    names: set[str] = set()
    for requirement in requirements:
        body = str(requirement).partition(";")[0].strip()
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", body)
        assert match is not None, f"unparsable requirement: {requirement!r}"
        names.add(_normalise(match.group(1)))
    return names


def test_two_builds_over_the_same_tree_have_identical_sha256() -> None:
    first = build_document(PYPROJECT, NPM_LOCK, UV_LOCK)
    second = build_document(PYPROJECT, NPM_LOCK, UV_LOCK)

    assert _digest(first) == _digest(second)
    assert render(first) == render(second)


def test_python_lockfile_switches_the_inventory_to_resolved_versions() -> None:
    document = build_document(PYPROJECT, NPM_LOCK, UV_LOCK)
    components = _python_components(document)
    names = [str(component["name"]) for component in components]

    assert components, "the resolved inventory is empty"
    # The root editable package is metadata.component, not a dependency.
    assert "janus-market" not in names
    assert sorted((str(c["name"]), str(c["version"])) for c in components) == (
        _expected_lock_components()
    )

    for component in components:
        props = _props(component)
        name = str(component["name"])
        version = str(component["version"])
        assert component["type"] == "library"
        assert props["janus:version_source"] == "lockfile"
        assert set(props) == {"janus:version_source"}
        assert component["purl"] == f"pkg:pypi/{name}@{version}"
        assert not version.startswith((">", "<", "="))

    pydantic = next(component for component in components if component["name"] == "pydantic")
    locked_pydantic = next(
        entry for entry in _lock_packages() if entry["name"] == "pydantic"
    )
    assert pydantic["version"] == locked_pydantic["version"]
    assert pydantic["purl"] == f"pkg:pypi/pydantic@{locked_pydantic['version']}"
    # A resolved version is X.Y.Z, never the pyproject constraint `>=2.7`.
    assert not pydantic["version"].startswith((">", "<", "="))


def test_without_the_flag_python_components_stay_on_declared_constraints() -> None:
    document = build_document(PYPROJECT, NPM_LOCK)
    components = _python_components(document)

    assert {str(component["name"]) for component in components} == _declared_python_names()
    for component in components:
        props = _props(component)
        assert props["janus:version_source"] == "declared-constraint"
        assert props["janus:dependency_group"] in {
            "runtime",
            "dev",
            "mcp",
            "data",
            "otel",
            "docs",
            "postgres",
            "evolution",
        }
        # The fallback keeps the constraint itself and a version-less purl.
        assert component["purl"] == f"pkg:pypi/{component['name']}"
        assert component["version"]


def test_cli_flag_selects_lockfile_versions_and_omitting_it_does_not() -> None:
    with_flag = _run("--python-lock", str(UV_LOCK))
    without_flag = _run()

    assert with_flag.returncode == 0, with_flag.stderr
    assert without_flag.returncode == 0, without_flag.stderr
    locked = json.loads(with_flag.stdout)
    declared = json.loads(without_flag.stdout)

    pydantic_locked = next(
        c for c in _python_components(locked) if c["name"] == "pydantic"
    )
    pydantic_declared = next(
        c for c in _python_components(declared) if c["name"] == "pydantic"
    )
    locked_version = next(
        entry["version"] for entry in _lock_packages() if entry["name"] == "pydantic"
    )
    assert _props(pydantic_locked)["janus:version_source"] == "lockfile"
    assert pydantic_locked["version"] == locked_version
    assert not pydantic_locked["version"].startswith((">", "<", "="))

    assert _props(pydantic_declared)["janus:version_source"] == "declared-constraint"
    assert pydantic_declared["version"].startswith(">=")
    assert pydantic_declared["purl"] == "pkg:pypi/pydantic"
    assert _digest(locked) != _digest(declared)


def test_mutated_lockfile_changes_the_sbom_digest(tmp_path: Path) -> None:
    original = build_document(PYPROJECT, NPM_LOCK, UV_LOCK)

    locked_version = next(
        entry["version"] for entry in _lock_packages() if entry["name"] == "pydantic"
    )
    mutated_text = UV_LOCK.read_text(encoding="utf-8").replace(
        f'name = "pydantic"\nversion = "{locked_version}"',
        'name = "pydantic"\nversion = "99.0.0"',
        1,
    )
    assert mutated_text != UV_LOCK.read_text(encoding="utf-8")
    mutated_path = tmp_path / "uv.lock"
    mutated_path.write_text(mutated_text, encoding="utf-8")

    mutated = build_document(PYPROJECT, NPM_LOCK, mutated_path)
    assert _digest(original) != _digest(mutated)
    mutated_pydantic = next(
        c for c in _python_components(mutated) if c["name"] == "pydantic"
    )
    assert mutated_pydantic["version"] == "99.0.0"
    assert mutated_pydantic["purl"] == "pkg:pypi/pydantic@99.0.0"


def test_missing_lockfile_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing.lock"
    with pytest.raises(SbomError, match="python lockfile not found"):
        build_document(PYPROJECT, NPM_LOCK, missing)

    result = _run("--python-lock", str(missing))
    assert result.returncode == 1
    assert "python lockfile not found" in result.stderr


def test_malformed_lockfile_fails_closed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.lock"
    broken.write_text("not = [valid toml\n", encoding="utf-8")
    with pytest.raises(SbomError, match="invalid TOML"):
        build_document(PYPROJECT, NPM_LOCK, broken)

    no_packages = tmp_path / "empty.lock"
    no_packages.write_text("version = 1\n", encoding="utf-8")
    with pytest.raises(SbomError, match="no 'package' array"):
        build_document(PYPROJECT, NPM_LOCK, no_packages)


def test_security_workflow_passes_the_lockfile_to_the_sbom_job() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "security.yml").read_text(
        encoding="utf-8"
    )
    calls = [
        line.strip()
        for line in workflow.splitlines()
        if "scripts/generate_sbom.py" in line
    ]
    assert calls, "security.yml no longer invokes the SBOM generator"
    assert any(
        "--python-lock uv.lock" in call and "--output sbom.json" in call for call in calls
    ), calls


def test_release_wiring_passes_the_lockfile_to_the_sbom_generator() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    calls = [
        line.strip()
        for line in workflow.splitlines()
        if "scripts/generate_sbom.py" in line
    ]
    assert calls, "release.yml no longer invokes the SBOM generator"
    assert any(
        "--python-lock uv.lock" in call and "--output dist/SBOM.json" in call
        for call in calls
    ), calls

    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    release = makefile.split("\nrelease:\n", 1)[1].split("\n\n", 1)[0]
    assert (
        "scripts/generate_sbom.py --python-lock uv.lock --output dist/SBOM.json"
        in release
    )
