"""Every console ``t()`` pair carries two non-empty readings (#675).

The console is bilingual by construction: ``app.js`` calls
``t("English", "中文")`` and ``translator()`` in ``i18n.js`` picks one reading
at render time, but nothing checked the pairs — ``tests/test_server.py`` only
asserts bytes, so ``t("only english")`` or ``t("Done", "")`` shipped an
untranslated line with no red gate. This module scans every ``.js`` file under
``core/janus/web/`` and names ``file:line`` for each call that does not carry
two non-empty string literals.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "core" / "janus" / "web"
QUOTES = "\"'`"

# One pass over the source: comments and string literals are consumed first, so
# a ``t()`` that only appears inside one is never read as a call. A call is the
# translator name (`t` app-wide, `ct` in the chart modules) at a word boundary,
# with the member form (`x.t(`) and longer identifiers (`format(`) excluded.
LITERAL = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")
TOKEN = re.compile(
    r"//[^\n]*|/\*.*?\*/|" + LITERAL.pattern + r"|(?<![A-Za-z0-9_$.])(?P<call>t|ct)\s*\(",
    re.DOTALL,
)

# Line-scoped, never file-scoped: a violation one line below an exempt line is
# still reported, so an exemption cannot grow into a blanket skip.
EXEMPT = {
    "core/janus/web/i18n.js:34": (
        "definition of translator(): returns the (en, zh) closure, so the helper "
        "defines the pair instead of calling it"
    )
}


class Broken(NamedTuple):
    """A translator call that cannot serve both readings."""

    key: str
    word: str
    arguments: tuple[str, ...]

    @property
    def message(self) -> str:
        detail = (
            f"{len(self.arguments)} argument(s), expected 2"
            if len(self.arguments) != 2
            else "an argument is not a non-empty string literal"
        )
        return f"{self.key}: {self.word}({', '.join(self.arguments)}) has {detail}"


def _arguments(text: str, index: int) -> list[str]:
    """Split the call whose ``(`` is at ``index``."""

    parts, start, depth, index = [], index + 1, 0, index + 1
    while index < len(text):
        char = text[index]
        if char in QUOTES:
            literal = LITERAL.match(text, index)
            index = literal.end() if literal else index + 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if char == ")" and depth == 0:
                tail = text[start:index].strip()
                return parts + ([tail] if tail else [])
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
        index += 1
    raise ValueError("unbalanced argument list")


def _literal(argument: str) -> str | None:
    """Return the body of a non-empty string literal, else ``None``."""

    if len(argument) < 2 or argument[0] not in QUOTES or argument[-1] != argument[0]:
        return None
    body = argument[1:-1]
    return body if body.strip() else None


def calls(text: str) -> list[tuple[int, str, list[str]]]:
    """Every ``(line, name, arguments)`` translator call in ``text``."""

    return [
        (
            text.count("\n", 0, match.start()) + 1,
            match.group("call"),
            _arguments(text, match.end() - 1),
        )
        for match in TOKEN.finditer(text)
        if match.group("call")
    ]


def violations(path: Path, text: str | None = None) -> list[Broken]:
    """Every incomplete pair in one console module."""

    source = path.read_text(encoding="utf-8") if text is None else text
    try:
        name = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        name = path.as_posix()
    broken = []
    for line, word, arguments in calls(source):
        item = Broken(f"{name}:{line}", word, tuple(arguments))
        if item.key not in EXEMPT and not (
            len(arguments) == 2 and all(_literal(argument) for argument in arguments)
        ):
            broken.append(item)
    return broken


def bundle_violations(root: Path = WEB_ROOT) -> list[Broken]:
    return [item for path in sorted(root.rglob("*.js")) for item in violations(path)]


def test_every_console_pair_carries_both_readings() -> None:
    modules = sorted(WEB_ROOT.rglob("*.js"))
    broken = bundle_violations()

    assert sum(len(calls(path.read_text(encoding="utf-8"))) for path in modules) > 300
    assert [item.message for item in broken] == []


@pytest.mark.parametrize(
    ("injected", "reason"),
    [
        ('t("only english");\n', "1 argument(s), expected 2"),
        ('ct("Empty", "");\n', "an argument is not a non-empty string literal"),
        ("const zhLabel = 'x';\nt('Computed', zhLabel);\n", "an argument is not a non-empty"),
        ("t('One', 'Two', 'Three');\n", "3 argument(s), expected 2"),
    ],
)
def test_checker_rejects_known_bad_pairs(tmp_path: Path, injected: str, reason: str) -> None:
    path = tmp_path / "sample.js"
    path.write_text('const label = t("Done", "完成");\n' + injected, encoding="utf-8")

    report = violations(path)

    assert len(report) == 1, [item.message for item in report]
    assert reason in report[0].message
    assert report[0].key.startswith(path.as_posix() + ":")


def test_comments_and_strings_are_not_call_sites(tmp_path: Path) -> None:
    source = "\n".join(
        [
            '// t("only english")',
            '/* ct("still a comment") */',
            "const marker = 't(\"in a string\")';",
            't("Done", "完成");',
        ]
    )
    path = tmp_path / "sample.js"
    path.write_text(source, encoding="utf-8")

    assert violations(path) == []


def test_exemption_is_the_helper_definition_only(tmp_path: Path) -> None:
    i18n_js = (WEB_ROOT / "i18n.js").read_text(encoding="utf-8")
    path = tmp_path / "i18n.js"
    path.write_text(i18n_js + '\nexport const label = t("only english");\n', encoding="utf-8")
    lines = (REPO_ROOT / "core/janus/web/i18n.js").read_text(encoding="utf-8").splitlines()

    report = violations(path)

    assert "function translator(" in lines[33]
    assert len(EXEMPT) == 1
    assert len(report) == 1 and report[0].message.endswith("1 argument(s), expected 2")
