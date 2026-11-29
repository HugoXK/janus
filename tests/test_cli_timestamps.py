from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus import cli as cli_module
from janus.cli import _stamp_option, app

CLI_SOURCE = Path(inspect.getsourcefile(cli_module) or "")
NAIVE_ERROR = "must include a timezone offset"


@pytest.mark.parametrize(
    "command",
    [
        ["report", "ACME", "--as-of", "2026-01-02T00:00:00"],
        ["asof", "ACME", "2026-01-02T00:00:00"],
        ["snapshot", "ACME", "--as-of", "2026-01-02T00:00:00", "--out", "unused"],
        ["security", "resolve", "ACME", "--as-of", "2026-01-02T00:00:00"],
        ["universe", "members", "SP500", "--as-of", "2026-01-02T00:00:00"],
    ],
)
def test_naive_point_in_time_arguments_are_rejected(command: list[str]) -> None:
    result = CliRunner().invoke(app, command)

    output = " ".join(result.output.split())
    assert result.exit_code != 0, result.output
    assert NAIVE_ERROR in output
    assert "Traceback" not in output


def test_stamp_option_accepts_aware_timestamps() -> None:
    stamp = _stamp_option("2026-01-02T00:00:00+08:00")

    assert stamp.utcoffset() is not None
    assert stamp.hour == 0


def test_stamp_option_reports_the_option_it_came_from() -> None:
    with pytest.raises(Exception) as excinfo:
        _stamp_option("2026-01-02T00:00:00", "--when")

    assert "--when" in str(excinfo.value)


def _as_of_functions() -> list[str]:
    tree = ast.parse(CLI_SOURCE.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        declares = False
        for default in node.args.defaults + [item for item in node.args.kw_defaults if item]:
            if not isinstance(default, ast.Call):
                continue
            names = [arg.value for arg in default.args if isinstance(arg, ast.Constant)]
            if "--as-of" in names:
                declares = True
                break
        if declares:
            found.append(node.name)
    return found


def test_every_as_of_command_routes_through_the_shared_parser() -> None:
    names = _as_of_functions()
    assert names, "no --as-of command found; the AST probe itself is broken"

    tree = ast.parse(CLI_SOURCE.read_text(encoding="utf-8"))
    helpers = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in {"_stamp_option", "_as_of_option"}
    }
    assert "_stamp_option" in helpers

    parsers = {"_stamp_option", "_as_of_option"}
    store_calls = {"_open_store", "_service", "_scoped_authorizer", "load_settings"}

    for name in names:
        function = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        calls = [
            call
            for call in ast.walk(function)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        ]
        parse_lines = [call.lineno for call in calls if call.func.id in parsers]
        assert parse_lines, (
            f"{name} accepts --as-of but does not parse it through "
            "_stamp_option/_as_of_option, so it can silently coerce a naive timestamp"
        )
        store_lines = [call.lineno for call in calls if call.func.id in store_calls]
        if store_lines:
            assert min(parse_lines) < min(store_lines), (
                f"{name} parses --as-of after it opens the store, so a naive value "
                "surfaces as an unrelated error instead of the typed usage error"
            )


def test_timestamp_parsing_happens_in_one_place() -> None:
    source = CLI_SOURCE.read_text(encoding="utf-8")

    assert source.count("fromisoformat") == 1, (
        "timestamp parsing must stay in _stamp_option; a second call site is how the "
        "naive-coercion divergence came back before"
    )
    assert "replace(tzinfo=timezone.utc)" not in source
