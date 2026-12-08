"""The loader's environment surface is documented, and stays documented (#691).

The test extracts every ``pick("<key>", "JANUS_<NAME>", ...)`` call from the
loader and asserts that each name appears in both READMEs. A new environment
variable is therefore a documentation diff, not a silent gap. ``JANUS_CONFIG``
is read before ``pick`` and is pinned alongside them.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PICK = re.compile(r'pick\(\s*"[^"]+"\s*,\s*"(JANUS_[A-Z_]+)"')
EXPECTED = {"JANUS_HOME", "JANUS_DB", "JANUS_TIMEZONE", "JANUS_LOG_LEVEL", "JANUS_DSN"}


def _loader_names() -> set[str]:
    text = (ROOT / "core" / "janus" / "config.py").read_text(encoding="utf-8")
    names = set(PICK.findall(text))
    assert "JANUS_CONFIG" in text
    return names | {"JANUS_CONFIG"}


def test_every_loader_variable_is_in_both_readmes() -> None:
    names = _loader_names()
    assert EXPECTED <= names
    for readme in ("README.md", "README.zh.md"):
        text = (ROOT / readme).read_text(encoding="utf-8")
        missing = sorted(name for name in names if name not in text)
        assert not missing, f"{readme} does not name: {missing}"


def test_the_two_tables_have_the_same_rows() -> None:
    def rows(readme: str) -> list[str]:
        text = (ROOT / readme).read_text(encoding="utf-8")
        return [line for line in text.splitlines() if line.startswith("| `JANUS_")]

    english = rows("README.md")
    chinese = rows("README.zh.md")
    assert len(english) == len(chinese)
    for line in english:
        name = line.split("`")[1]
        assert any(name in row for row in chinese)


def test_the_precedence_is_stated() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "CLI flag wins over the environment" in text
    assert "wins over `config.toml`" in text
