"""Every Makefile target with a recipe must be declared phony (#685)."""

from __future__ import annotations

import re
from pathlib import Path

MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"
RULE = re.compile(r"^([A-Za-z0-9_.-]+(?:\s+[A-Za-z0-9_.-]+)*):(?!=)")


def _phony(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        if line.startswith(".PHONY:"):
            names.update(line[len(".PHONY:") :].split())
    return names


def _missing(text: str) -> list[str]:
    """Targets whose next line is a recipe but that no .PHONY entry names.

    Without the .PHONY entry a root-level file with the target's name makes
    make print ``'<target>' is up to date.`` and exit 0 without running the
    recipe, which in a gate target is a silent pass.
    """
    targets: set[str] = set()
    pending: list[str] = []
    for line in text.splitlines():
        if line.startswith("\t"):
            targets.update(pending)
            pending = []
            continue
        pending = []
        if not line or line.lstrip().startswith("#"):
            continue
        match = RULE.match(line)
        if match:
            pending = [name for name in match.group(1).split() if not name.startswith(".")]
    return sorted(targets - _phony(text))


def test_every_target_with_a_recipe_is_phony() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    missing = _missing(text)
    assert missing == [], f"targets with a recipe but no .PHONY entry: {missing}"


def test_schema_and_coverage_are_phony() -> None:
    assert {"schema", "coverage"} <= _phony(MAKEFILE.read_text(encoding="utf-8"))


def test_the_check_names_a_target_added_without_a_phony_entry(tmp_path: Path) -> None:
    scratch = tmp_path / "Makefile"
    scratch.write_text(
        MAKEFILE.read_text(encoding="utf-8") + "scratch-target:\n\techo hi\n", encoding="utf-8"
    )
    assert "scratch-target" in _missing(scratch.read_text(encoding="utf-8"))
