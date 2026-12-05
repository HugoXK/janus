from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

from janus.mcp import registry
from janus.mcp.registry import (
    AS_OF_CONTRACTS,
    SCOPES,
    ToolSpec,
    diff_tool_sets,
    load_registry,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen_mcp_registry.py"
SERVER = ROOT / "core" / "janus" / "mcp" / "server.py"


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


def _wrapper_signatures() -> dict[str, set[str]]:
    """The real ``janus_*`` wrapper parameters, read from server.py's AST (#511)."""

    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    signatures: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("janus_"):
            arguments = node.args
            signatures[node.name] = {
                argument.arg
                for argument in (
                    *arguments.posonlyargs,
                    *arguments.args,
                    *arguments.kwonlyargs,
                )
            }
    return signatures


def _temporal_mismatches(
    specs: list[ToolSpec] | tuple[ToolSpec, ...], signatures: dict[str, set[str]]
) -> list[str]:
    """Name every declaration the wrapper cannot honour (#511 AC3)."""

    problems = []
    for tool in specs:
        accepts = "as_of" in signatures.get(tool.name, set())
        if tool.as_of in {"required", "optional"} and not accepts:
            problems.append(
                f"{tool.name}: declares as_of={tool.as_of} but the wrapper takes no as_of"
            )
        if tool.as_of == "none" and accepts:
            problems.append(
                f"{tool.name}: declares as_of=none but the wrapper takes as_of"
            )
    return problems


def test_registry_is_one_valid_file_per_tool() -> None:
    registry = load_registry()
    names = registry.names
    assert len(names) == len(set(names)) > 0
    assert all(name.startswith("janus_") for name in names)
    assert set(registry.scopes.values()) <= SCOPES
    assert {tool.as_of for tool in registry.tools} <= AS_OF_CONTRACTS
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


def test_generator_check_names_the_docs_file_when_as_of_drifts(tmp_path: Path) -> None:
    """AC5: the temporal column is generated, so a hand edit of it is drift too."""

    stale = tmp_path / "MCP.md"
    shutil.copy(ROOT / "docs" / "MCP.md", stale)
    assert _run("--write", "--docs", str(stale)).returncode == 0
    text = stale.read_text(encoding="utf-8")
    drifted = text.replace(
        "| `janus_version` | none:", "| `janus_version` | required:", 1
    )
    assert drifted != text
    stale.write_text(drifted, encoding="utf-8")
    result = _run("--check", "--docs", str(stale))
    assert result.returncode == 1
    assert str(stale) in result.stderr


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
        'name = "janus_beta"\nscope = "read"\ndescription = "x"\norder = 0\n'
        'as_of = "required"\n',
        encoding="utf-8",
    )
    from janus.mcp import registry

    with pytest.raises(registry.RegistryError, match="must match the file name"):
        registry._parse("janus_alpha.toml", (directory / "janus_alpha.toml").read_bytes())


_BASE = (
    'name = "janus_alpha"\n'
    'scope = "read"\n'
    'description = "x"\n'
    'order = 0\n'
)


def _parse_toml(tmp_path: Path, declaration: str) -> ToolSpec:
    path = tmp_path / "janus_alpha.toml"
    path.write_text(_BASE + declaration, encoding="utf-8")
    return registry._parse(path.name, path.read_bytes())


@pytest.mark.parametrize(
    ("declaration", "contract", "note"),
    [
        ('as_of = "required"\n', "required", ""),
        ('as_of = "optional"\n', "optional", ""),
        ('as_of = "none"\nas_of_note = "reads no store"\n', "none", "reads no store"),
    ],
)
def test_temporal_contract_is_declared_and_readable(
    tmp_path: Path, declaration: str, contract: str, note: str
) -> None:
    spec = _parse_toml(tmp_path, declaration)
    assert spec.as_of == contract
    assert spec.as_of_note == note


def test_missing_temporal_contract_is_refused_by_file_name(tmp_path: Path) -> None:
    with pytest.raises(registry.RegistryError, match="janus_alpha\\.toml.*as_of"):
        _parse_toml(tmp_path, "")


def test_unknown_temporal_contract_is_refused_by_file_and_value(tmp_path: Path) -> None:
    with pytest.raises(registry.RegistryError, match="janus_alpha\\.toml.*sometimes"):
        _parse_toml(tmp_path, 'as_of = "sometimes"\n')


@pytest.mark.parametrize(
    "declaration",
    ['as_of = "none"\n', 'as_of = "none"\nas_of_note = "   "\n'],
)
def test_none_without_a_reason_is_refused(tmp_path: Path, declaration: str) -> None:
    with pytest.raises(registry.RegistryError, match="janus_alpha\\.toml.*as_of_note"):
        _parse_toml(tmp_path, declaration)


def test_reason_on_a_timed_tool_is_refused(tmp_path: Path) -> None:
    with pytest.raises(registry.RegistryError, match="janus_alpha\\.toml.*as_of_note"):
        _parse_toml(tmp_path, 'as_of = "required"\nas_of_note = "stale"\n')


def test_every_temporal_declaration_matches_its_wrapper() -> None:
    registry_tools = load_registry()
    signatures = _wrapper_signatures()
    assert set(signatures) == set(registry_tools.names)
    assert _temporal_mismatches(registry_tools.tools, signatures) == []


def test_a_planted_declaration_without_a_wrapper_parameter_is_named() -> None:
    planted = ToolSpec(
        name="janus_fixture",
        scope="read",
        description="fixture",
        order=0,
        as_of="required",
    )
    problems = _temporal_mismatches([planted], {"janus_fixture": {"entity_id"}})
    assert problems == [
        "janus_fixture: declares as_of=required but the wrapper takes no as_of"
    ]
