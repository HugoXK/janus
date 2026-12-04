"""The review checklist must describe the gates this repository actually runs (#62, AC2).

The checklist is text, so the risk is drift: a gate gets renamed or a merge rule
relaxes, and the page keeps saying the old thing. These tests read the commands
out of the page and match them against ``Makefile``, ``README.md``,
``pyproject.toml`` and ``CONTRIBUTING.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKLIST = REPO_ROOT / "docs" / "REVIEW-CHECKLIST.md"

CODE_SPAN = re.compile(r"`([^`\n]+)`")
GATE_SOURCES = ("Makefile", "README.md", "pyproject.toml", "CONTRIBUTING.md")
FIVE_GATES = (
    "uv run pytest",
    "uv run ruff check .",
    "uv run janus schema check",
    "uv run janus demo",
    "uv build",
)


def read_checklist() -> str:
    return CHECKLIST.read_text(encoding="utf-8")


def read_gate_text() -> str:
    return "\n".join(
        (REPO_ROOT / name).read_text(encoding="utf-8") for name in GATE_SOURCES
    )


def commands() -> list[str]:
    """Every ``uv …`` / ``make …`` command quoted in the checklist."""

    found = [
        span.strip()
        for span in CODE_SPAN.findall(read_checklist())
        if span.strip().startswith(("uv ", "make ", "git "))
    ]
    return sorted(set(found))


def test_the_checklist_has_the_three_passes() -> None:
    checklist = read_checklist()
    for heading in ("## Author, before opening the PR", "## Reviewer, before writing a verdict", "## Merger, before merging"):
        assert heading in checklist, heading


def test_the_five_gates_are_named() -> None:
    checklist = read_checklist()
    missing = [gate for gate in FIVE_GATES if gate not in checklist]
    assert not missing, f"docs/REVIEW-CHECKLIST.md does not name: {missing}"


def test_every_command_is_backed_by_the_repository() -> None:
    haystack = read_gate_text()
    unbacked: list[str] = []
    for command in commands():
        probe = command.split("  #")[0].strip()
        # `PR=<n>` is documentation for the argument, not part of the target.
        probe = re.sub(r"\s+PR=<n>.*$", "", probe)
        probe = re.sub(r"\s+<[^>]+>", "", probe)
        if probe not in haystack:
            unbacked.append(command)
    assert not unbacked, f"commands with no target in Makefile/README: {unbacked}"


def test_verdict_and_merge_rules_are_stated() -> None:
    checklist = read_checklist()
    required = (
        "40-character SHA",
        "needs-review",
        "review:approved",
        "review:changes",
        "make merge-pr PR=<n>",
        "gh pr merge",
        "--admin",
        "security-block",
        "Fixes #<n>",
    )
    missing = [phrase for phrase in required if phrase not in checklist]
    assert not missing, f"docs/REVIEW-CHECKLIST.md lost: {missing}"


def test_the_merge_script_is_the_only_merge_path() -> None:
    checklist = read_checklist()
    assert "Merge only through the script" in checklist
    assert "scripts/merge-pr.sh" in (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
