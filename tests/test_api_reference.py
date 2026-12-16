"""The API reference is generated from the tree, and the gate proves it (#833).

Two properties are asserted separately, because they fail for different reasons:

* the page and the tree agree (``#60``: generated, not hand-written), which is
  plain text parsing and runs in the default suite;
* the docs job would notice a module that does not exist, which needs
  ``mkdocs`` and is skipped when the docs extra is absent.

The scratch-copy cases are what make this a gate rather than a snapshot: they
run the same parsing over a tree that has been broken on purpose.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "api" / "index.md"
ENTRY = re.compile(r"^::: (?P<module>janus[\w.]*)$", re.MULTILINE)
# `core/janus/mcp/tools` holds data rather than modules, and a dunder name is
# not public even when it is a module.
EXCLUDED_PARTS = {"mcp/tools"}


def public_modules(root: Path) -> list[str]:
    """Every public module under ``root``, dotted, in sorted order."""

    modules = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if any(str(rel).startswith(part + "/") for part in EXCLUDED_PARTS):
            continue
        if any(part.startswith("_") for part in rel.parts):
            continue
        dotted = str(rel.with_suffix("")).replace("/", ".")
        modules.append("janus." + dotted.removesuffix(".__init__"))
    return modules


def documented_modules(page: Path) -> list[str]:
    return ENTRY.findall(page.read_text(encoding="utf-8"))


def drift(root: Path, page: Path) -> tuple[list[str], list[str]]:
    """What the page is missing, and what it lists twice."""

    expected = public_modules(root)
    seen = documented_modules(page)
    missing = [module for module in expected if module not in seen]
    duplicates = sorted({module for module in seen if seen.count(module) > 1})
    return missing, duplicates


def test_page_documents_every_public_module_once() -> None:
    missing, duplicates = drift(ROOT / "core" / "janus", PAGE)
    assert missing == [], (
        "docs/api/index.md has no entry for: "
        f"{', '.join(missing)} -- run `python scripts/gen_api_reference.py`"
    )
    assert duplicates == [], f"docs/api/index.md repeats: {', '.join(duplicates)}"
    assert len(documented_modules(PAGE)) == len(public_modules(ROOT / "core" / "janus"))


def test_the_gate_names_a_module_whose_entry_was_deleted(tmp_path: Path) -> None:
    page = tmp_path / "index.md"
    lines = PAGE.read_text(encoding="utf-8").splitlines()
    victim = documented_modules(PAGE)[0]
    page.write_text(
        "\n".join(line for line in lines if line != f"::: {victim}") + "\n",
        encoding="utf-8",
    )

    missing, _ = drift(ROOT / "core" / "janus", page)
    assert missing == [victim]


def test_the_gate_names_a_module_added_to_the_tree(tmp_path: Path) -> None:
    tree = tmp_path / "janus"
    tree.mkdir()
    (tree / "__init__.py").write_text("", encoding="utf-8")
    (tree / "brand_new.py").write_text('"""A module no page lists."""\n', encoding="utf-8")
    page = tmp_path / "index.md"
    page.write_text("::: janus\n", encoding="utf-8")

    missing, _ = drift(tree, page)
    assert missing == ["janus.brand_new"]


def test_docs_extra_and_plugin_are_declared() -> None:
    """AC1: the extra carries the plugin, and a library install still does not."""

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert any(
        requirement.replace(" ", "").startswith("mkdocstrings[python]>=0.26")
        for requirement in extras["docs"]
    )
    assert not any(
        "mkdocstrings" in requirement for requirement in pyproject["project"]["dependencies"]
    )

    config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    assert re.search(r"^plugins:$", config, re.MULTILINE), "mkdocs.yml has no plugins block"
    assert re.search(r"^\s+- search$", config, re.MULTILINE)
    assert re.search(r"^\s+- mkdocstrings:$", config, re.MULTILINE)
    assert re.search(r"^\s+paths: \[core\]$", config, re.MULTILINE)
    assert '- "API reference": api/index.md' in config


def test_strict_build_refuses_an_unknown_module(tmp_path: Path) -> None:
    """AC5: ``--strict`` is not the only guard, but it must still refuse."""

    pytest.importorskip("mkdocs", reason="mkdocs lives in the docs extra")

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("# home\n", encoding="utf-8")
    (docs / "api").mkdir()
    (docs / "api" / "index.md").write_text("::: janus.no_such_module\n", encoding="utf-8")
    config = tmp_path / "mkdocs.yml"
    config.write_text(
        "\n".join(
            [
                "site_name: scratch",
                "docs_dir: docs",
                "plugins:",
                "  - search",
                "  - mkdocstrings:",
                "      handlers:",
                "        python:",
                "          options:",
                f"            paths: [{ROOT / 'core'}]",
                "",
            ]
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict", "-f", str(config), "-d", str(tmp_path / "site")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
