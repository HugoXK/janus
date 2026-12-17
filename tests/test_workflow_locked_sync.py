"""Guard: workflow installs come from the lockfile, never the live index (#881).

Every install in this repository is supposed to respect ``uv.lock``. Two jobs
did not: the nightly fuzz job ran ``uv sync --extra dev`` and the weekly-release
``plan`` job ran ``python -m pip install -e ".[dev]"`` before gating a release,
so a morning's resolver state or an unreviewed third-party release could decide
whether the fuzz sweep or the release gate was green.

Workflow files are read as text: the question is which command each job runs,
not how YAML parses. Both ``*.yml`` and ``*.yaml`` are read because GitHub
Actions runs either extension. Findings name the file and the line.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

UV_SYNC = re.compile(r"\buv\s+sync\b")
PIP_INSTALL = re.compile(r"\bpip3?\s+install\b(?P<args>[^&|;\n]*)")
EDITABLE_TARGET = re.compile(
    r"(?:^|\s)(?:-e|--editable)(?:\s+|=)(?P<target>['\"]?[^\s'\"]+)"
)
COMMAND_SEPARATOR = re.compile(r"&&|\|\||;")


def _workflow_files(directory: Path = WORKFLOWS) -> list[Path]:
    return sorted({*directory.glob("*.yml"), *directory.glob("*.yaml")})


def _is_project_target(target: str) -> bool:
    cleaned = target.strip("'\"")
    return cleaned == "." or cleaned.startswith("./") or cleaned.startswith(".[")


def _problems(directory: Path = WORKFLOWS) -> list[str]:
    """Every unlocked sync or editable project install, with file:line."""

    found: list[str] = []
    for path in _workflow_files(directory):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            for segment in COMMAND_SEPARATOR.split(line):
                if UV_SYNC.search(segment) and "--locked" not in segment:
                    found.append(
                        f"{path}:{lineno}: uv sync without --locked: {line.strip()}"
                    )
                for match in PIP_INSTALL.finditer(segment):
                    editable = EDITABLE_TARGET.search(match.group("args"))
                    if editable and _is_project_target(editable.group("target")):
                        found.append(
                            f"{path}:{lineno}: pip install -e against the project: "
                            f"{line.strip()}"
                        )
    return found


def test_live_workflows_have_no_unlocked_sync_or_editable_project_install() -> None:
    assert _problems() == []


def test_nightly_syncs_the_lockfile_everywhere() -> None:
    lines = [
        line
        for line in (WORKFLOWS / "nightly.yml").read_text(encoding="utf-8").splitlines()
        if "uv sync" in line
    ]
    assert lines, "nightly.yml no longer runs uv sync"
    assert all("--locked" in line for line in lines), lines


def test_weekly_release_plan_preflight_runs_from_the_lockfile() -> None:
    text = (WORKFLOWS / "weekly-release.yml").read_text(encoding="utf-8")
    assert "pip install" not in text
    for command in (
        "uv sync --locked --extra dev",
        "uv run ruff check .",
        "uv run pytest -q",
        "uv run python tests/test_weekly_release.py",
    ):
        assert command in text, command
    assert "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2" in text


@pytest.mark.parametrize("command", ["uv sync", "uv sync --extra dev"])
def test_an_unlocked_sync_in_a_workflow_copy_names_file_and_line(
    tmp_path: Path, command: str
) -> None:
    path = tmp_path / "extra.yml"
    path.write_text(
        "name: extra\n"
        "on: workflow_dispatch\n"
        "jobs:\n"
        "  demo:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - run: {command}\n",
        encoding="utf-8",
    )

    problems = _problems(tmp_path)
    assert len(problems) == 1, problems
    assert f"{path}:7" in problems[0], problems[0]
    assert "uv sync without --locked" in problems[0]


def test_an_unlocked_sync_is_caught_in_a_yaml_copy(tmp_path: Path) -> None:
    path = tmp_path / "extra.yaml"
    path.write_text("steps:\n  - run: echo ok && uv sync --extra dev\n", encoding="utf-8")

    problems = _problems(tmp_path)
    assert len(problems) == 1, problems
    assert f"{path}:2" in problems[0], problems[0]


def test_an_editable_project_pip_install_names_file_and_line(tmp_path: Path) -> None:
    path = tmp_path / "plan.yml"
    path.write_text(
        "name: plan\n"
        "on: workflow_dispatch\n"
        "jobs:\n"
        "  plan:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        '      - run: python -m pip install -e ".[dev]"\n',
        encoding="utf-8",
    )

    problems = _problems(tmp_path)
    assert len(problems) == 1, problems
    assert f"{path}:7" in problems[0], problems[0]
    assert "pip install -e against the project" in problems[0]


def test_non_project_pip_installs_are_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "wheels.yml"
    path.write_text(
        "steps:\n"
        "  - run: .venv-smoke/bin/pip install dist/*.whl\n"
        '  - run: uv pip install "mcp<2"\n'
        "  - run: pip install -e /tmp/other-project\n",
        encoding="utf-8",
    )

    assert _problems(tmp_path) == []
