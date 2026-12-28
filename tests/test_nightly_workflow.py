"""Execute nightly.yml's job steps and pin their commands and failure propagation.

#1081: nothing executed the shell steps of the nightly `demo`, `benchmark` and
`fuzz` jobs, so dropping `--locked`, narrowing a pytest selection, replacing
`make fuzz` or ignoring a failed step would have gone unnoticed. Each job's
`run:` steps run in workflow order through fake `uv` and `make` shims on PATH
that record argv, cwd and relevant env and can fail at a chosen step.

#1090: the workflow is parsed as YAML so valid-YAML modifiers that change real
nightly behavior (`if`, `working-directory`, `shell`, `env`, extra steps) cannot
escape the pin; steps execute under the runner's `bash --noprofile --norc -eo
pipefail` flags, and `_run_job` builds its environment explicitly so parent
`FAKE_NIGHTLY_*` controls cannot leak in.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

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
USES = (
    "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
)
JOB_KEYS = {"name", "runs-on", "timeout-minutes", "steps", "if", "continue-on-error"}
STEP_KEYS = {"run", "uses", "if", "continue-on-error"}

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


def _modifier_problem(owner: str, key: str, value: object) -> str | None:
    if key == "if":
        if value is True or (isinstance(value, str) and value.strip() in {"true", "${{ true }}"}):
            return None
        return f"{owner}: if: {value!r} (only a pinned true guard is allowed)"
    if key == "continue-on-error":
        if value is False or (isinstance(value, str) and value.strip().lower() == "false"):
            return None
        return f"{owner}: continue-on-error: {value!r} (failed steps must fail the job)"
    return None


def _nightly_run_problems(workflow: str) -> list[str]:
    try:
        document = yaml.safe_load(workflow)
    except yaml.YAMLError as exc:
        return [f"workflow is not valid YAML: {exc}"]
    if not isinstance(document, dict):
        return ["workflow root must be a mapping"]
    blocks = document.get("jobs")
    if not isinstance(blocks, dict):
        return ["jobs: missing jobs mapping"]
    problems: list[str] = []
    if list(blocks) != list(NIGHTLY_JOBS):
        problems.append(f"jobs expected {list(NIGHTLY_JOBS)}, got {list(blocks)}")
    for job, expected_runs in NIGHTLY_COMMANDS.items():
        spec = blocks.get(job)
        if not isinstance(spec, dict):
            problems.append(f"{job}: job must be a mapping")
            continue
        for key, value in spec.items():
            if key not in JOB_KEYS:
                problems.append(f"{job} job: forbidden key {key!r} (workflow modifier not allowed)")
            else:
                problem = _modifier_problem(f"{job} job", key, value)
                if problem:
                    problems.append(problem)
        steps = spec.get("steps")
        if not isinstance(steps, list):
            problems.append(f"{job}: steps expected a list, got {type(steps).__name__}")
            continue
        runs: list[str] = []
        shape: list[tuple[str, str]] = []
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                problems.append(f"{job} step {index}: expected a mapping")
                continue
            for key, value in step.items():
                if key not in STEP_KEYS:
                    problems.append(
                        f"{job} step {index}: forbidden key {key!r} (workflow modifier not allowed)"
                    )
                else:
                    problem = _modifier_problem(f"{job} step {index}", key, value)
                    if problem:
                        problems.append(problem)
            if "run" in step and "uses" in step:
                problems.append(f"{job} step {index}: both run and uses")
            elif "run" in step:
                if not isinstance(step["run"], str):
                    problems.append(f"{job} step {index}: run must be a string")
                else:
                    command = step["run"].strip()
                    runs.append(command)
                    shape.append(("run", command))
            elif "uses" in step:
                shape.append(("uses", str(step["uses"])))
            else:
                problems.append(f"{job} step {index}: neither run nor uses")
        expected = list(expected_runs)
        if runs != expected:
            problems.append(f"{job}: runs expected {expected}, got {runs}")
        expected_steps = [("uses", use) for use in USES] + [("run", c) for c in expected]
        if shape != expected_steps:
            problems.append(f"{job}: steps expected {expected_steps}, got {shape}")
    return problems


def _rows(log: Path) -> list[tuple[str, tuple[str, ...], str, tuple[str, ...]]]:
    if not log.exists():
        return []
    rows = []
    for line in log.read_text(encoding="utf-8").splitlines():
        f = line.split("\t")
        rows.append((f[0], tuple(f[5:]), f[1], tuple(f[2:5])))
    return rows


def _run_job(
    tmp_path: Path,
    job: str,
    commands: list[str],
    *,
    fail_index: int | None = None,
    fail_exit: int = 7,
):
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
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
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
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", command],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )
        rc = completed.returncode
        if rc != 0:
            break
    return rc, _rows(log), cwd


def _expected(commands: list[str] | tuple[str, ...]) -> list[tuple[str, tuple[str, ...]]]:
    return [(c.split()[0], tuple(c.split()[1:])) for c in commands]


@REQUIRES_BASH
@pytest.mark.parametrize("job", NIGHTLY_JOBS)
def test_nightly_job_runs_exact_commands_in_order_at_the_repo_root(tmp_path: Path, job: str) -> None:
    commands = list(NIGHTLY_COMMANDS[job])
    rc, rows, cwd = _run_job(tmp_path, job, commands)
    assert rc == 0
    assert [(r[0], r[1]) for r in rows] == _expected(commands)
    assert all(Path(r[2]).resolve() == cwd.resolve() and r[3] == ("true", "true", "Linux") for r in rows)
    rc2, rows2, _cwd = _run_job(tmp_path, job, commands)
    assert rc2 == 0 and rows2 == rows  # each run starts from a clean shim log


@REQUIRES_BASH
@pytest.mark.parametrize(("job", "failed_index"), [(j, i) for j in NIGHTLY_JOBS for i in range(len(NIGHTLY_COMMANDS[j]))])
def test_a_failed_nightly_step_fails_the_job_and_stops_later_steps(tmp_path: Path, job: str, failed_index: int) -> None:
    commands = list(NIGHTLY_COMMANDS[job])
    rc, rows, _cwd = _run_job(tmp_path, job, commands, fail_index=failed_index + 1, fail_exit=9)
    assert rc == 9
    assert [(r[0], r[1]) for r in rows] == _expected(commands[: failed_index + 1])


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("commands", "fail_index", "expected_rc"),
    [
        (["true | false"], None, 1),
        (["false | true"], None, 1),
        (["uv run janus demo | true"], 1, 9),
    ],
)
def test_a_failing_pipeline_fails_the_job_under_the_runner_shell(
    tmp_path: Path, commands: list[str], fail_index: int | None, expected_rc: int
) -> None:
    rc, _rows_, _cwd = _run_job(tmp_path, "pipeline", commands, fail_index=fail_index, fail_exit=9)
    assert rc == expected_rc


@REQUIRES_BASH
@pytest.mark.parametrize("job", NIGHTLY_JOBS)
def test_run_job_env_isolates_parent_fake_nightly_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: str
) -> None:
    leak = tmp_path / "outer.log"
    monkeypatch.setenv("FAKE_NIGHTLY_FAIL_INDEX", "1")
    monkeypatch.setenv("FAKE_NIGHTLY_FAIL_EXIT", "7")
    monkeypatch.setenv("FAKE_NIGHTLY_LOG", str(leak))
    monkeypatch.setenv("FAKE_NIGHTLY_COUNT_FILE", str(tmp_path / "outer.count"))
    commands = list(NIGHTLY_COMMANDS[job])
    rc, rows, _cwd = _run_job(tmp_path, job, commands)
    assert rc == 0
    assert [(r[0], r[1]) for r in rows] == _expected(commands)
    assert not leak.exists()


NIGHTLY_RUN_MUTATIONS = [
    pytest.param(" --locked", "", "demo", "uv sync --extra dev", id="drop-locked"),
    pytest.param(" --extra dev", "", "demo", "uv sync --locked", id="drop-extra-dev"),
    pytest.param("uv run pytest -q", "uv run pytest tests/test_x.py -q", "demo", "tests/test_x.py", id="pytest-selection-narrowed"),
    pytest.param("      - run: uv run janus demo\n", "", "demo", "uv run janus demo", id="drop-janus-demo"),
    pytest.param("uv run pytest -m benchmark -q", "uv run pytest -q", "benchmark", "uv run pytest -q", id="drop-benchmark-marker"),
    pytest.param("      - run: make fuzz", "      - run: make test", "fuzz", "make test", id="replace-make-fuzz"),
    pytest.param("      - run: uv run pytest -q\n      - run: uv run janus demo\n", "      - run: uv run janus demo\n      - run: uv run pytest -q\n", "demo", "runs expected", id="reorder-steps"),
    pytest.param("      - run: uv run pytest -q\n", "      - run: uv run pytest -q\n        continue-on-error: true\n", "demo", "continue-on-error", id="ignore-failed-step"),
    pytest.param("  demo:\n", "  demo:\n    if: false\n", "demo", "if", id="job-if-false"),
    pytest.param("      - run: uv run janus demo\n", "      - run: uv run janus demo\n        if: false\n", "demo", "if", id="step-if-false"),
    pytest.param("      - run: uv run janus demo\n", "      - run: uv run janus demo\n        working-directory: /tmp\n", "demo", "working-directory", id="working-directory"),
    pytest.param("      - run: uv run janus demo\n", "      - run: uv run janus demo\n        shell: python\n", "demo", "shell", id="shell"),
    pytest.param("      - run: uv run janus demo\n", "      - run: uv run janus demo\n        env:\n          EXTRA: leak\n", "demo", "env", id="step-env"),
    pytest.param("      - run: make fuzz\n", "      - run: make fuzz\n      - run: echo extra\n", "fuzz", "echo extra", id="extra-run-step"),
    pytest.param("      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2\n", "      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2\n      - uses: actions/upload-artifact@0000000000000000000000000000000000000000\n", "demo", "steps expected", id="extra-uses-step"),
    pytest.param("\njobs:\n", "\njobs:\n  extra:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo extra\n", "demo", "jobs expected", id="extra-job"),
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
