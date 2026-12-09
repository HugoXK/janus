"""Structural parity between `README.md` and `README.zh.md` (#676).

A translated README may be shorter, but today a reader cannot tell a decided
omission from accidental drift: the English page had three more `##` sections
and six more fenced command lines, and nothing recorded why. This test extracts
both structures and refuses every difference that is not in
``docs/readme-parity-allowlist.md``. A stale allowlist row (a heading that moved
or a command that no longer differs) fails too, so the list cannot rot into a
second prose README.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
README_ZH = ROOT / "README.zh.md"
ALLOWLIST = ROOT / "docs" / "readme-parity-allowlist.md"

COMMAND = re.compile(r"^(janus|uv|make)\b")
FENCE = ("```", "~~~")


def headings(path: Path) -> list[str]:
    """Every ``## `` heading, in file order, without the trailing newline."""

    return [
        line.rstrip("\n")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]


def commands(path: Path) -> list[str]:
    """Every stripped ``janus``/``uv``/``make`` line inside a fence."""

    found: list[str] = []
    fence: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped.startswith(FENCE):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif stripped.startswith(fence):
                fence = None
            continue
        if fence is not None and COMMAND.match(stripped):
            found.append(stripped)
    return found


def _table_rows() -> list[list[str]]:
    lines = [
        line.strip()
        for line in ALLOWLIST.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("|")
    ]
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in lines
    ]
    return rows


def _allowlist() -> list[tuple[str, str, str]]:
    rows = _table_rows()
    assert rows, "the allowlist has no table"
    assert rows[0] == ["kind", "key", "reason"], rows[0]
    assert all(set(cell) <= {"-", ":"} for cell in rows[1]), rows[1]

    entries: list[tuple[str, str, str]] = []
    for cells in rows[2:]:
        assert len(cells) == 3, f"row must have 3 columns: {cells!r}"
        kind, key, reason = cells
        key = key.strip("`")
        assert kind in {"heading", "command"}, f"unknown kind {kind!r}"
        assert reason, f"allowlist row {kind} {key!r} has no reason"
        entries.append((kind, key, reason))
    return entries


def _heading_position(key: str) -> tuple[int, str]:
    position, _, text = key.partition(":")
    assert position.strip().isdigit(), f"bad heading key {key!r}"
    return int(position), text.strip()


def test_there_is_one_well_formed_table() -> None:
    rows = _table_rows()
    assert len(rows[0]) == 3
    seen = set()
    for kind, key, _ in _allowlist():
        assert (kind, key) not in seen, f"duplicate allowlist row: {kind} {key!r}"
        seen.add((kind, key))


def test_headings_parity() -> None:
    english = headings(README)
    chinese = headings(README_ZH)
    entries = _allowlist()

    allowed_positions: set[int] = set()
    for kind, key, _ in entries:
        if kind != "heading":
            continue
        position, text = _heading_position(key)
        if not (1 <= position <= len(english)) or english[position - 1] != text:
            raise AssertionError(f"stale allowlist entry: heading {key}")
        allowed_positions.add(position)

    remaining = [
        heading
        for index, heading in enumerate(english, start=1)
        if index not in allowed_positions
    ]
    if len(remaining) != len(chinese):
        numbered = "\n".join(
            f"README.zh.md:{number} {heading}"
            for number, heading in _heading_lines(README_ZH)
        )
        raise AssertionError(
            f"heading parity: {len(remaining)} English headings not allowlisted "
            f"vs {len(chinese)} Chinese headings\n"
            "English not allowlisted:\n"
            + "\n".join(remaining)
            + "\nChinese headings:\n"
            + numbered
        )


def _heading_lines(path: Path) -> list[tuple[int, str]]:
    return [
        (number, line.rstrip("\n"))
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if line.startswith("## ")
    ]


def _write_allowlist(path: Path, *rows: str) -> None:
    path.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        + "\n".join(f"| {row} |" for row in rows)
        + "\n",
        encoding="utf-8",
    )


def test_a_stale_heading_row_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: a heading row that no longer matches its position is stale."""

    allowlist = tmp_path / "allow.md"
    _write_allowlist(allowlist, "heading | 1: ## Not the first heading | stale")
    monkeypatch.setattr(sys.modules[__name__], "ALLOWLIST", allowlist)

    with pytest.raises(AssertionError, match="stale allowlist entry: heading"):
        test_headings_parity()


def test_a_stale_command_row_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: a command row that no longer differs is stale, not ignored."""

    allowlist = tmp_path / "allow.md"
    _write_allowlist(allowlist, "command | make install | both pages run it")
    monkeypatch.setattr(sys.modules[__name__], "ALLOWLIST", allowlist)

    with pytest.raises(AssertionError, match="stale allowlist entry: command"):
        test_commands_parity()


def test_commands_parity() -> None:
    english = commands(README)
    chinese = commands(README_ZH)
    entries = _allowlist()

    allowed = {key for kind, key, _ in entries if kind == "command"}
    for key in allowed:
        if key not in english:
            raise AssertionError(f"stale allowlist entry: command {key!r}")
        if key not in set(english).symmetric_difference(chinese):
            raise AssertionError(
                f"stale allowlist entry: command {key!r} no longer differs"
            )

    literal = set(english).symmetric_difference(chinese) - allowed
    if literal:
        raise AssertionError(
            "command parity: unlisted differences:\n"
            + "\n".join(sorted(literal))
        )
