"""The troubleshooting page may only name strings and commands that exist.

A page that tells a reader to look for an error the code stopped emitting, or to
run a command that is not registered, costs more than no page: it sends them
after a message that will never appear. This guard parses the page into entries
and refuses either kind of rot. It reads the page and the CLI module as text, so
it needs neither the docs extra nor mkdocs.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "troubleshooting.md"
CLI = ROOT / "core" / "janus" / "cli.py"
NAV = ROOT / "mkdocs.yml"

FIELDS = ("**Symptom:**", "**Emitted:**", "**Fix:**")
ENTRY = re.compile(r"^## (?P<title>.+?)$", re.MULTILINE)
BACKTICK = re.compile(r"`([^`]+)`")
DECORATED = re.compile(
    r"@(?P<group>[A-Za-z0-9_]+)\.command\((?P<argument>[^)]*)\)\s*\n"
    r"(?:@[^\n]*\n)*def\s+(?P<function>[A-Za-z0-9_]+)\s*\("
)
QUOTED = re.compile(r'["\'](?P<name>[^"\']+)["\']')


def entries(page: str = "") -> list[dict[str, str]]:
    """Split the page on its level-two headings into ``{title, body}`` pairs."""

    text = page if page else PAGE.read_text(encoding="utf-8")
    matches = list(ENTRY.finditer(text))
    rows: list[dict[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        rows.append({"title": match.group("title"), "body": text[match.end() : end]})
    return rows


def emitted(body: str) -> str:
    """The one backticked string an entry names as its message."""

    line = next(line for line in body.splitlines() if line.startswith(FIELDS[1]))
    match = BACKTICK.search(line)
    assert match, f"Emitted line has no backticked string: {line!r}"
    return match.group(1)


def fix(body: str) -> list[str]:
    """The words of the fixing command, ``janus`` excluded."""

    line = next(line for line in body.splitlines() if line.startswith(FIELDS[2]))
    match = BACKTICK.search(line)
    assert match, f"Fix line has no backticked command: {line!r}"
    return match.group(1).split()


def source_text() -> str:
    """Every line of Python the emitted strings may come from."""

    roots = (ROOT / "core" / "janus", ROOT / "scripts")
    parts: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def registered() -> tuple[set[tuple[str, str]], set[str]]:
    """Subcommands by group, and the commands that hang off the root app."""

    text = CLI.read_text(encoding="utf-8")
    grouped: set[tuple[str, str]] = set()
    top_level: set[str] = set()
    for match in DECORATED.finditer(text):
        quoted = QUOTED.search(match.group("argument"))
        name = quoted.group("name") if quoted else match.group("function")
        group = match.group("group")
        if group == "app":
            top_level.add(name)
        else:
            grouped.add((group, name))
    return grouped, top_level


def test_the_page_carries_at_least_eight_entries() -> None:
    rows = entries()

    assert len(rows) >= 8, [row["title"] for row in rows]


def test_every_entry_has_the_three_fields_in_order() -> None:
    for row in entries():
        positions = [row["body"].find(field) for field in FIELDS]
        assert all(position >= 0 for position in positions), row["title"]
        assert positions == sorted(positions), row["title"]


def test_every_emitted_string_is_still_in_the_source() -> None:
    text = source_text()
    for row in entries():
        value = emitted(row["body"])
        assert value in text, f"{row['title']}: no source emits {value!r}"


def test_every_fix_names_a_registered_command() -> None:
    grouped, top_level = registered()
    for row in entries():
        words = fix(row["body"])
        assert words[0] == "janus", row["title"]
        assert len(words) >= 2, row["title"]
        command = words[1]
        if len(words) == 2:
            assert command in top_level, f"{row['title']}: no root command {command!r}"
            continue
        group = f"{command}_app"
        assert (group, words[2]) in grouped, (
            f"{row['title']}: no {group}.command({words[2]!r})"
        )


def test_the_page_is_in_the_navigation() -> None:
    nav = NAV.read_text(encoding="utf-8")

    assert '"Troubleshooting": troubleshooting.md' in nav
