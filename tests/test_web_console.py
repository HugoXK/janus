"""The console's empty coverage and stock-panel chooser (#845).

There is no browser in the Python suite, so this module pins the source-level
decisions: the desk offers only entities the store can actually answer for, and
the stock panel asks for an entity before it issues a request that the contract
refuses.

Rebased onto ``main`` with ``#837`` killed, so this file is the re-homed test
home for this PR rather than ``tests/test_web_first_run.py`` (a ``#837`` file
that does not exist on ``main``).
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def test_empty_watchlist_suggests_only_entities_with_visible_rows() -> None:
    body = _function("renderOverview")

    assert "visibleEntitySuggestions(entityRows)" in body
    assert '"ACME"' not in body
    assert '"NVDA"' not in body
    assert "janus quickstart --real" in body


def test_stock_panel_asks_for_an_entity_before_reading() -> None:
    body = _function("openPanel")

    assert "loadStockChooser" in body
    # The empty selection is a prompt, not a request: the route refuses a
    # missing entity_id with 400, and a Retry button cannot fix that.
    assert "if (!chosenEntity)" in body
    assert body.index("if (!chosenEntity)") < body.index("/api/panels/${id}")


def test_stock_chooser_lists_only_visible_non_panel_entities() -> None:
    body = _function("loadStockChooser")

    assert "panel:" in body
    assert "observations" in body
    assert "state.panelEntity = select.value" in body
    assert "openPanel(\"stock\")" in body
