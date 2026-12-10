from __future__ import annotations

from pathlib import Path

import pytest

WATCHLISTS = Path(__file__).resolve().parents[1] / "examples" / "watchlists"


@pytest.mark.parametrize("name", ["us.txt", "hk.txt", "cn.txt"])
def test_sample_watchlist_has_unique_non_comment_symbols(name: str) -> None:
    lines = [
        line.strip()
        for line in (WATCHLISTS / name).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert len(lines) >= 3
    assert len(lines) == len(set(lines))
    assert all(" " not in symbol for symbol in lines)
