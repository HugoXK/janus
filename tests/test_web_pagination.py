"""One page at a time for the read views that can outgrow a screen (#856).

There is no browser in the Python suite, so this module pins the source-level
decisions: the coverage table, the belief ledger and the panel value list slice
what they render, the pager reports `x–y of N · page i/j`, and every filter,
search or cut change restarts at page one.

This file is the test home for the pagination behaviour of this PR.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def test_coverage_ledger_and_panel_values_render_one_page_at_a_time() -> None:
    assert "ENTITIES_PAGE_SIZE = 50" in APP
    assert "LEDGER_PAGE_SIZE = 25" in APP
    assert "PANEL_POINTS_PAGE = 60" in APP

    entities = _function("renderEntities")
    assert "filtered.slice(pageStart, pageStart + ENTITIES_PAGE_SIZE)" in entities
    assert "for (const row of pageRows)" in entities
    assert 'label: t("Entity pages", "实体分页")' in entities
    assert "state.entitiesPage = page" in entities
    # Search and the pinned filter restart at page one.
    assert "state.entitiesPage = 0" in entities
    assert "state.entitiesPage = 0" in _function("loadEntities")
    # The pager is only drawn when there is a second page.
    assert "filtered.length > ENTITIES_PAGE_SIZE" in entities

    ledger = _function("renderLedger")
    assert "filtered.slice(pageStart, pageStart + LEDGER_PAGE_SIZE)" in ledger
    assert "for (const thesis of pageRows)" in ledger
    assert 'label: t("Belief pages", "信念分页")' in ledger
    assert "state.ledgerPage = page" in ledger
    assert "filtered.length > LEDGER_PAGE_SIZE" in ledger
    assert "state.ledgerPage = 0" in _function("loadLedger")
    assert "state.ledgerPage = Math.min(Math.max(state.ledgerPage, 0), pageCount - 1)" in ledger

    chart = _function("renderChartCard")
    assert "points.slice(0, PANEL_POINTS_PAGE)" in chart
    assert "points.slice(PANEL_POINTS_PAGE)" in chart
    assert "Show all ${points.length} points" in chart
    assert "显示全部 ${points.length} 个点" in chart
    assert "more.remove()" in chart
    # The native ParentNode.append stringifies null; `more` must only be
    # appended when it exists so no literal "null" text node reaches the figure.
    assert "figure.append(list, more, evidence)" not in chart
    assert "figure.append(list);" in chart
    assert "if (more) figure.append(more);" in chart
    assert "figure.append(evidence);" in chart
    # The page index is clamped against the current page count before slicing,
    # so a shrinking filter cannot strand the reader on an empty page.
    assert "state.entitiesPage = Math.min(Math.max(state.entitiesPage, 0), pageCount - 1)" in entities

    pager = _function("pager")
    assert "disabled: current <= 0" in pager
    assert "disabled: current >= pages - 1" in pager
    assert "page ${current + 1}/${pages}" in pager
    assert "第 ${current + 1}/${pages} 页" in pager
    for name in ("pager", "renderEntities", "renderLedger", "renderChartCard"):
        assert 'style="' not in _function(name)
