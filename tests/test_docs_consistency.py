"""Guard: release-facing docs cannot drift from the code they describe.

The README, the MCP tool table, the security threat model, the portfolio page,
and the backlog all restate facts that live in code. A stale sentence is not a
cosmetic defect: it makes a shipped feature look planned and a planned control
look shipped. These checks turn each restated fact into a red suite instead of
a reader discovering the drift months later.

The checks are deliberately narrow. They assert the specific claims that have
already drifted once; they do not try to parse prose.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import typer

from janus.cli import app
from janus.config import Settings
from janus.data.registry import PROVIDER_KEYS, SOURCE_NAMES, SourceUnavailable, build_source
from janus.api_schema import openapi_document
from janus.server import PANEL_HINTS

REPO_ROOT = Path(__file__).resolve().parents[1]
README = REPO_ROOT / "README.md"
README_ZH = REPO_ROOT / "README.zh.md"
MCP = REPO_ROOT / "docs" / "MCP.md"
SERVER = REPO_ROOT / "core" / "janus" / "server.py"
SECURITY = REPO_ROOT / "docs" / "SECURITY-THREAT-MODEL.md"
PORTFOLIO = REPO_ROOT / "docs" / "PORTFOLIO.md"
BACKLOG = REPO_ROOT / "docs" / "BACKLOG.md"
RELEASE = REPO_ROOT / "docs" / "RELEASE.md"
TOOLS = REPO_ROOT / "core" / "janus" / "mcp" / "tools"

VERSION_LINE = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)
TOOL_ROW = re.compile(r"^\| `(janus_[a-z0-9_]+)` \|", re.MULTILINE)
ROADMAP_ITEM = re.compile(r"^- \[([ x])\] ", re.MULTILINE)
REGISTERED_TOOLS = re.compile(r"\b(\d+) tools are registered")
API_GET_ROW = re.compile(r"^\|\s*`GET\s+(/api/[^`\s]+)`\s*\|", re.MULTILINE)


def _version() -> str:
    match = VERSION_LINE.search((REPO_ROOT / "core" / "janus" / "__init__.py").read_text())
    assert match is not None, "core/janus/__init__.py has no __version__ line"
    return match.group(1)


def _tool_files() -> set[str]:
    return {path.stem for path in TOOLS.glob("janus_*.toml")}


def _is_parsed_path(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "path"
        and isinstance(node.value, ast.Name)
        and node.value.id == "parsed"
    )


def _registered_api_get_routes() -> set[str]:
    """``/api/*`` GET routes handled by ``JanusHandler._handle_get``.

    Reads the dispatch conditions from source instead of guessing from prose.
    The one prefix branch resolves its last segment against ``PANEL_HINTS``.
    """

    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    handler = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_handle_get"
    )
    routes: set[str] = set()
    for node in ast.walk(handler):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and len(test.comparators) == 1
            and isinstance(test.ops[0], ast.Eq)
            and _is_parsed_path(test.left)
            and isinstance(test.comparators[0], ast.Constant)
            and isinstance(test.comparators[0].value, str)
            and test.comparators[0].value.startswith("/api/")
        ):
            routes.add(test.comparators[0].value)
        elif (
            isinstance(test, ast.Call)
            and isinstance(test.func, ast.Attribute)
            and test.func.attr == "startswith"
            and _is_parsed_path(test.func.value)
            and len(test.args) == 1
            and isinstance(test.args[0], ast.Constant)
            and isinstance(test.args[0].value, str)
            and test.args[0].value.startswith("/api/")
        ):
            prefix = test.args[0].value
            assert prefix == "/api/panels/", (
                f"unrecognised /api prefix in server dispatch: {prefix!r}"
            )
            routes.update(f"{prefix}{panel}" for panel in PANEL_HINTS)
    return routes


def _registered_literal_get_routes() -> set[str]:
    """Every literal ``parsed.path == "..."`` GET route handled by the server.

    Covers public and authenticated routes alike (``/metrics`` included), minus
    the ``/openapi.json`` self-reference: that document is the contract itself,
    not one of its ``paths`` entries.
    """

    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    handler = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_handle_get"
    )
    routes: set[str] = set()
    for node in ast.walk(handler):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and len(test.comparators) == 1
            and isinstance(test.ops[0], ast.Eq)
            and _is_parsed_path(test.left)
            and isinstance(test.comparators[0], ast.Constant)
            and isinstance(test.comparators[0].value, str)
        ):
            route = test.comparators[0].value
            if route != "/openapi.json":
                routes.add(route)
    return routes


def _cli_surface() -> tuple[int, int]:
    """``(groups, top-level commands)`` as ``janus --help`` prints them."""

    command = typer.main.get_command(app)
    children = command.commands
    groups = sum(1 for child in children.values() if getattr(child, "commands", None))
    return groups, len(children) - groups


def _flattened(text: str) -> str:
    """Whitespace collapsed, so a wrapped sentence still matches."""

    return re.sub(r"\s+", " ", text)


def _roadmap_states(text: str, heading: str) -> list[str]:
    """Checkbox states in one roadmap section, in order."""

    section = text.split(heading, 1)[1]
    section = section.split("\n## ", 1)[0]
    return ROADMAP_ITEM.findall(section)


def test_readme_status_names_the_package_version() -> None:
    version = _version()
    english = README.read_text(encoding="utf-8")
    chinese = README_ZH.read_text(encoding="utf-8")

    assert f"`v{version}` research release" in english
    assert f"`v{version}` 研究版" in chinese
    assert "v0.1.0` scaffold" not in english
    assert "v0.1.0` 脚手架" not in chinese


def test_readme_and_chinese_readme_have_the_same_roadmap_states() -> None:
    english = _roadmap_states(README.read_text(encoding="utf-8"), "## Roadmap")
    chinese = _roadmap_states(README_ZH.read_text(encoding="utf-8"), "## 路线图")

    assert len(english) == len(chinese)
    assert english == chinese


def test_roadmap_marks_shipped_020_items() -> None:
    english = README.read_text(encoding="utf-8")
    for item in (
        "DSH UI wiring for market / sector / stock dashboards",
        "Forecast engine and scenario trees",
        "Counterfactual replay",
        "DSH UI wiring and cron",
        "V1.1: options / sentiment features",
        "V1.2: paper portfolio construction",
    ):
        assert f"- [x] {item}" in english, f"README roadmap does not mark shipped item: {item}"
        assert f"- [ ] {item}" not in english, f"README roadmap still promises shipped item: {item}"


def test_readme_toc_anchor_matches_the_shipped_heading() -> None:
    english = README.read_text(encoding="utf-8")

    assert "## What is shipped today" in english
    assert "- [What is shipped today](#what-is-shipped-today)" in english
    assert "What the scaffold proves today" not in english


def test_mcp_tool_table_matches_registered_tool_files() -> None:
    documented = set(TOOL_ROW.findall(MCP.read_text(encoding="utf-8")))
    registered = _tool_files()

    assert documented == registered, (
        "docs/MCP.md and core/janus/mcp/tools disagree: "
        f"documented-only={sorted(documented - registered)} "
        f"registered-only={sorted(registered - documented)}"
    )


def test_mcp_http_api_table_matches_registered_get_routes() -> None:
    documented = set(API_GET_ROW.findall(MCP.read_text(encoding="utf-8")))
    registered = _registered_api_get_routes()

    assert documented == registered, (
        "docs/MCP.md HTTP panel API table and core/janus/server.py disagree: "
        f"documented-only={sorted(documented - registered)} "
        f"registered-only={sorted(registered - documented)}"
    )


def test_openapi_document_lists_every_literal_get_route() -> None:
    registered = _registered_literal_get_routes()
    documented = set(openapi_document()["paths"])

    assert "/metrics" in registered
    assert registered <= documented, (
        "core/janus/server.py GET routes missing from openapi_document(): "
        f"{sorted(registered - documented)}"
    )


def test_security_doc_reports_the_registered_tool_count() -> None:
    match = REGISTERED_TOOLS.search(SECURITY.read_text(encoding="utf-8"))

    assert match is not None, "security threat model no longer states the tool count"
    assert int(match.group(1)) == len(_tool_files())


def test_portfolio_doc_names_the_shipped_budget_tool() -> None:
    text = PORTFOLIO.read_text(encoding="utf-8")

    assert "janus_portfolio_budget" in text
    assert "There is no MCP tool" not in text


def test_backlog_status_is_not_duplicated_or_deferred() -> None:
    text = BACKLOG.read_text(encoding="utf-8")

    assert text.count("**Current status") == 1
    assert "JAN-060, and JAN-061 are implemented" not in text
    assert "deferred to v0.2" not in text


def test_release_example_uses_the_current_version() -> None:
    version = _version()
    text = RELEASE.read_text(encoding="utf-8")

    assert f"--expect-tag v{version}" in text
    assert "--expect-tag v0.1.0" not in text


def test_readmes_state_the_registered_mcp_tool_count() -> None:
    tools = len(_tool_files())
    english = _flattened(README.read_text(encoding="utf-8"))
    chinese = README_ZH.read_text(encoding="utf-8")

    assert f"{tools}-tool MCP server" in english
    assert f"MCP server ({tools} tools)" in english
    assert f"{tools} 个工具的 MCP server" in chinese
    assert f"MCP server（{tools} 个工具）" in chinese


def test_readmes_state_the_cli_surface_counts() -> None:
    groups, commands = _cli_surface()

    assert f"{groups} command groups and {commands} top-level commands" in _flattened(
        README.read_text(encoding="utf-8")
    )
    assert f"{groups} 个命令组与 {commands} 个顶层命令" in _flattened(
        README_ZH.read_text(encoding="utf-8")
    )


def test_readmes_state_the_shipped_adapter_counts(tmp_path: Path) -> None:
    shipped = len(SOURCE_NAMES)
    credentialed = len(_required_credential_sources(Settings(home=tmp_path)))
    keyless = shipped - credentialed

    english = _flattened(README.read_text(encoding="utf-8"))
    assert f"{shipped} source adapters are in place" in english
    assert f"{shipped} adapters ship and are reachable" in english
    assert f"{credentialed} need a credential and {keyless} need none" in english
    # ``SEC_USER_AGENT`` is read but optional: a default User-Agent applies.
    assert "`SEC_USER_AGENT` (optional)" in english

    # Chinese prose does not use spaces, so drop them instead of collapsing.
    chinese = re.sub(r"\s+", "", README_ZH.read_text(encoding="utf-8"))
    assert f"{shipped}个数据源适配器已经就位" in chinese
    assert f"仓库交付{shipped}个适配器" in chinese
    assert f"其中{credentialed}个需要凭证，{keyless}个不需要" in chinese
    assert "`SEC_USER_AGENT`（可选）" in chinese


def _required_credential_sources(settings: Settings) -> set[str]:
    """Sources that refuse to build when no provider key is configured.

    ``PROVIDER_KEYS`` is not this set: ``sec_edgar`` reads ``SEC_USER_AGENT``
    through the optional path and falls back to a default User-Agent, so a
    credential is recommended there, not required. Probing ``build_source``
    with empty providers derives the split from the refusal the CLI would
    actually show an operator.
    """

    required: set[str] = set()
    for name in PROVIDER_KEYS:
        try:
            build_source(name, settings)
        except SourceUnavailable:
            required.add(name)
    return required


def test_shipped_today_tables_are_row_for_row_parallel() -> None:
    """Both shipped-today tables carry the same rows and one separator.

    A stray ``| --- | --- |`` after the last row renders as a visible dashes
    row and was missed by the heading/command guards, which do not look at
    table bodies.
    """

    delimiter = re.compile(r"^\|(?:\s*:?-{3,}:?\s*\|)+$")

    sections = (
        (README, "## What is shipped today"),
        (README_ZH, "## 今天已经交付什么"),
    )
    counts: dict[str, tuple[int, int]] = {}
    for path, heading in sections:
        section = path.read_text(encoding="utf-8").split(heading, 1)[1]
        section = section.split("\n## ", 1)[0]
        rows = [line for line in section.splitlines() if line.startswith("|")]
        delimiters = [line for line in rows if delimiter.match(line)]
        assert len(delimiters) == 1, (
            f"{path.name}: {len(delimiters)} delimiter rows in the shipped-today table"
        )
        counts[path.name] = (len(rows) - 1, len(delimiters))

    english, _ = counts["README.md"]
    chinese, _ = counts["README.zh.md"]
    assert english == chinese, (
        f"shipped-today row counts differ: README.md {english} vs README.zh.md {chinese}"
    )
