"""The review checklist must describe the gates this repository actually runs (#62, #505).

The checklist is text, so the risk is drift: a gate gets renamed or a merge rule
relaxes, and the page keeps saying the old thing. These tests read the commands
out of the page and match them against ``Makefile``, ``README.md``,
``pyproject.toml`` and ``CONTRIBUTING.md``.

The gate block itself has one source of truth: the fenced block in
``CONTRIBUTING.md``. The checklist is its projection, so the guard parses that
fence instead of keeping a second constant. Before #505 the guard pinned the old
five commands by hand, which is why the page could drop ``make sast`` for a week
without a red test: a hand-maintained list cannot detect its own omissions.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKLIST = REPO_ROOT / "docs" / "REVIEW-CHECKLIST.md"

CODE_SPAN = re.compile(r"`([^`\n]+)`")
GATE_SOURCES = ("Makefile", "README.md", "pyproject.toml", "CONTRIBUTING.md")
FENCE = re.compile(r"^[ \t]*```[a-zA-Z]*\n(.*?)^[ \t]*```", re.S | re.M)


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


def first_fence(text: str) -> list[str]:
    """The command lines of the first fenced block, in order."""

    match = FENCE.search(text)
    assert match is not None, "no fenced command block"
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


def contributing_gates(text: str | None = None) -> list[str]:
    raw = text if text is not None else (REPO_ROOT / "CONTRIBUTING.md").read_text(
        encoding="utf-8"
    )
    return first_fence(raw)


def checklist_gates() -> list[str]:
    return first_fence(read_checklist())


def gate_drift(listed: list[str], source: list[str]) -> list[str]:
    """Gate lines present on one side but not the other, order-insensitive."""

    return sorted(set(listed) ^ set(source))


def test_the_checklist_gate_block_matches_contributing() -> None:
    listed, source = checklist_gates(), contributing_gates()
    assert not gate_drift(listed, source), (
        "docs/REVIEW-CHECKLIST.md and CONTRIBUTING.md disagree on the gate set: "
        f"{gate_drift(listed, source)}"
    )
    # Order is part of the contract too: `make sast` after ruff and before the
    # schema check is what CONTRIBUTING.md documents.
    assert listed == source


def test_make_sast_sits_between_ruff_and_schema() -> None:
    gates = checklist_gates()
    assert gates.index("make sast") == gates.index("uv run ruff check .") + 1
    assert gates.index("uv run janus schema check") == gates.index("make sast") + 1


def test_the_page_does_not_count_the_gates() -> None:
    """A count in prose is a second constant; #505 removed the last one."""

    assert "five gate" not in read_checklist().lower()


def test_a_gate_dropped_from_contributing_turns_the_guard_red(tmp_path: Path) -> None:
    """The negative case: the guard reds when the source fence loses a line."""

    original = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "make sast\n" in original
    shortened = original.replace("make sast\n", "", 1)
    copy = tmp_path / "CONTRIBUTING.md"
    copy.write_text(shortened, encoding="utf-8")

    drifted = gate_drift(
        checklist_gates(), contributing_gates(copy.read_text(encoding="utf-8"))
    )
    assert drifted == ["make sast"]


def test_a_gate_dropped_from_the_checklist_turns_the_guard_red() -> None:
    listed = [gate for gate in checklist_gates() if gate != "make sast"]
    assert gate_drift(listed, contributing_gates()) == ["make sast"]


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


def test_the_checklist_shows_how_to_verify_a_release_signature() -> None:
    checklist = read_checklist()
    for argument in (
        "janus release verify",
        "--dist",
        "--manifest",
        "--sig-asym",
        "MANIFEST.sig.rsa",
        "--public-key",
        "--expect-tag",
    ):
        assert argument in checklist, argument
