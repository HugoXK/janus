from __future__ import annotations

from pathlib import Path

from scripts.generate_sbom import build_document

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_a_python_lockfile_switches_the_inventory_to_resolved_versions() -> None:
    document = build_document(
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "dsh-plugin" / "package-lock.json",
        REPO_ROOT / "uv.lock",
    )
    python = [
        component
        for component in document["components"]
        if component["purl"].startswith("pkg:pypi/")
    ]

    assert python, "the resolved inventory is empty"
    for component in python:
        sources = {
            prop["name"]: prop["value"] for prop in component["properties"]
        }
        assert sources["janus:version_source"] == "lockfile"
    # The root package is described by metadata.component, not as a dependency.
    assert all(component["name"] != "janus-market" for component in python)
    pydantic = next(component for component in python if component["name"] == "pydantic")
    assert pydantic["purl"] == f"pkg:pypi/pydantic@{pydantic['version']}"
    # A lockfile entry carries a resolved X.Y.Z version, not a constraint.
    assert not pydantic["version"].startswith((">", "<", "="))
