"""The pandas major is part of the numeric contract (#693).

Eleven ``pct_change()`` call sites inherit pandas' gap policy, so the major that
chooses that policy has to be a decision, not whatever the resolver fetched.
The test reads the ceiling from ``pyproject.toml`` and compares it with the
installed major.
"""

from __future__ import annotations

import re
import tomllib
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pandas_requirement() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for requirement in data["project"]["dependencies"]:
        if requirement.startswith("pandas"):
            return requirement
    raise AssertionError("pyproject.toml has no pandas dependency")


def _ceiling(requirement: str) -> int:
    match = re.search(r"<\s*(\d+)(?:\.\d+)*", requirement)
    if match is None:
        raise AssertionError(
            f"pandas requirement {requirement!r} has no upper bound; the next "
            "major would change the suite's numbers without a commit"
        )
    return int(match.group(1))


def test_the_installed_pandas_major_is_the_one_the_ceiling_caps() -> None:
    requirement = _pandas_requirement()
    ceiling = _ceiling(requirement)
    installed = version("pandas")
    major = int(installed.split(".", 1)[0])
    assert major == ceiling - 1, (
        f"installed pandas {installed} is major {major}, but {requirement!r} "
        f"caps the suite at major {ceiling - 1} (bound <{ceiling}); pin or "
        "migrate the pct_change() call sites deliberately"
    )
