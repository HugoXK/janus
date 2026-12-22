"""Tests for the offline scheduled-workflow health check (#979)."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.check_workflow_health import (
    SCHEDULED_WORKFLOWS,
    check_workflow_health,
    format_text,
    main,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_workflow_health.py"
WORKFLOWS = ROOT / ".github" / "workflows"

NIGHTLY = ".github/workflows/nightly.yml"
SECURITY = ".github/workflows/security.yml"
WEEKLY = ".github/workflows/weekly-release.yml"
CI = ".github/workflows/ci.yml"


def _workflow(name: str, path: str, state: str = "active") -> dict[str, str]:
    return {"id": 1, "name": name, "path": path, "state": state}


def _payload(*workflows: dict[str, Any]) -> dict[str, Any]:
    return {"total_count": len(workflows), "workflows": list(workflows)}


def _run(args: tuple[str, ...] = (), *, stdin: str | None = None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )


def _scheduled_workflow_paths() -> set[str]:
    paths: set[str] = set()
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        # A schedule trigger is a key nested under the top-level `on:` mapping.
        if re.search(r"(?m)^  schedule:", text):
            paths.add(f".github/workflows/{path.name}")
    return paths


def test_scheduled_workflow_paths_match_the_checked_in_workflows() -> None:
    assert set(SCHEDULED_WORKFLOWS) == _scheduled_workflow_paths()


def test_all_active_workflows_pass() -> None:
    payload = _payload(
        _workflow("CI", CI),
        _workflow("Nightly", NIGHTLY),
        _workflow("Security", SECURITY),
        _workflow("weekly-release", WEEKLY),
    )
    result = check_workflow_health(payload)
    assert result.exit_code == 0
    assert result.ok is True
    assert result.disabled == ()
    assert result.errors == ()
    assert "ok:" in format_text(result)


def test_disabled_scheduled_workflow_is_exit_1_naming_name_and_path() -> None:
    result = check_workflow_health(
        _payload(_workflow("Nightly", NIGHTLY, "disabled_manually"))
    )
    assert result.exit_code == 1
    assert result.ok is False
    assert result.disabled == (("Nightly", NIGHTLY),)
    text = format_text(result)
    assert "Nightly" in text
    assert NIGHTLY in text


def test_multiple_disabled_scheduled_workflows_are_all_named() -> None:
    result = check_workflow_health(
        _payload(
            _workflow("weekly-release", WEEKLY, "disabled_manually"),
            _workflow("Security", SECURITY, "disabled_manually"),
        )
    )
    assert result.exit_code == 1
    assert result.disabled == (
        ("Security", SECURITY),
        ("weekly-release", WEEKLY),
    )
    text = format_text(result)
    for name, path in result.disabled:
        assert name in text
        assert path in text


def test_scheduled_workflow_in_another_state_does_not_fail() -> None:
    result = check_workflow_health(_payload(_workflow("Nightly", NIGHTLY, "active")))
    assert result.exit_code == 0
    assert result.disabled == ()


def test_non_scheduled_disabled_workflow_does_not_fail() -> None:
    payload = _payload(
        _workflow("CI", CI, "disabled_manually"),
        _workflow("Dependabot Updates", "dynamic/dependabot/dependabot-updates", "disabled_manually"),
    )
    result = check_workflow_health(payload)
    assert result.exit_code == 0
    assert result.ok is True
    assert result.disabled == ()


def test_empty_workflows_list_passes() -> None:
    result = check_workflow_health({"total_count": 0, "workflows": []})
    assert result.exit_code == 0
    assert result.ok is True
    assert result.disabled == ()


@pytest.mark.parametrize(
    "payload",
    [
        {"total_count": 0},
        {"workflows": {}},
        {"workflows": "nightly"},
        [],
        "not an object",
    ],
)
def test_invalid_payload_is_exit_2(payload: Any) -> None:
    result = check_workflow_health(payload)
    assert result.exit_code == 2
    assert result.ok is False
    assert result.errors
    assert "error:" in format_text(result)


@pytest.mark.parametrize(
    "workflow",
    [
        "not an object",
        {"name": "Nightly", "state": "active"},
        {"name": "Nightly", "path": NIGHTLY},
        {"path": NIGHTLY, "state": "active"},
        {"name": "Nightly", "path": NIGHTLY, "state": 1},
    ],
)
def test_malformed_workflow_entry_is_exit_2(workflow: Any) -> None:
    result = check_workflow_health({"workflows": [workflow]})
    assert result.exit_code == 2
    assert result.ok is False
    assert result.errors


def test_cli_all_active_reads_stdin() -> None:
    done = _run(
        stdin=json.dumps(_payload(_workflow("CI", CI), _workflow("Nightly", NIGHTLY)))
    )
    assert done.returncode == 0, done.stderr
    assert "ok:" in done.stdout


def test_cli_disabled_scheduled_workflow_is_exit_1_naming_it_via_stdin() -> None:
    done = _run(
        stdin=json.dumps(
            _payload(_workflow("Nightly", NIGHTLY, "disabled_manually"))
        )
    )
    assert done.returncode == 1
    assert "Nightly" in done.stdout
    assert NIGHTLY in done.stdout


def test_cli_non_scheduled_disabled_workflow_is_exit_0() -> None:
    done = _run(
        stdin=json.dumps(_payload(_workflow("CI", CI, "disabled_manually")))
    )
    assert done.returncode == 0, done.stderr


def test_cli_file_path_positional_argument(tmp_path: Path) -> None:
    path = tmp_path / "workflows.json"
    path.write_text(
        json.dumps(_payload(_workflow("Nightly", NIGHTLY, "disabled_manually"))),
        encoding="utf-8",
    )
    done = _run((str(path),))
    assert done.returncode == 1
    assert "Nightly" in done.stdout
    assert NIGHTLY in done.stdout


def test_cli_file_flag_argument(tmp_path: Path) -> None:
    path = tmp_path / "workflows.json"
    path.write_text(json.dumps(_payload(_workflow("Nightly", NIGHTLY))), encoding="utf-8")
    done = _run(("--file", str(path)))
    assert done.returncode == 0, done.stderr


def test_cli_both_file_arguments_is_exit_2(tmp_path: Path) -> None:
    path = tmp_path / "workflows.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    done = _run((str(path), "--file", str(path)))
    assert done.returncode == 2
    assert "error:" in done.stderr


def test_cli_invalid_json_is_exit_2() -> None:
    done = _run(stdin="{not json")
    assert done.returncode == 2
    assert "error:" in done.stderr


def test_cli_missing_workflows_key_is_exit_2() -> None:
    done = _run(stdin=json.dumps({"total_count": 0}))
    assert done.returncode == 2
    assert "error:" in done.stderr


def test_cli_unreadable_file_is_exit_2(tmp_path: Path) -> None:
    done = _run((str(tmp_path / "missing.json"),))
    assert done.returncode == 2
    assert "error:" in done.stderr


def test_main_returns_same_codes(monkeypatch, capsys) -> None:
    class Stdin:
        def __init__(self, text: str) -> None:
            self.text = text

        def read(self) -> str:
            return self.text

    monkeypatch.setattr(
        sys,
        "stdin",
        Stdin(json.dumps(_payload(_workflow("Nightly", NIGHTLY, "disabled_manually")))),
    )
    assert main([]) == 1
    captured = capsys.readouterr()
    assert "Nightly" in captured.out

    monkeypatch.setattr(sys, "stdin", Stdin("{not json"))
    assert main([]) == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err


def test_script_is_stdlib_only_and_makes_no_network_calls() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {"urllib", "http", "httpx", "requests", "socket", "subprocess"}
    assert not (imported & forbidden), imported & forbidden
    assert imported <= {
        "__future__",
        "argparse",
        "dataclasses",
        "json",
        "pathlib",
        "sys",
        "typing",
    }
