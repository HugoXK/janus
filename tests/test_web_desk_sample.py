"""Fixture values on the desk carry their own provenance (#865).

The desk falls back to the contract fixture when a panel is not materialized.
The banner explains the fallback, but the KPI row and the cards sit below it:
a reader can scroll past the banner and take ``risk-on / 62% / 16.8`` for this
store's market state. This module pins the per-value marker instead.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def _overview() -> str:
    start = APP.index("function renderOverview")
    end = APP.index("\nfunction ", start + 1)
    return APP[start:end]


def test_desk_kpi_marks_a_fixture_value_and_not_a_stored_one() -> None:
    kpi = _function("deskKpi")
    assert "sample = false" in kpi
    assert 'class: "sample-chip"' in kpi
    assert 't("sample", "示例")' in kpi
    # The chip is attached to the label, so it moves with the value.
    assert 'el("p", { class: "kicker", text: label })' in kpi
    assert 'style="' not in kpi


def _kpi_call(overview: str, label: str) -> str:
    for part in overview.split("deskKpi(")[1:]:
        if label in part:
            return part[: part.index("\n    ),")]
    raise AssertionError(f"no deskKpi call for {label}")


def test_every_market_kpi_passes_the_market_sample_flag() -> None:
    overview = _overview()
    for label in ('t("regime", "状态")', 't("breadth", "广度")', 't("volatility", "波动")'):
        assert "data.marketSample" in _kpi_call(overview, label), label
    # A stored count never inherits the fixture flag.
    for label in ('t("calibration", "校准")', 't("coverage", "覆盖")'):
        assert "data.marketSample" not in _kpi_call(overview, label), label


def test_desk_cards_mark_their_fixture_and_drop_the_materialization_claim() -> None:
    card = _function("deskCard")
    assert "sample = false" in card
    assert 'class: "sample-chip"' in card

    overview = _overview()

    def card_for(title: str) -> str:
        for part in overview.split("deskCard(")[1:]:
            if title in part:
                return part[: part.index("\n  });")]
        raise AssertionError(f"no deskCard for {title}")

    situation = card_for('t("Situation", "态势")')
    assert "sample: data.marketSample" in situation
    assert "Contract fixture, not stored data." in situation
    # The materialization sentence survives only as the non-fixture branch.
    assert "Index levels are the materialization's own values" in situation
    assert situation.index("Contract fixture, not stored data.") < situation.index(
        "Index levels are the materialization's own values"
    )

    rotation = card_for('t("Sector map", "行业地图")')
    assert "sample: data.sectorSample" in rotation


def test_the_masthead_status_marks_a_fixture_regime() -> None:
    overview = _function("loadOverview")
    assert "market.sample" in overview
    assert "regimeText" in overview
    # The chip text and the status prefix are the same literal reading.
    assert 't("sample", "示例")' in overview
    assert "`${t(\"sample\", \"示例\")} · ${regime}`" in overview
