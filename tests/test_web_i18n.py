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

# One pass over the source: comments and literal bodies are blanked first, so a
# ``t()`` that only appears inside one is never read as a call. A call is the
# translator name (`t` app-wide, `ct` in the chart modules) at a word boundary,
# with the member form (`x.t(`) and longer identifiers (`format(`) excluded.
LITERAL = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")
TOKEN = re.compile(r"(?<![A-Za-z0-9_$.])(?P<call>t|ct)\s*\(")

# Line-scoped, never file-scoped: a violation one line below an exempt line is
# still reported, so an exemption cannot grow into a blanket skip. An entry must
# name a live call site: a dead exemption hides nothing and is not kept (#675 W1).
EXEMPT: dict[str, str] = {}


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


def _quoted_end(text: str, index: int) -> int:
    """Index just past the quoted run starting at ``index`` (a quote character)."""

    quote, index = text[index], index + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        index += 1
        if char == quote:
            return index
    return len(text)


def _mask(text: str) -> str:
    """Blank comments and literal bodies, keeping every offset in place.

    A template literal is not one literal span: its ``${...}`` interpolations
    hold code, and a ``t()``/``ct()`` there is a real call site (#675 B1 — the
    console carries 18 of them). So the interpolation is scanned as code while
    the literal chunks around it, and any literal nested inside it, are blanked.
    Newlines survive the blanking so line numbers computed on the masked text
    are the source's own.
    """

    out = list(text)

    def blank(start: int, end: int) -> None:
        for index in range(start, min(end, len(text))):
            if text[index] != "\n":
                out[index] = " "

    def code(index: int, until: int, nested: bool) -> int:
        depth = 0
        while index < until:
            char = text[index]
            if char == "/" and text.startswith("//", index):
                end = text.find("\n", index)
                end = until if end == -1 or end > until else end
                blank(index, end)
                index = end
            elif char == "/" and text.startswith("/*", index):
                end = text.find("*/", index + 2)
                end = until if end == -1 or end + 2 > until else end + 2
                blank(index, end)
                index = end
            elif char in "\"'":
                end = _quoted_end(text, index)
                blank(index, end)
                index = end
            elif char == "`":
                index = template(index + 1, until)
            elif nested and char == "{":
                depth += 1
                index += 1
            elif nested and char == "}":
                if depth == 0:
                    return index
                depth -= 1
                index += 1
            else:
                index += 1
        return until

    def template(index: int, until: int) -> int:
        while index < until:
            char = text[index]
            if char == "\\":
                blank(index, index + 2)
                index += 2
            elif char == "`":
                return index + 1
            elif char == "$" and text.startswith("${", index):
                blank(index, index + 2)
                index = code(index + 2, until, nested=True) + 1
            else:
                blank(index, index + 1)
                index += 1
        return until

    code(0, len(text), nested=False)
    return "".join(out)


def calls(text: str) -> list[tuple[int, str, list[str]]]:
    """Every ``(line, name, arguments)`` translator call in ``text``."""

    masked = _mask(text)
    return [
        (
            text.count("\n", 0, match.start()) + 1,
            match.group("call"),
            _arguments(text, match.end() - 1),
        )
        for match in TOKEN.finditer(masked)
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


def test_calls_inside_template_interpolations_are_call_sites(tmp_path: Path) -> None:
    """``${...}`` is code, not literal text (#675 B1)."""

    source = "\n".join(
        [
            'const done = t("Done", "完成");',
            'const probe = `${ct("only english")}`;',
        ]
    )
    path = tmp_path / "sample.js"
    path.write_text(source, encoding="utf-8")

    report = violations(path)

    assert len(report) == 1, [item.message for item in report]
    assert "only english" in report[0].message
    assert report[0].key.endswith(":2")


def test_literal_text_inside_a_template_is_not_a_call_site(tmp_path: Path) -> None:
    source = "\n".join(
        [
            'const shown = `t("only english")`;',
            'const nested = `${`ct("also literal")`}`;',
            'const real = `${ct("at", "时点")}`;',
        ]
    )
    path = tmp_path / "sample.js"
    path.write_text(source, encoding="utf-8")

    assert [item.message for item in violations(path)] == []


def test_exemptions_name_live_call_sites_and_stay_line_scoped(
    tmp_path: Path,
) -> None:
    i18n_js = (WEB_ROOT / "i18n.js").read_text(encoding="utf-8")
    for key in EXEMPT:
        name, _, line = key.rpartition(":")
        module = (REPO_ROOT / name).read_text(encoding="utf-8")
        called = {f"{name}:{number}" for number, _, _ in calls(module)}
        assert key in called, f"dead exemption: {key}"

    path = tmp_path / "i18n.js"
    probe = 'export const label = t("only english");'
    source = i18n_js + "\n" + probe + "\n"
    path.write_text(source, encoding="utf-8")
    report = violations(path)

    assert len(report) == 1 and report[0].message.endswith("1 argument(s), expected 2")
    assert report[0].key == f"{path.as_posix()}:{len(source.splitlines())}"
