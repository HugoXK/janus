"""README.md and README.zh.md stay structurally parallel (#676).

The two READMEs are both first-class entry points, but nothing compared them:
three top-level sections and six fenced commands existed in one language and not
the other, and a reader could not tell whether that was a translation decision
or drift.

Titles are translated, so this test compares shape, not prose:

* the number of ``##`` headings and the number of fenced blocks under each
  position;
* the set of command lines inside fenced blocks that start with ``janus ``,
  ``uv `` or ``make ``.

Every difference must either be fixed or named in
``docs/readme-parity-allowlist.md`` with a reason. An allowlist entry that no
longer matches a live difference is refused, so the file cannot become a list of
stale excuses.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGLISH = ROOT / "README.md"
CHINESE = ROOT / "README.zh.md"
ALLOWLIST = ROOT / "docs" / "readme-parity-allowlist.md"
COMMAND_PREFIXES = ("janus ", "uv ", "make ")


def _sections(path: Path) -> list[dict[str, object]]:
    """Each ``##`` section with its fence count and command lines."""

    sections: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    inside_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            current = {"heading": line[3:].strip(), "fences": 0, "commands": []}
            sections.append(current)
            inside_fence = False
            continue
        if line.startswith("```"):
            inside_fence = not inside_fence
            if inside_fence and current is not None:
                current["fences"] = int(current["fences"]) + 1
            continue
        if inside_fence and current is not None:
            stripped = line.strip()
            if stripped.startswith(COMMAND_PREFIXES):
                commands = current["commands"]
                assert isinstance(commands, list)
                commands.append(stripped)
    return sections


def _differences(
    english: list[dict[str, object]], chinese: list[dict[str, object]]
) -> dict[str, str]:
    """Structural differences keyed by heading position or command."""

    differences: dict[str, str] = {}
    shorter = min(len(english), len(chinese))
    for index in range(shorter):
        left = int(english[index]["fences"])
        right = int(chinese[index]["fences"])
        if left != right:
            differences[f"heading {index + 1}"] = (
                f"position {index + 1} has {left} fenced block(s) in README.md "
                f"and {right} in README.zh.md"
            )
    if len(english) != len(chinese):
        differences["heading count"] = (
            f"README.md has {len(english)} '##' headings and README.zh.md has "
            f"{len(chinese)}"
        )
    for index in range(shorter, max(len(english), len(chinese))):
        side = "README.md" if len(english) > len(chinese) else "README.zh.md"
        differences[f"heading {index + 1}"] = (
            f"only {side} has a heading at position {index + 1}"
        )

    def commands(sections: list[dict[str, object]]) -> set[str]:
        return {
            command
            for section in sections
            for command in section["commands"]  # type: ignore[union-attr]
        }

    for command in sorted(commands(english) ^ commands(chinese)):
        differences[f"command {command}"] = (
            "the command appears in exactly one README"
        )
    return differences


def _allowlist() -> dict[str, str]:
    """Accepted differences, ``key — reason`` per line; comments use ``#``."""

    entries: dict[str, str] = {}
    for number, line in enumerate(
        ALLOWLIST.read_text(encoding="utf-8").splitlines(), 1
    ):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, reason = stripped.partition(" — ")
        if not separator or not key.strip() or not reason.strip():
            raise AssertionError(
                f"{ALLOWLIST.name}:{number}: expected 'key — reason', got {line!r}"
            )
        entries[key.strip()] = reason.strip()
    return entries


def _uncovered_and_stale(
    differences: dict[str, str], allowlist: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Differences without an entry, and entries without a difference."""

    uncovered = [
        f"{key}: {reason}"
        for key, reason in differences.items()
        if key not in allowlist
    ]
    stale = [key for key in allowlist if key not in differences]
    return uncovered, stale


def test_the_readmes_are_structurally_parallel() -> None:
    differences = _differences(_sections(ENGLISH), _sections(CHINESE))
    uncovered, stale = _uncovered_and_stale(differences, _allowlist())
    assert not uncovered, (
        "README.md and README.zh.md differ without an allowlist entry:\n"
        + "\n".join(uncovered)
    )
    assert not stale, (
        "docs/readme-parity-allowlist.md names differences that no longer exist:\n"
        + "\n".join(stale)
    )


def test_the_allowlist_refuses_an_entry_that_matches_nothing() -> None:
    """Stale entries fail instead of becoming harmless comments."""

    uncovered, stale = _uncovered_and_stale({}, {"heading 99": "no longer real"})
    assert not uncovered
    assert stale == ["heading 99"]


def test_a_missing_heading_is_a_difference() -> None:
    english = _sections(ENGLISH)
    chinese = _sections(CHINESE)
    differences = _differences(english, chinese[1:])
    assert "heading count" in differences
