from __future__ import annotations

import os
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

from janus.mcp.registry import SCOPES, diff_tool_sets, load_registry

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen_mcp_registry.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "core")}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_registry_is_one_valid_file_per_tool() -> None:
    registry = load_registry()
    names = registry.names
    assert len(names) == len(set(names)) > 0
    assert all(name.startswith("janus_") for name in names)
    assert set(registry.scopes.values()) <= SCOPES
    orders = [tool.order for tool in registry.tools]
    assert orders == sorted(orders)
    files = resources.files("janus.mcp").joinpath("tools")
    on_disk = {entry.name for entry in files.iterdir() if entry.name.endswith(".toml")}
    assert on_disk == {f"{name}.toml" for name in names}


def test_generator_check_passes_on_the_clean_tree() -> None:
    result = _run("--check")
    assert result.returncode == 0, result.stderr


def test_generator_check_names_the_docs_file_when_it_drifts(tmp_path: Path) -> None:
    stale = tmp_path / "MCP.md"
    shutil.copy(ROOT / "docs" / "MCP.md", stale)
    assert _run("--write", "--docs", str(stale)).returncode == 0
    stale.write_text(
        stale.read_text(encoding="utf-8").replace(
            "Empirical 10/50/90 return quantiles", "hand-edited purpose", 1
        ),
        encoding="utf-8",
    )
    result = _run("--check", "--docs", str(stale))
    assert result.returncode == 1
    assert str(stale) in result.stderr
    assert "--write" in result.stderr


def test_generator_check_fails_when_an_as_of_cell_drifts(tmp_path: Path) -> None:
    """The temporal column is generated too: a hand edit on one cell is drift."""

    stale = tmp_path / "MCP.md"
    shutil.copy(ROOT / "docs" / "MCP.md", stale)
    assert _run("--write", "--docs", str(stale)).returncode == 0
    text = stale.read_text(encoding="utf-8")
    assert "| `janus_version` | `none` |" in text
    stale.write_text(
        text.replace("| `janus_version` | `none` |", "| `janus_version` | `required` |", 1),
        encoding="utf-8",
    )
    result = _run("--check", "--docs", str(stale))
    assert result.returncode == 1
    assert str(stale) in result.stderr
    assert "--write" in result.stderr


def test_generator_rejects_a_document_without_markers(tmp_path: Path) -> None:
    missing = tmp_path / "MCP.md"
    missing.write_text("# MCP surface\n\nNo markers here.\n", encoding="utf-8")
    result = _run("--check", "--docs", str(missing))
    assert result.returncode == 2
    assert str(missing) in result.stderr


def test_drift_message_names_the_offending_tool() -> None:
    assert diff_tool_sets({"janus_alpha"}, {"janus_beta"}) == (
        "missing tool(s): janus_alpha; extra tool(s): janus_beta"
    )
    assert diff_tool_sets({"janus_alpha"}, {"janus_alpha", "janus_beta"}) == (
        "extra tool(s): janus_beta"
    )
    assert "missing read tool(s): janus_gamma" == diff_tool_sets(
        {"janus_gamma"}, set(), kind="read tool"
    )
    assert diff_tool_sets({"janus_alpha"}, {"janus_alpha"}) == ""


def test_registry_rejects_a_file_whose_name_does_not_match(tmp_path: Path) -> None:
    directory = tmp_path / "tools"
    directory.mkdir()
    (directory / "janus_alpha.toml").write_text(
        'name = "janus_beta"\nscope = "read"\nas_of = "required"\n'
        'description = "x"\norder = 0\n',
        encoding="utf-8",
    )
    from janus.mcp import registry

    with pytest.raises(registry.RegistryError, match="must match the file name"):
        registry._parse("janus_alpha.toml", (directory / "janus_alpha.toml").read_bytes())
