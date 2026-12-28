"""Execute nightly.yml's job steps and pin their commands and failure propagation.

#1081: nothing executed the shell steps of the nightly `demo`, `benchmark` and
`fuzz` jobs, so dropping `--locked`, narrowing a pytest selection, replacing
`make fuzz` or ignoring a failed step would have gone unnoticed. Each job's
`run:` steps run in workflow order through fake `uv` and `make` shims on PATH
that record argv, cwd and relevant env and can fail at a chosen step.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/nightly.yml"
BASH = shutil.which("bash")
REQUIRES_BASH = pytest.mark.skipif(BASH is None, reason="requires bash")

NIGHTLY_JOBS = ("demo", "benchmark", "fuzz")
NIGHTLY_COMMANDS = {
    "demo": ("uv sync --locked --extra dev", "uv run pytest -q", "uv run janus demo"),
    "benchmark": ("uv sync --locked --extra dev", "uv run pytest -m benchmark -q"),
    "fuzz": ("uv sync --locked --extra dev", "make fuzz"),
}
JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):$", re.MULTILINE)
RUN_STEP = re.compile(r"(?m)^      - run:[ \t]*(.+?)[ \t]*$")
CONTINUE_ON_ERROR = re.compile(r"(?m)^[ \t]*continue-on-error:[ \t]*(.*)$")

SHIM = """\
#!/usr/bin/env bash
set -eu
tool=$(basename "$0")
{
  printf '%s\\t%s\\t%s\\t%s\\t%s' "$tool" "$PWD" "${GITHUB_ACTIONS-}" "${CI-}" "${RUNNER_OS-}"
  for arg in "$@"; do printf '\\t%s' "$arg"; done
  printf '\\n'
} >> "$FAKE_NIGHTLY_LOG"
if [ -n "${FAKE_NIGHTLY_COUNT_FILE:-}" ]; then
  f=$FAKE_NIGHTLY_COUNT_FILE
  n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 ))
  printf '%s\\n' "$n" > "$f"
  if [ "$n" = "${FAKE_NIGHTLY_FAIL_INDEX:-}" ]; then exit "${FAKE_NIGHTLY_FAIL_EXIT:-7}"; fi
fi
"""


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _job_blocks(workflow: str) -> dict[str, str]:
    body = workflow.split("\njobs:\n", 1)[1]
    headers = list(JOB_HEADER.finditer(body))
    ends = [header.start() for header in headers[1:]] + [len(body)]
    return {h.group(1): body[h.end() : end] for h, end in zip(headers, ends)}


def _run_commands(block: str) -> list[str]:
    return [m.group(1).split(" #", 1)[0].strip() for m in RUN_STEP.finditer(block)]


def _nightly_run_problems(workflow: str) -> list[str]:
    if "\njobs:\n" not in workflow:
        return ["jobs: missing jobs block"]
    blocks = _job_blocks(workflow)
    problems: list[str] = []
    if list(blocks) != list(NIGHTLY_JOBS):
        problems.append(f"jobs expected {list(NIGHTLY_JOBS)}, got {list(blocks)}")
    for job, expected in NIGHTLY_COMMANDS.items():
        block = blocks.get(job)
        got = _run_commands(block) if block is not None else []
        if got != list(expected):
            problems.append(f"{job}: runs expected {list(expected)}, got {got}")
        for match in CONTINUE_ON_ERROR.finditer(block or ""):
            value = match.group(1).split(" #", 1)[0].strip().strip("'\"")
            if value != "false":
                problems.append(f"{job}: continue-on-error: {value or '<empty>'} (failed steps must fail the job)")
    return problems


def _rows(log: Path) -> list[tuple[str, tuple[str, ...], str, tuple[str, ...]]]:
    if not log.exists():
        return []
    rows = []
    for line in log.read_text(encoding="utf-8").splitlines():
        f = line.split("\t")
        rows.append((f[0], tuple(f[5:]), f[1], tuple(f[2:5])))
    return rows


def _run_job(tmp_path: Path, job: str, commands: list[str], *, fail_index: int | None = None, fail_exit: int = 7):
    bin_dir = tmp_path / "bin"
    for name in ("uv", "make"):
        shim = bin_dir / name
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(SHIM, encoding="utf-8")
        shim.chmod(0o755)
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    log, counter = tmp_path / f"{job}.log", tmp_path / f"{job}.count"
    for fresh in (log, counter):
        fresh.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_ACTIONS": "true",
        "CI": "true",
        "RUNNER_OS": "Linux",
        "FAKE_NIGHTLY_LOG": str(log),
        "FAKE_NIGHTLY_COUNT_FILE": str(counter),
    }
    if fail_index is not None:
        env["FAKE_NIGHTLY_FAIL_INDEX"] = str(fail_index)
        env["FAKE_NIGHTLY_FAIL_EXIT"] = str(fail_exit)
    rc = 0
    for command in commands:
        completed = subprocess.run(
            [BASH, "-c", command], cwd=cwd, env=env, capture_output=True, text=True
        )
        rc = completed.returncode
        if rc != 0:
            break
    return rc, _rows(log), cwd


def _expected(commands: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    return [(c.split()[0], tuple(c.split()[1:])) for c in commands]


@REQUIRES_BASH
@pytest.mark.parametrize("job", NIGHTLY_JOBS)
def test_nightly_job_runs_exact_commands_in_order_at_the_repo_root(tmp_path: Path, job: str) -> None:
    commands = _run_commands(_job_blocks(_workflow())[job])
    assert tuple(commands) == NIGHTLY_COMMANDS[job]
    rc, rows, cwd = _run_job(tmp_path, job, commands)
    assert rc == 0
    assert [(r[0], r[1]) for r in rows] == _expected(commands)
    assert all(Path(r[2]).resolve() == cwd.resolve() and r[3] == ("true", "true", "Linux") for r in rows)
    rc2, rows2, _cwd = _run_job(tmp_path, job, commands)
    assert rc2 == 0 and rows2 == rows  # each run starts from a clean shim log


@REQUIRES_BASH
@pytest.mark.parametrize(("job", "failed_index"), [(j, i) for j in NIGHTLY_JOBS for i in range(len(NIGHTLY_COMMANDS[j]))])
def test_a_failed_nightly_step_fails_the_job_and_stops_later_steps(tmp_path: Path, job: str, failed_index: int) -> None:
    commands = _run_commands(_job_blocks(_workflow())[job])
    rc, rows, _cwd = _run_job(tmp_path, job, commands, fail_index=failed_index + 1, fail_exit=9)
    assert rc == 9
    assert [(r[0], r[1]) for r in rows] == _expected(commands[: failed_index + 1])


NIGHTLY_RUN_MUTATIONS = [
    pytest.param(" --locked", "", "demo", "uv sync --extra dev", id="drop-locked"),
    pytest.param(" --extra dev", "", "demo", "uv sync --locked", id="drop-extra-dev"),
    pytest.param("uv run pytest -q", "uv run pytest tests/test_x.py -q", "demo", "tests/test_x.py", id="pytest-selection-narrowed"),
    pytest.param("      - run: uv run janus demo\n", "", "demo", "uv run janus demo", id="drop-janus-demo"),
    pytest.param("uv run pytest -m benchmark -q", "uv run pytest -q", "benchmark", "uv run pytest -q", id="drop-benchmark-marker"),
    pytest.param("      - run: make fuzz", "      - run: make test", "fuzz", "make test", id="replace-make-fuzz"),
    pytest.param("      - run: uv run pytest -q\n      - run: uv run janus demo\n", "      - run: uv run janus demo\n      - run: uv run pytest -q\n", "demo", "runs expected", id="reorder-steps"),
    pytest.param("      - run: uv run pytest -q\n", "      - run: uv run pytest -q\n        continue-on-error: true\n", "demo", "continue-on-error", id="ignore-failed-step"),
]


def test_nightly_run_contract_holds_for_the_checked_in_workflow() -> None:
    assert _nightly_run_problems(_workflow()) == []


@pytest.mark.parametrize(("old", "new", "job", "needle"), NIGHTLY_RUN_MUTATIONS)
def test_each_nightly_run_mutation_is_caught(old: str, new: str, job: str, needle: str) -> None:
    workflow = _workflow()
    mutated = workflow.replace(old, new, 1)
    assert mutated != workflow
    problems = _nightly_run_problems(mutated)
    assert any(job in p and needle in p for p in problems), (old, new, problems)
