"""README.md and README.zh.md stay structurally parallel (#676).

Both files are first-class entry points, but nothing compared them: three
top-level sections and six fenced commands existed in English and not in
Chinese, and a reader could not tell whether that was a translation decision or
drift.

Titles are translated, so this test compares shape, not prose: the ``##``
headings and the ``janus``/``uv``/``make`` command lines inside fenced blocks.
Every difference between the two files must either be fixed or named in
``docs/readme-parity-allowlist.md``, one table row ``kind | key | reason``:

* a ``heading`` key is the 1-based position **and** the exact English text
  (``17: ## Live demo``), so a moved or reworded heading makes its row stale;
  matching rows are dropped from the English list, whose remainder must then be
  as long as the Chinese list;
* a ``command`` key is the exact command line, and the symmetric difference of
  the two command lists minus the allowlisted commands must be empty.

A row that no longer matches a live difference fails the run with
``stale allowlist entry: <kind> <key>``, so the allowlist cannot grow into a
second, rotting README.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGLISH = ROOT / "README.md"
CHINESE = ROOT / "README.zh.md"
ALLOWLIST = ROOT / "docs" / "readme-parity-allowlist.md"

FENCE_MARKS = ("```", "~~~")
COMMAND_PREFIXES = frozenset({"janus", "uv", "make"})
_HEADING_KEY = re.compile(r"^(\d+):\s*(##\s+\S.*)$")


@dataclass(frozen=True)
class Entry:
    """One accepted difference, plus the line it was read from."""

    kind: str
    key: str
    reason: str
    line: int


def headings(path: Path) -> list[str]:
    """Every line that starts with ``## ``, in file order, newline stripped."""

    return [
        line.rstrip("\n")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]


def command_lines(path: Path) -> list[str]:
    """Every stripped ``janus``/``uv``/``make`` line inside a fenced block."""

    found: list[str] = []
    fence: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if fence is None:
            for mark in FENCE_MARKS:
                if stripped.startswith(mark):
                    fence = mark
                    break
            continue
        if stripped.startswith(fence):
            fence = None
            continue
        word = stripped.split(None, 1)[0] if stripped else ""
        if word in COMMAND_PREFIXES:
            found.append(stripped)
    return found


def _heading_line_numbers(path: Path) -> list[int]:
    return [
        number
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if line.startswith("## ")
    ]


def _fence_counts(path: Path) -> list[int]:
    """Fenced blocks per ``##`` section, aligned with :func:`headings`."""

    counts: list[int] = []
    inside = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            counts.append(0)
            inside = False
            continue
        if not (line.startswith("```") or line.startswith("~~~")):
            continue
        if inside:
            inside = False
            continue
        inside = True
        if counts:
            counts[-1] += 1
    return counts


def allowlist_entries(path: Path = ALLOWLIST) -> list[Entry]:
    """Rows of the ``kind | key | reason`` table; everything else is prose."""

    entries: list[Entry] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != 3:
            raise AssertionError(
                f"{path.name}:{number}: expected 'kind | key | reason', got {raw!r}"
            )
        if cells[0].casefold() == "kind":
            continue
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        if cells[0] not in {"heading", "command"}:
            raise AssertionError(
                f"{path.name}:{number}: kind must be 'heading' or 'command', "
                f"got {cells[0]!r}"
            )
        if not cells[1] or not cells[2]:
            raise AssertionError(
                f"{path.name}:{number}: key and reason must both be filled in"
            )
        entries.append(
            Entry(kind=cells[0], key=cells[1], reason=cells[2], line=number)
        )
    return entries


def _first_divergence(english: list[int], chinese: list[int]) -> int:
    for index in range(min(len(english), len(chinese))):
        if english[index] != chinese[index]:
            return index
    return min(len(english), len(chinese))


def _heading_failures(
    english: list[str],
    english_counts: list[int],
    chinese_path: Path,
    entries: list[Entry],
    allowlist_name: str,
) -> list[str]:
    failures: list[str] = []
    chinese = headings(chinese_path)
    matched: set[int] = set()
    for entry in entries:
        if entry.kind != "heading":
            continue
        match = _HEADING_KEY.match(entry.key)
        if match is None:
            failures.append(
                f"{allowlist_name}:{entry.line}: a heading key is "
                f"'<n>: ## <english text>', got {entry.key!r}"
            )
            continue
        position = int(match.group(1))
        text = match.group(2)
        if position < 1 or position > len(english) or english[position - 1] != text:
            failures.append(f"stale allowlist entry: heading {entry.key}")
            continue
        matched.add(position)
    remaining = [
        heading for index, heading in enumerate(english, 1) if index not in matched
    ]
    remaining_counts = [
        count for index, count in enumerate(english_counts, 1) if index not in matched
    ]
    if len(remaining) == len(chinese):
        return failures
    index = _first_divergence(remaining_counts, _fence_counts(chinese_path))
    lines = _heading_line_numbers(chinese_path)
    if not lines:
        line = 1
    elif index < len(lines):
        line = lines[index]
    else:
        line = lines[-1]
    if index < len(remaining):
        detail = (
            f"README.md's {remaining[index]!r} has no counterpart at this point "
            f"in {chinese_path.name}"
        )
    else:
        detail = (
            f"{chinese_path.name} ends its headings here but README.md has "
            f"{len(remaining) - index} more"
        )
    failures.append(
        f"{chinese_path.name}:{line}: {detail}; README.md has {len(remaining)} "
        f"'##' heading(s) after the allowlist and README.zh.md has {len(chinese)}"
    )
    return failures


def _command_failures(
    english: list[str], chinese: list[str], entries: list[Entry]
) -> list[str]:
    failures: list[str] = []
    english_set = set(english)
    chinese_set = set(chinese)
    allowed: set[str] = set()
    for entry in entries:
        if entry.kind != "command":
            continue
        if entry.key not in english_set or entry.key in chinese_set:
            # Not in the English README, or in both: the row excuses nothing.
            failures.append(f"stale allowlist entry: command {entry.key}")
            continue
        allowed.add(entry.key)
    for command in sorted(english_set - chinese_set - allowed):
        failures.append(
            f"README.md only: {command} — add it to README.zh.md or allowlist it "
            "with a reason"
        )
    for command in sorted(chinese_set - english_set - allowed):
        failures.append(
            f"README.zh.md only: {command} — add it to README.md or allowlist it "
            "with a reason"
        )
    return failures


def parity_failures(
    english_path: Path = ENGLISH,
    chinese_path: Path = CHINESE,
    allowlist_path: Path = ALLOWLIST,
) -> list[str]:
    """Every unexplained difference and every stale allowlist row."""

    entries = allowlist_entries(allowlist_path)
    failures = _heading_failures(
        headings(english_path),
        _fence_counts(english_path),
        chinese_path,
        entries,
        allowlist_path.name,
    )
    failures += _command_failures(
        command_lines(english_path), command_lines(chinese_path), entries
    )
    return failures


def test_the_readmes_are_structurally_parallel() -> None:
    failures = parity_failures()
    assert not failures, "README parity failures:\n" + "\n".join(failures)


def test_a_heading_row_whose_text_moved_is_stale(tmp_path: Path) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text("## One\n\n## Two\n", encoding="utf-8")
    chinese.write_text("## 一\n\n## 二\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        "| heading | 1: ## Two | the row belongs at position 2 |\n",
        encoding="utf-8",
    )
    failures = parity_failures(english, chinese, allowlist)
    assert "stale allowlist entry: heading 1: ## Two" in "\n".join(failures)


def test_a_heading_row_past_the_english_list_is_stale(tmp_path: Path) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text("## One\n", encoding="utf-8")
    chinese.write_text("## 一\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        "| heading | 99: ## Gone | no longer exists |\n",
        encoding="utf-8",
    )
    failures = parity_failures(english, chinese, allowlist)
    assert "stale allowlist entry: heading 99: ## Gone" in "\n".join(failures)


def test_an_allowlisted_heading_is_dropped_from_the_comparison(
    tmp_path: Path,
) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text("## One\n\n## Two\n", encoding="utf-8")
    chinese.write_text("## 一\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        "| heading | 2: ## Two | English-only appendix |\n",
        encoding="utf-8",
    )
    assert parity_failures(english, chinese, allowlist) == []


def test_a_missing_heading_names_the_chinese_line(tmp_path: Path) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text(
        "## One\n\n## Two\n\n```text\nnote\n```\n\n## Three\n", encoding="utf-8"
    )
    chinese.write_text("## 一\n\n## 二\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n", encoding="utf-8"
    )
    failures = parity_failures(english, chinese, allowlist)
    assert "README.zh.md:3" in "\n".join(failures)


def test_a_stale_command_row_is_named(tmp_path: Path) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text("## One\n\n```bash\njanus demo\n```\n", encoding="utf-8")
    chinese.write_text("## 一\n\n```bash\njanus demo\n```\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        "| command | janus demo | it appears in both READMEs now |\n",
        encoding="utf-8",
    )
    failures = parity_failures(english, chinese, allowlist)
    assert "stale allowlist entry: command janus demo" in "\n".join(failures)


def test_an_allowlisted_command_excuses_one_sided_usage(tmp_path: Path) -> None:
    english = tmp_path / "README.md"
    chinese = tmp_path / "README.zh.md"
    allowlist = tmp_path / "allowlist.md"
    english.write_text("## One\n\n```bash\nmake release\n```\n", encoding="utf-8")
    chinese.write_text("## 一\n\n", encoding="utf-8")
    allowlist.write_text(
        "| kind | key | reason |\n| --- | --- | --- |\n"
        "| command | make release | not translated yet |\n",
        encoding="utf-8",
    )
    assert parity_failures(english, chinese, allowlist) == []
