"""Text IO names its encoding (#381 follow-up).

`Path.read_text()` / `Path.write_text()` without `encoding=` use the locale's
default, so a UTF-8 payload with a non-ASCII byte reads differently on a
`LANG=C` runner or a `cp1252` host. The review of `#468` listed eleven such
readers; this test is the net that stops the twelfth, and the sweep in the same
PR is what it protects.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXT_CALLS = ("read_text", "write_text")


def bare_text_calls(source: str, *, filename: str = "<string>") -> list[str]:
    """Every `read_text`/`write_text` call in ``source`` that omits `encoding=`."""

    tree = ast.parse(source, filename=filename)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in TEXT_CALLS:
            continue
        if any(keyword.arg == "encoding" for keyword in node.keywords):
            continue
        found.append(f"{node.func.attr}() at line {node.lineno}")
    return found


def scan_core(root: Path = ROOT / "core") -> list[str]:
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for problem in bare_text_calls(
            path.read_text(encoding="utf-8"), filename=str(path)
        ):
            problems.append(f"{path.relative_to(ROOT)}: {problem}")
    return problems


def test_scanner_flags_a_bare_reader() -> None:
    assert bare_text_calls('payload = Path(path).read_text()\n') == [
        "read_text() at line 1"
    ]


def test_scanner_flags_a_bare_writer() -> None:
    source = 'target.write_text("x")\n'
    assert bare_text_calls(source) == ["write_text() at line 1"]


def test_scanner_accepts_an_explicit_encoding() -> None:
    source = 'Path(path).read_text(encoding="utf-8")\ntarget.write_text("x", encoding="utf-8")\n'
    assert bare_text_calls(source) == []


def test_every_text_write_in_core_names_its_encoding() -> None:
    """The regression net: a new bare reader fails here, not on a `LANG=C` runner."""

    assert scan_core() == []
