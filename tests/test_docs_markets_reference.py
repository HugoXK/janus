"""The markets API reference names the module's contract and real code."""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any

from janus import markets

PAGE = Path(__file__).resolve().parents[1] / "docs" / "reference" / "markets.md"
IMPORT_LINE = re.compile(r"^from janus\.markets import (?P<names>.+)$", re.MULTILINE)
DOTTED_REFERENCE = re.compile(r"`(janus(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?:\(\))?")


def _page() -> str:
    return PAGE.read_text(encoding="utf-8")


def _documented_names() -> tuple[str, ...]:
    match = IMPORT_LINE.search(_page())
    assert match, "the page no longer shows its `from janus.markets import ...` line"
    names = [part.strip() for part in match.group("names").split(",")]
    return tuple(sorted(name for name in names if name))


def _public_module_names() -> tuple[str, ...]:
    """Public names `janus.markets` defines itself — the contract the page covers."""
    names = []
    for name in dir(markets):
        if name.startswith("_"):
            continue
        value = getattr(markets, name)
        if getattr(value, "__module__", None) == markets.__name__:
            names.append(name)
        elif isinstance(value, dict) and name.isupper():
            names.append(name)
    return tuple(sorted(names))


def _resolve(reference: str) -> Any:
    """Resolve `pkg.mod.attr` by importing the longest importable prefix."""
    parts = reference.split(".")
    module: Any = None
    rest: list[str] = []
    for end in range(len(parts), 0, -1):
        try:
            module = importlib.import_module(".".join(parts[:end]))
        except ImportError:
            continue
        rest = parts[end:]
        break
    if module is None:
        return None
    obj = module
    for part in rest:
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def test_documented_symbols_exist_and_have_their_own_section() -> None:
    body = _page()
    for name in _documented_names():
        assert hasattr(markets, name), f"janus.markets no longer exports {name}"
        assert f"## `{name}`" in body, f"{name} has no section of its own in {PAGE.name}"


def test_the_page_documents_the_whole_public_contract() -> None:
    # Both sides are derived, so neither can drift silently: a new public symbol on
    # the module, or a name the page documents that the module does not define.
    assert _documented_names() == _public_module_names()


def test_every_dotted_janus_reference_on_the_page_exists() -> None:
    references = DOTTED_REFERENCE.findall(_page())
    assert references, f"{PAGE.name} no longer points at the code it documents"
    for reference in references:
        assert _resolve(reference) is not None, f"{reference} does not exist"
