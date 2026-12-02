"""The code tour must point at code that exists (#62, AC1).

A tour that survives a rename is worse than no tour: it teaches the wrong path
with confidence. These assertions are deliberately mechanical — every backticked
path under ``core/``, ``tests/``, ``scripts/`` or ``docs/`` and every ``path:line``
anchor is checked against the filesystem.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOUR = REPO_ROOT / "docs" / "CODE-TOUR.md"

PATH = re.compile(r"`((?:core|tests|scripts|docs)/[A-Za-z0-9_./-]+)`")
ANCHOR = re.compile(r"`((?:core|tests|scripts|docs|Makefile|pyproject\.toml)[A-Za-z0-9_./-]*):(\d+)(?![\d-])`")
REQUIRED_DIRS = (
    "core/janus/memory/",
    "core/janus/analysis/",
    "core/janus/forecast/",
    "core/janus/eval/",
    "core/janus/brief/",
    "core/janus/mcp/",
    "scripts/",
    "tests/",
)


def read_tour() -> str:
    return TOUR.read_text(encoding="utf-8")


def test_every_quoted_path_exists() -> None:
    paths = sorted(set(PATH.findall(read_tour())))
    assert paths, "the tour must quote at least one path"
    missing = [path for path in paths if not (REPO_ROOT / path).exists()]
    assert not missing, f"docs/CODE-TOUR.md names paths that do not exist: {missing}"


def test_every_file_line_anchor_is_inside_its_file() -> None:
    anchors = ANCHOR.findall(read_tour())
    assert anchors, "the tour must give at least one file:line entry point"
    problems: list[str] = []
    for name, line in anchors:
        target = REPO_ROOT / name
        if not target.is_file():
            problems.append(f"{name} does not exist")
            continue
        total = len(target.read_text(encoding="utf-8").splitlines())
        if not 1 <= int(line) <= total:
            problems.append(f"{name}:{line} is outside 1..{total}")
    assert not problems, problems


def test_the_tour_covers_the_eight_areas() -> None:
    tour = read_tour()
    missing = [directory for directory in REQUIRED_DIRS if f"`{directory}`" not in tour]
    assert not missing, f"docs/CODE-TOUR.md does not cover: {missing}"


def test_every_row_names_a_command() -> None:
    rows = [line for line in read_tour().splitlines() if line.startswith("| ")][2:]
    assert len(rows) >= len(REQUIRED_DIRS)
    for row in rows:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        assert len(cells) == 5, row
        assert cells[4].startswith("`") and cells[4].endswith("`"), row
