"""The desk KPI row must fit the value it exists to show (#859).

The coverage card used to render `"126 entities"` as one 25px mono string in a
1/5-width column whose style is `white-space: nowrap; overflow: hidden;
text-overflow: ellipsis`, so a normal store showed `126 entit…`. The number now
leads, like the other four cards, and the unit moved into the note.
"""

from __future__ import annotations

from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "core/janus/web/app.js").read_text(encoding="utf-8")
CSS = (Path(__file__).resolve().parents[1] / "core/janus/web/app.css").read_text(encoding="utf-8")


def _coverage_card() -> str:
    marker = 't("coverage", "覆盖")'
    start = APP.index(marker)
    # The card ends at the next `deskKpi(` call or the closing of the row.
    end = APP.find("deskKpi(", start)
    return APP[start:end if end != -1 else len(APP)]


def test_coverage_kpi_leads_with_the_bare_count() -> None:
    card = _coverage_card()

    assert 'entityCount === null ? "—" : String(entityCount)' in card
    # The old form joined the number and the unit into the clipped value.
    assert 'entityCount} 个实体' not in card
    assert '${entityCount} ${entityCount' not in card


def test_coverage_unit_and_record_counts_live_in_the_note() -> None:
    card = _coverage_card()

    assert 'entityCount === 1 ? "entity" : "entities"' in card
    assert "条信念" in card and "个概率" in card
    assert "theses" in card and "probabilities" in card


def test_kpi_values_stay_single_line_but_coverage_needs_no_ellipsis() -> None:
    # Other KPIs are short; the coverage number is the long one, and it is now
    # only digits, so the ellipsis guard no longer eats the unit.
    assert "text-overflow: ellipsis" in CSS
    card = _coverage_card()
    assert "text-overflow" not in card
    assert 'style="' not in card
