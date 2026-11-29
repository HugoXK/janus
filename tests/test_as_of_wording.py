"""The as-of read path says one thing: published at or before ``as_of``.

A description string a client parses is a contract, not prose, so the wording is
asserted rather than only edited. See `#217`.
"""

from __future__ import annotations

import ast
from pathlib import Path

from janus.api_schema import openapi_document

REPO = Path(__file__).resolve().parents[1]
PHRASE = "published at or before"


def test_openapi_as_of_summary_states_the_clock() -> None:
    summary = openapi_document()["paths"]["/api/as_of"]["get"]["summary"]

    assert PHRASE in summary
    assert "knowable" not in summary


def test_mcp_tool_description_states_the_clock() -> None:
    tree = ast.parse((REPO / "core/janus/mcp/server.py").read_text(encoding="utf-8"))
    docstrings = [
        ast.get_docstring(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "janus_as_of_query"
    ]

    assert docstrings, "janus_as_of_query is no longer defined in build_server()"
    assert PHRASE in (docstrings[0] or "")
    assert "knowable" not in (docstrings[0] or "")


def test_no_knowable_wording_left_in_docs_or_code() -> None:
    offenders = [
        f"{path.relative_to(REPO)}:{number}"
        for path in sorted(REPO.joinpath("core").rglob("*.py"))
        + sorted(REPO.joinpath("docs").rglob("*.md"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "knowable" in line
    ]

    assert offenders == []
