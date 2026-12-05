"""The SAST job and `make sast` must run the same pinned command (#474).

`S` findings are visible only to whoever runs the rule set, so the two places
that run it cannot drift: a job edited on one side alone either stops reading
the tree or disagrees with the local target. Both sides are read here as text,
in the shape `tests/test_ci_required_checks.py` established: the project has no
YAML dependency and the question is about these spellings, not YAML semantics.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
MAKEFILE = ROOT / "Makefile"

RUFF_PIN = "0.17.6"
SAST_COMMAND = f"uvx ruff=={RUFF_PIN} check --select S --no-fix core/janus scripts"

# One suppression directive: the codes it silences and whatever follows.
SUPPRESSION = re.compile(
    r"#\s*noqa:\s*(?P<codes>[A-Z]+[0-9]+(?:\s*,\s*[A-Z]+[0-9]+)*)(?P<rest>.*)$"
)
MIN_REASON = 20


def _job_block(name: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index(f"\n  {name}:")
    rest = text[start + 1 :]
    end = re.search(r"\n  [a-z][a-z0-9_-]*:", rest)
    return rest if end is None else rest[: end.start()]


def _make_recipe(target: str) -> list[str]:
    """The recipe lines of one Makefile target, in order."""

    recipe: list[str] = []
    collecting = False
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        if collecting:
            if line.startswith("\t"):
                recipe.append(line.strip())
                continue
            break
        if line == f"{target}:":
            collecting = True
    return recipe


def _sast_surfaces() -> list[Path]:
    files = sorted((ROOT / "core" / "janus").rglob("*.py"))
    files += sorted((ROOT / "scripts").rglob("*.py"))
    return files


def test_static_analysis_job_exists_and_blocks() -> None:
    block = _job_block("static-analysis")

    assert "name: static analysis (SAST)" in block
    assert "continue-on-error" not in block, "a SAST finding must fail the job, not advise"
    assert "timeout-minutes: 10" in block
    assert "permissions:\n      contents: read" in block
    assert f"run: {SAST_COMMAND}" in block


def test_the_job_runs_where_the_workflow_already_runs() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "branches: [main]" in text, "security.yml must keep its push-to-main trigger"
    assert "\n  pull_request:" in text, "security.yml must keep its pull_request trigger"
    assert "\n    if:" not in _job_block("static-analysis"), "the SAST job must not be skipped"


def test_make_sast_runs_the_job_command() -> None:
    block = _job_block("static-analysis")
    recipe = _make_recipe("sast")

    assert recipe == [SAST_COMMAND], "make sast must run exactly the job's command"
    assert f"run: {SAST_COMMAND}" in block


def test_sast_is_phony() -> None:
    phony = [
        line
        for line in MAKEFILE.read_text(encoding="utf-8").splitlines()
        if line.startswith(".PHONY:")
    ]
    assert len(phony) == 1, "Makefile must carry exactly one .PHONY line"
    assert " sast " in f" {phony[0].removeprefix('.PHONY:')} "


def test_one_ruff_pin_in_both_places() -> None:
    block = _job_block("static-analysis")
    recipe = _make_recipe("sast")

    assert block.count("ruff==") == 1, "the job must pin ruff once"
    assert recipe[0].count("ruff==") == 1, "the make target must pin ruff once"
    assert f"ruff=={RUFF_PIN}" in block
    assert f"ruff=={RUFF_PIN}" in recipe[0]


def test_every_s_suppression_carries_a_reason() -> None:
    problems: list[str] = []
    for path in _sast_surfaces():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in SUPPRESSION.finditer(line):
                codes = [code.strip() for code in match.group("codes").split(",")]
                if not any(code.startswith("S") for code in codes):
                    continue
                rest = match.group("rest").strip()
                reason = rest[1:].strip() if rest.startswith("#") else ""
                if len(reason) < MIN_REASON:
                    where = path.relative_to(ROOT)
                    problems.append(f"{where}:{number}: {line.strip()}")

    assert not problems, (
        "a noqa: S suppression needs `# <reason>` of 20+ characters:\n" + "\n".join(problems)
    )
