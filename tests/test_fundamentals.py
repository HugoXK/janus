from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from typer.testing import CliRunner

from janus.analysis.earnings import (
    EarningsQuality,
    analyze_margins,
    cash_quality,
    cfo_coverage,
    margin_stability,
    quality_hash,
    restatements,
)
from janus.analysis.fundamentals import (
    compute_fundamental_features,
    detect_events,
)
from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore


def _filed(value: date) -> datetime:
    return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)


def _fact(
    obs_id: str,
    concept: str,
    value: float,
    period_end: str,
    filed: str,
    *,
    entity_id: str = "ACME",
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=ObservationKind.fundamental,
        source="sec_edgar",
        published_at=_filed(date.fromisoformat(filed)),
        valid_from=_filed(date.fromisoformat(period_end)),
        value={
            "concept": concept,
            "value": value,
            "period_end": period_end,
            "filed": filed,
            "accn": obs_id,
        },
        raw_hash=f"hash:{obs_id}",
    )


def _seed(store: JanusStore) -> None:
    facts = [
        ("rev-2025", "RevenueFromContractWithCustomerExcludingAssessedTax", 100.0, "2025-12-31", "2026-01-15"),
        ("rev-2024", "RevenueFromContractWithCustomerExcludingAssessedTax", 80.0, "2024-12-31", "2025-01-15"),
        ("gp-2025", "GrossProfit", 40.0, "2025-12-31", "2026-01-15"),
        ("op-2025", "OperatingIncomeLoss", 25.0, "2025-12-31", "2026-01-15"),
        ("ni-2025", "NetIncomeLoss", 20.0, "2025-12-31", "2026-01-15"),
        ("ni-2024", "NetIncomeLoss", 10.0, "2024-12-31", "2025-01-15"),
        ("cfo-2025", "NetCashProvidedByUsedInOperatingActivities", 30.0, "2025-12-31", "2026-01-15"),
        ("assets-2025", "Assets", 200.0, "2025-12-31", "2026-01-15"),
        ("liab-2025", "Liabilities", 100.0, "2025-12-31", "2026-01-15"),
        ("equity-2025", "StockholdersEquity", 100.0, "2025-12-31", "2026-01-15"),
        ("debt-2025", "LongTermDebt", 20.0, "2025-12-31", "2026-01-15"),
        ("eps-2025", "EarningsPerShareDiluted", 2.0, "2025-12-31", "2026-01-15"),
    ]
    for fact in facts:
        store.insert_observation(_fact(*fact))


def test_computes_fixture_ratios_with_provenance() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    report = compute_fundamental_features(
        store, "ACME", datetime(2026, 2, 1, tzinfo=timezone.utc), price=40.0
    )

    assert report.features["revenue"] == 100.0
    assert report.features["gross_margin"] == pytest.approx(0.4)
    assert report.features["operating_margin"] == pytest.approx(0.25)
    assert report.features["net_margin"] == pytest.approx(0.2)
    assert report.features["cash_flow_margin"] == pytest.approx(0.3)
    assert report.features["liabilities_to_assets"] == pytest.approx(0.5)
    assert report.features["debt_to_equity"] == pytest.approx(0.2)
    assert report.features["revenue_growth_yoy"] == pytest.approx(0.25)
    assert report.features["net_income_growth_yoy"] == pytest.approx(1.0)
    assert report.features["pe_ratio"] == pytest.approx(20.0)
    assert report.features["book_value_per_share"] == pytest.approx(10.0)
    assert report.provenance["net_margin"] == ["ni-2025", "rev-2025"]
    assert report.missing == []


def test_restatement_does_not_leak_backwards() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    store.insert_observation(
        _fact(
            "rev-restated",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            120.0,
            "2025-12-31",
            "2026-02-15",
        )
    )

    before = compute_fundamental_features(
        store, "ACME", datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    after = compute_fundamental_features(
        store, "ACME", datetime(2026, 3, 1, tzinfo=timezone.utc)
    )

    assert before.features["revenue"] == 100.0
    assert before.provenance["revenue"] == ["rev-2025"]
    assert after.features["revenue"] == 120.0
    assert after.provenance["revenue"] == ["rev-restated"]
    assert after.features["revenue_growth_yoy"] == pytest.approx(0.5)


def test_missing_facts_are_explicit() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(
        _fact("rev", "Revenues", 10.0, "2025-12-31", "2026-01-15")
    )
    report = compute_fundamental_features(
        store, "ACME", datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert report.features["revenue"] == 10.0
    assert "net_margin" in report.missing
    assert "revenue_growth_yoy" in report.missing


def test_as_of_must_be_timezone_aware() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        compute_fundamental_features(
            JanusStore(":memory:"), "ACME", datetime(2026, 1, 1)
        )


def test_event_flags_carry_observation_ids() -> None:
    def event(obs_id: str, title: str, form: str = "") -> Observation:
        return Observation(
            id=obs_id,
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            value={"title": title, "form": form},
            raw_hash=obs_id,
        )

    events = detect_events(
        [
            event("earn", "ACME reports quarterly results", "10-Q"),
            event("deal", "ACME announces acquisition of BETA"),
            event("suit", "ACME faces a lawsuit"),
            event("insider", "Form 4 insider filing"),
            event("guide", "ACME raises guidance"),
            event("none", "A regular product update"),
        ]
    )
    assert events["earnings"] == ["earn"]
    assert events["m&a"] == ["deal"]
    assert events["litigation"] == ["suit"]
    assert events["insider"] == ["insider"]
    assert events["guidance"] == ["guide"]
    assert "none" not in {item for ids in events.values() for item in ids}


def _news(obs_id: str, title: str, form: str = "") -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.news,
        source="rss",
        published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        value={"title": title, "form": form},
        raw_hash=obs_id,
    )


def test_event_flags_ignore_near_miss_text() -> None:
    events = detect_events(
        [
            _news("courtesy", "A courtesy update for shareholders"),
            _news("courtyard", "The courtyard renovation is complete"),
            _news("probation", "The probation period ends in May"),
            _news("cycle", "Settlement cycle shortens to T+1"),
            _news("probe", "Analysts probe the outlook for margins"),
            _news("results", "Management discussed the results"),
        ]
    )
    assert events == {}


def test_event_flags_require_legal_or_company_context() -> None:
    events = detect_events(
        [
            _news("legal", "ACME discloses a regulatory probe and a settlement agreement"),
            _news("earn", "ACME reports quarterly financial results", "10-Q"),
            _news("guide", "ACME raises its outlook for the fiscal year"),
        ]
    )
    assert events["litigation"] == ["legal"]
    assert events["earnings"] == ["earn"]
    assert events["guidance"] == ["guide"]


def test_non_finite_fact_values_are_treated_as_missing() -> None:
    import json

    store = JanusStore(":memory:")
    store.insert_observation(_fact("rev-nan", "Revenues", float("nan"), "2025-12-31", "2026-01-15"))
    store.insert_observation(_fact("rev-inf", "Revenues", float("inf"), "2025-06-30", "2025-07-15"))
    report = compute_fundamental_features(
        store, "ACME", datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert "revenue" not in report.features
    # The report must stay strictly JSON-serialisable even with a corrupt feed.
    json.dumps(report.to_dict(), allow_nan=False)


def test_period_guard_excludes_later_periods_and_reports_periodless_facts() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(
        _fact("rev-future", "Revenues", 999.0, "2026-06-30", "2026-01-15")
    )
    store.insert_observation(
        Observation(
            id="rev-no-period",
            entity_id="ACME",
            kind=ObservationKind.fundamental,
            source="sec_edgar",
            published_at=_filed(date(2026, 1, 15)),
            valid_from=None,
            value={"concept": "Revenues", "value": 5.0},
            raw_hash="hash:no-period",
        )
    )
    report = compute_fundamental_features(
        store, "ACME", datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert "revenue" not in report.features
    assert report.skipped_period == ["rev-no-period"]
    assert report.to_dict()["skipped_period"] == ["rev-no-period"]


# ---------------------------------------------------------------------------
# Earnings quality: operating cash flow, accruals, and cash conversion
# ---------------------------------------------------------------------------

_QUALITY_AS_OF = datetime(2026, 3, 1, tzinfo=timezone.utc)
_QUALITY_ENTITY = "ACME"
_MAIN_CFO = "NetCashProvidedByUsedInOperatingActivities"
_CONTINUING_CFO = "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"


def _quality_observations(
    *, include_cfo: bool = True, zero_cfo_q1: bool = False
) -> list[Observation]:
    facts: list[tuple[str, str, float, str, str]] = [
        ("rev-q1", "Revenues", 100.0, "2025-03-31", "2025-05-02"),
        ("ni-q1", "NetIncomeLoss", 10.0, "2025-03-31", "2025-05-02"),
        ("rev-q2", "Revenues", 110.0, "2025-06-30", "2025-08-01"),
        ("ni-q2", "NetIncomeLoss", 12.0, "2025-06-30", "2025-08-01"),
        ("rev-q3", "Revenues", 120.0, "2025-09-30", "2025-10-31"),
        ("ni-q3", "NetIncomeLoss", 15.0, "2025-09-30", "2025-10-31"),
        ("rev-q4", "Revenues", 130.0, "2025-12-31", "2026-02-01"),
        ("ni-q4", "NetIncomeLoss", 20.0, "2025-12-31", "2026-02-01"),
    ]
    if include_cfo:
        facts.extend(
            [
                ("cfo-q1", _MAIN_CFO, 0.0 if zero_cfo_q1 else 12.0, "2025-03-31", "2025-05-02"),
                ("cfo-q2", _MAIN_CFO, 15.0, "2025-06-30", "2025-08-01"),
                ("cfo-q4", _MAIN_CFO, 25.0, "2025-12-31", "2026-02-01"),
            ]
        )
    return [
        _fact(obs_id, concept, value, period_end, filed, entity_id=_QUALITY_ENTITY)
        for obs_id, concept, value, period_end, filed in facts
    ]


def _quality(
    observations: list[Observation],
    *,
    as_of: datetime = _QUALITY_AS_OF,
) -> EarningsQuality:
    analysis = analyze_margins(observations, as_of=as_of)
    cash = cash_quality(observations, as_of=as_of, periods=analysis.periods)
    return EarningsQuality(
        entity_id=_QUALITY_ENTITY,
        as_of=as_of,
        periods=analysis.periods,
        excluded=analysis.excluded,
        total_periods=analysis.total_periods,
        stability=margin_stability(analysis.periods),
        restatements=tuple(restatements(observations, as_of=as_of)),
        cash_quality=cash,
        cfo_coverage=cfo_coverage(cash),
    )


def _quality_cli(tmp_path, *args: str):
    store = JanusStore(tmp_path / "janus.db")
    for observation in _quality_observations():
        store.insert_observation(observation)
    return CliRunner().invoke(
        app,
        [
            "fundamentals",
            "quality",
            _QUALITY_ENTITY,
            "--as-of",
            "2026-03-01T00:00:00Z",
            "--db",
            str(tmp_path / "janus.db"),
            *args,
        ],
    )


def test_cash_quality_computes_accruals_and_conversion() -> None:
    observations = _quality_observations()
    analysis = analyze_margins(observations, as_of=_QUALITY_AS_OF)
    rows = cash_quality(observations, as_of=_QUALITY_AS_OF, periods=analysis.periods)

    assert [row.period_end.isoformat() for row in rows] == [
        "2025-03-31",
        "2025-06-30",
        "2025-09-30",
        "2025-12-31",
    ]
    assert rows[0].operating_cash_flow == 12.0
    assert rows[0].accruals == pytest.approx(-2.0)
    assert rows[0].cash_conversion == pytest.approx(1.2)
    assert rows[0].reason is None
    assert rows[1].accruals == pytest.approx(-3.0)
    assert rows[1].cash_conversion == pytest.approx(1.25)
    assert rows[2].operating_cash_flow is None
    assert rows[2].accruals is None
    assert rows[2].cash_conversion is None
    assert rows[2].reason == "operating cash flow missing"
    assert rows[3].accruals == pytest.approx(-5.0)
    assert rows[3].cash_conversion == pytest.approx(1.25)
    assert cfo_coverage(rows) == "3/4"
    assert rows[2].to_dict()["reason"] == "operating cash flow missing"


def test_cash_quality_non_positive_net_income_is_null_with_reason() -> None:
    observations = [
        _fact("rev-1", "Revenues", 100.0, "2025-03-31", "2025-05-02"),
        _fact("ni-1", "NetIncomeLoss", -5.0, "2025-03-31", "2025-05-02"),
        _fact("cfo-1", _MAIN_CFO, 4.0, "2025-03-31", "2025-05-02"),
        _fact("rev-2", "Revenues", 100.0, "2025-06-30", "2025-08-01"),
        _fact("ni-2", "NetIncomeLoss", 0.0, "2025-06-30", "2025-08-01"),
        _fact("cfo-2", _MAIN_CFO, 3.0, "2025-06-30", "2025-08-01"),
        _fact("rev-3", "Revenues", 100.0, "2025-09-30", "2025-10-31"),
        _fact("ni-3", "NetIncomeLoss", 10.0, "2025-09-30", "2025-10-31"),
        _fact("cfo-3", _MAIN_CFO, 20.0, "2025-09-30", "2025-10-31"),
    ]
    analysis = analyze_margins(observations, as_of=_QUALITY_AS_OF)
    rows = cash_quality(observations, as_of=_QUALITY_AS_OF, periods=analysis.periods)

    assert rows[0].accruals == pytest.approx(-9.0)
    assert rows[0].cash_conversion is None
    assert rows[0].reason == "net income non-positive"
    assert rows[1].accruals == pytest.approx(-3.0)
    assert rows[1].cash_conversion is None
    assert rows[1].reason == "net income non-positive"
    assert rows[2].accruals == pytest.approx(-10.0)
    assert rows[2].cash_conversion == pytest.approx(2.0)
    assert rows[2].reason is None


def test_cash_quality_prefers_main_concept_and_falls_back() -> None:
    observations = _quality_observations()
    observations.append(
        _fact(
            "cfo-cont-q4",
            _CONTINUING_CFO,
            28.0,
            "2025-12-31",
            "2026-02-01",
            entity_id=_QUALITY_ENTITY,
        )
    )
    analysis = analyze_margins(observations, as_of=_QUALITY_AS_OF)
    rows = cash_quality(observations, as_of=_QUALITY_AS_OF, periods=analysis.periods)
    assert rows[3].operating_cash_flow == 25.0
    assert rows[3].accruals == pytest.approx(-5.0)

    only_continuing = [item for item in observations if item.id != "cfo-q4"]
    analysis = analyze_margins(only_continuing, as_of=_QUALITY_AS_OF)
    rows = cash_quality(
        only_continuing, as_of=_QUALITY_AS_OF, periods=analysis.periods
    )
    assert rows[3].operating_cash_flow == pytest.approx(28.0)
    assert rows[3].accruals == pytest.approx(-8.0)


def test_zero_reported_cfo_is_used_as_filed_not_fabricated() -> None:
    observations = _quality_observations(zero_cfo_q1=True)
    analysis = analyze_margins(observations, as_of=_QUALITY_AS_OF)
    rows = cash_quality(observations, as_of=_QUALITY_AS_OF, periods=analysis.periods)
    assert rows[0].operating_cash_flow == 0.0
    assert rows[0].accruals == pytest.approx(10.0)
    assert rows[0].cash_conversion == pytest.approx(0.0)
    assert rows[0].reason is None


def test_cfo_restatement_follows_as_of_cut() -> None:
    observations = _quality_observations()
    restated = _fact(
        "cfo-q4-restated",
        _MAIN_CFO,
        40.0,
        "2025-12-31",
        "2026-03-15",
        entity_id=_QUALITY_ENTITY,
    )
    observations.append(restated)

    before = _quality(observations, as_of=datetime(2026, 3, 1, tzinfo=timezone.utc))
    assert before.cash_quality[3].operating_cash_flow == 25.0
    assert before.cash_quality[3].accruals == pytest.approx(-5.0)
    assert before.restatements == ()

    after = _quality(observations, as_of=datetime(2026, 4, 1, tzinfo=timezone.utc))
    assert after.cash_quality[3].operating_cash_flow == 40.0
    assert after.cash_quality[3].accruals == pytest.approx(-20.0)
    assert after.cash_quality[3].cash_conversion == pytest.approx(2.0)
    cfo_rows = [row for row in after.restatements if row.concept == _MAIN_CFO]
    assert len(cfo_rows) == 1
    assert cfo_rows[0].period_end.isoformat() == "2025-12-31"
    assert cfo_rows[0].first_value == 25.0
    assert cfo_rows[0].latest_value == 40.0
    assert cfo_rows[0].delta == pytest.approx(15.0)
    assert cfo_rows[0].pct_delta == pytest.approx(60.0)
    assert cfo_rows[0].first_filed.isoformat() == "2026-02-01"
    assert cfo_rows[0].latest_filed.isoformat() == "2026-03-15"


def test_legacy_data_without_cfo_keeps_margin_rows() -> None:
    observations = _quality_observations(include_cfo=False)
    result = _quality(observations)
    assert len(result.periods) == 4
    assert len(result.cash_quality) == 4
    assert all(row.operating_cash_flow is None for row in result.cash_quality)
    assert all(row.accruals is None for row in result.cash_quality)
    assert all(row.cash_conversion is None for row in result.cash_quality)
    assert all(row.reason == "operating cash flow missing" for row in result.cash_quality)
    assert result.cfo_coverage == "0/4"
    assert result.excluded == ()


def test_quality_hash_is_deterministic_and_covers_cash_quality() -> None:
    observations = _quality_observations()
    result = _quality(observations)
    again = _quality(list(reversed(observations)))
    assert quality_hash(result) == quality_hash(again)

    reversed_cash = EarningsQuality(
        entity_id=result.entity_id,
        as_of=result.as_of,
        periods=result.periods,
        excluded=result.excluded,
        total_periods=result.total_periods,
        stability=result.stability,
        restatements=result.restatements,
        cash_quality=tuple(reversed(result.cash_quality)),
        cfo_coverage=result.cfo_coverage,
    )
    assert quality_hash(reversed_cash) == quality_hash(result)

    changed_cash = list(result.cash_quality)
    changed_cash[0] = changed_cash[0].__class__(
        period_end=changed_cash[0].period_end,
        operating_cash_flow=99.0,
        accruals=changed_cash[0].accruals,
        cash_conversion=changed_cash[0].cash_conversion,
        reason=changed_cash[0].reason,
    )
    moved = EarningsQuality(
        entity_id=result.entity_id,
        as_of=result.as_of,
        periods=result.periods,
        excluded=result.excluded,
        total_periods=result.total_periods,
        stability=result.stability,
        restatements=result.restatements,
        cash_quality=tuple(changed_cash),
        cfo_coverage=result.cfo_coverage,
    )
    assert quality_hash(moved) != quality_hash(result)

    legacy = EarningsQuality(
        entity_id=result.entity_id,
        as_of=result.as_of,
        periods=result.periods,
        excluded=result.excluded,
        total_periods=result.total_periods,
        stability=result.stability,
        restatements=result.restatements,
    )
    assert legacy.cash_quality == ()
    assert legacy.cfo_coverage == "0/0"
    assert quality_hash(legacy) == quality_hash(legacy)


def test_quality_cli_outputs_cash_quality_json_and_text(tmp_path) -> None:
    as_json = _quality_cli(tmp_path, "--json")
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload["cfo_coverage"] == "3/4"
    assert len(payload["cash_quality"]) == 4
    assert payload["cash_quality"][0] == {
        "period_end": "2025-03-31",
        "operating_cash_flow": 12.0,
        "accruals": -2.0,
        "cash_conversion": 1.2,
        "reason": None,
    }
    assert payload["cash_quality"][2]["operating_cash_flow"] is None
    assert payload["cash_quality"][2]["reason"] == "operating cash flow missing"

    text = _quality_cli(tmp_path)
    assert text.exit_code == 0, text.output
    assert "cfo 12.000000 accruals -2.000000 cash_conversion 1.2000000" in text.output
    assert "cfo n/a accruals n/a cash_conversion n/a" in text.output
    assert "cfo_coverage 3/4" in text.output


def test_cli_missing_cfo_exits_zero_but_missing_income_still_exits_three(tmp_path) -> None:
    store = JanusStore(tmp_path / "legacy.db")
    for observation in _quality_observations(include_cfo=False):
        store.insert_observation(observation)
    legacy = CliRunner().invoke(
        app,
        [
            "fundamentals",
            "quality",
            _QUALITY_ENTITY,
            "--as-of",
            "2026-03-01T00:00:00Z",
            "--db",
            str(tmp_path / "legacy.db"),
        ],
    )
    assert legacy.exit_code == 0, legacy.output
    assert "margin_stability" in legacy.output
    assert "cfo_coverage 0/4" in legacy.output

    no_income = [item for item in _quality_observations() if item.id != "ni-q3"]
    store2 = JanusStore(tmp_path / "no-income.db")
    for observation in no_income:
        store2.insert_observation(observation)
    result = CliRunner().invoke(
        app,
        [
            "fundamentals",
            "quality",
            _QUALITY_ENTITY,
            "--as-of",
            "2026-03-01T00:00:00Z",
            "--db",
            str(tmp_path / "no-income.db"),
        ],
    )
    assert result.exit_code == 3, result.output
    assert "NetIncomeLoss missing" in result.output
