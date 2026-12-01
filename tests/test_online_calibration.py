"""Decay-weighted online calibration and drift alarms (#130).

The module tests pin the half-life weight, the effective sample size, the
weighted Platt direction, and the cohort alarm on stated fixtures. The service
and CLI tests use a 40-prediction ledger whose newest cohort is deliberately
miscalibrated so the alarm fires deterministically.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.forecast.online_calibration import (
    ONLINE_CALIBRATION_VERSION,
    InsufficientOnlineCalibration,
    InvalidOnlineSample,
    OnlineSample,
    calibrate_online,
    decay_weight,
    detect_drift,
    fit_weighted,
)
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 1, 27, tzinfo=timezone.utc)
BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _sample(
    probability: float,
    outcome: int,
    days_ago: float,
    *,
    regime: str = "",
    prediction_id: str = "",
) -> OnlineSample:
    return OnlineSample(
        probability=probability,
        outcome=outcome,
        resolved_at=AS_OF - timedelta(days=days_ago),
        regime=regime,
        prediction_id=prediction_id,
    )


def _correct(days_ago: float, *, regime: str = "", identifier: str = "") -> OnlineSample:
    up = int(days_ago) % 2 == 0
    return _sample(
        0.9 if up else 0.1,
        1 if up else 0,
        days_ago,
        regime=regime,
        prediction_id=identifier,
    )


def _wrong(days_ago: float, *, regime: str = "", identifier: str = "") -> OnlineSample:
    up = int(days_ago) % 2 == 0
    return _sample(
        0.9 if up else 0.1,
        0 if up else 1,
        days_ago,
        regime=regime,
        prediction_id=identifier,
    )


def test_decay_weight_halves_every_half_life() -> None:
    assert decay_weight(AS_OF, AS_OF, 90.0) == pytest.approx(1.0)
    assert decay_weight(AS_OF - timedelta(days=90), AS_OF, 90.0) == pytest.approx(0.5)
    assert decay_weight(AS_OF - timedelta(days=180), AS_OF, 90.0) == pytest.approx(0.25)
    assert decay_weight(AS_OF - timedelta(days=45), AS_OF, 90.0) == pytest.approx(
        2.0**-0.5
    )


def test_weighted_platt_improves_brier_and_is_monotone() -> None:
    samples = [
        _sample(0.9, 1, 0.0, prediction_id=f"up-{index}")
        for index in range(10)
    ] + [
        _sample(0.1, 0, 0.0, prediction_id=f"down-{index}")
        for index in range(10)
    ]
    calibration = fit_weighted(samples, as_of=AS_OF, half_life_days=90.0)

    assert calibration.samples == 20
    assert calibration.effective_samples == pytest.approx(20.0)
    assert calibration.weighted_brier_after <= calibration.weighted_brier_before
    assert calibration.a > 0.0
    assert calibration.transform(0.9) > 0.5
    assert calibration.transform(0.1) < 0.5
    assert calibration.to_dict()["version"] == ONLINE_CALIBRATION_VERSION


def test_effective_sample_size_fails_closed_after_decay() -> None:
    samples = [_correct(float(index), identifier=str(index)) for index in range(20)]
    with pytest.raises(InsufficientOnlineCalibration, match="effective sample size"):
        fit_weighted(
            samples,
            as_of=AS_OF,
            half_life_days=10.0,
            min_effective=20.0,
        )


def test_as_of_cut_is_applied_and_reported() -> None:
    samples = [
        _correct(float(index), identifier=f"p-{index:02d}") for index in range(25)
    ]
    samples.extend(
        _correct(-float(index), identifier=f"future-{index}") for index in range(1, 6)
    )

    report = calibrate_online(
        samples, as_of=AS_OF, half_life_days=90.0, min_effective=5.0
    )

    assert report.samples == 25
    assert report.excluded_after_as_of == 5
    assert all(
        not identifier.startswith("future") for identifier in report.provenance
    )


def test_drift_alarm_fires_on_a_miscalibrated_recent_cohort() -> None:
    samples = [
        _correct(400.0 + index, identifier=f"old-{index}") for index in range(12)
    ] + [_wrong(30.0 + index, identifier=f"new-{index}") for index in range(12)]

    report = detect_drift(samples, as_of=AS_OF, window_days=180.0, threshold=0.05)
    assert report.status == "ok"
    assert report.recent_samples == 12
    assert report.reference_samples == 12
    assert report.recent_brier == pytest.approx(0.81)
    assert report.reference_brier == pytest.approx(0.01)
    assert report.delta == pytest.approx(0.8)
    assert report.alarm is True

    high_threshold = detect_drift(
        samples, as_of=AS_OF, window_days=180.0, threshold=0.9
    )
    assert high_threshold.alarm is False


def test_drift_with_a_missing_cohort_is_explicit() -> None:
    report = detect_drift(
        [_correct(30.0 + index, identifier=str(index)) for index in range(5)],
        as_of=AS_OF,
        window_days=180.0,
        min_effective=10.0,
    )
    assert report.status == "insufficient_cohorts"
    assert report.alarm is False
    assert "reference(0 < 10)" in report.reason


def test_regime_slices_fit_or_report_a_reason() -> None:
    samples = [
        _correct(30.0 + index, regime="risk-on", identifier=f"on-{index}")
        for index in range(20)
    ] + [
        _correct(30.0 + index, regime="risk-off", identifier=f"off-{index}")
        for index in range(3)
    ]

    report = calibrate_online(
        samples, as_of=AS_OF, half_life_days=90.0, min_effective=10.0
    )

    assert report.pooled is not None
    assert list(report.by_regime) == ["risk-off", "risk-on"]
    assert report.by_regime["risk-on"].status == "ok"
    assert report.by_regime["risk-on"].calibration is not None
    assert report.by_regime["risk-off"].status == "insufficient_data"
    assert "effective sample size" in report.by_regime["risk-off"].reason


def test_report_is_deterministic_under_shuffle() -> None:
    samples = [
        (_wrong if index % 7 == 0 else _correct)(
            float(index * 3), identifier=f"p-{index:02d}"
        )
        for index in range(30)
    ]
    shuffled = [samples[index] for index in (3, 19, 0, 28, 7, 14, 1, 25, 9, 11,
                                             5, 26, 2, 17, 8, 22, 13, 4, 29, 6,
                                             21, 10, 27, 15, 12, 23, 16, 18, 24, 20)]

    first = calibrate_online(
        samples, as_of=AS_OF, half_life_days=45.0, min_effective=5.0
    )
    second = calibrate_online(
        shuffled, as_of=AS_OF, half_life_days=45.0, min_effective=5.0
    )

    assert first.to_dict() == second.to_dict()


def test_invalid_inputs_are_typed_errors() -> None:
    with pytest.raises(InvalidOnlineSample, match="probability"):
        OnlineSample(probability=1.5, outcome=1, resolved_at=AS_OF)
    with pytest.raises(InvalidOnlineSample, match="outcome"):
        OnlineSample(probability=0.5, outcome=2, resolved_at=AS_OF)
    with pytest.raises(InvalidOnlineSample, match="timezone-aware"):
        OnlineSample(
            probability=0.5, outcome=1, resolved_at=datetime(2026, 1, 1)
        )
    with pytest.raises(InvalidOnlineSample, match="must not be after as_of"):
        decay_weight(AS_OF + timedelta(days=1), AS_OF, 90.0)
    with pytest.raises(InvalidOnlineSample, match="half_life_days"):
        decay_weight(AS_OF, AS_OF, 0.0)
    with pytest.raises(InvalidOnlineSample, match="prior_weight"):
        fit_weighted(
            [_correct(0.0)], as_of=AS_OF, half_life_days=90.0, prior_weight=-1.0
        )
    with pytest.raises(InsufficientOnlineCalibration, match="no settled samples"):
        fit_weighted([], as_of=AS_OF, half_life_days=90.0)


def _settled_store(count: int = 40, path: str = ":memory:") -> JanusStore:
    store = JanusStore(path)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=BASE,
    )
    ledger = PredictionLedger(store)
    for index in range(count):
        up = index % 2 == 0
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction" if index % 2 == 0 else "up",
            horizon="1M",
            as_of=BASE,
            model_version="logit-v1",
            features_hash="features",
            probability=0.9 if up else 0.1,
        )
        # The newest twelve predictions are wrong on purpose so the drift
        # alarm is a deterministic fact of the fixture.
        correct = index < 28
        score = 1.0 if up == correct else 0.0
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=BASE + timedelta(days=10 * index),
            score=score,
        )
    return store


def test_service_fits_pooled_and_regime_calibration_with_provenance() -> None:
    payload = JanusService(_settled_store()).online_calibration_report(
        AS_OF,
        min_effective=5.0,
        drift_window_days=120.0,
        regime_resolver=lambda prediction: prediction.target,
    )

    assert payload["status"] == "ok"
    assert payload["version"] == ONLINE_CALIBRATION_VERSION
    assert payload["samples"] == 40
    assert payload["skipped"] == 0
    assert payload["excluded_after_as_of"] == 0
    assert payload["pooled"]["samples"] == 40
    assert payload["pooled"]["effective_samples"] > 5.0
    assert set(payload["by_regime"]) == {"direction", "up"}
    assert payload["by_regime"]["direction"]["status"] == "ok"
    assert payload["by_regime"]["up"]["status"] == "ok"
    assert payload["drift"]["status"] == "ok"
    assert payload["drift"]["recent_samples"] == 12
    assert payload["drift"]["reference_samples"] == 28
    assert payload["drift"]["alarm"] is True
    assert len(payload["provenance"]["prediction_ids"]) == 40
    assert payload["limitations"]


def test_service_as_of_cut_and_skipped_counts_are_explicit() -> None:
    store = _settled_store()
    ledger = PredictionLedger(store)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=BASE,
    )
    unscored = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=BASE,
        model_version="logit-v1",
        features_hash="features",
        probability=0.5,
    )
    ledger.settle(
        unscored.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=BASE,
        score=0.5,
    )

    payload = JanusService(store).online_calibration_report(
        BASE + timedelta(days=200), min_effective=5.0
    )

    assert payload["samples"] == 21
    assert payload["excluded_after_as_of"] == 19
    assert payload["skipped"] == 1
    assert payload["drift"]["status"] == "insufficient_cohorts"


def test_service_without_any_settled_predictions_is_insufficient() -> None:
    payload = JanusService(JanusStore(":memory:")).online_calibration_report(AS_OF)

    assert payload["status"] == "insufficient_data"
    assert payload["pooled"] is None
    assert payload["samples"] == 0
    assert payload["by_regime"] == {}


def test_cli_json_and_text_expose_the_same_report(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _settled_store(path=str(db)).close()

    json_result = runner.invoke(
        app,
        [
            "calibration",
            "--as-of",
            AS_OF.isoformat(),
            "--min-effective",
            "5",
            "--drift-window-days",
            "120",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert payload["status"] == "ok"
    assert payload["drift"]["alarm"] is True

    text_result = runner.invoke(
        app,
        [
            "calibration",
            "--as-of",
            AS_OF.isoformat(),
            "--min-effective",
            "5",
            "--drift-window-days",
            "120",
            "--db",
            str(db),
        ],
    )
    assert text_result.exit_code == 0, text_result.output
    assert "pooled: effective=" in text_result.output
    assert "alarm=ALARM" in text_result.output


def test_cli_insufficient_data_exits_one(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    JanusStore(str(db)).close()

    result = runner.invoke(
        app, ["calibration", "--as-of", AS_OF.isoformat(), "--db", str(db)]
    )

    assert result.exit_code == 1
    assert "pooled: insufficient_data" in result.output


def test_cli_naive_as_of_is_rejected_before_opening_the_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        ["calibration", "--as-of", "2026-01-27T00:00:00", "--db", str(db)],
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output
    assert not db.exists()



def _case_samples(case: str) -> list[OnlineSample]:
    if case == "empty":
        return []
    if case == "after_as_of":
        return [_sample(0.6, 1, -1.0)]  # resolved after as_of
    return [_sample(0.7, 1, 5.0), _sample(0.4, 0, 3.0), _sample(0.6, 1, 1.0)]

@pytest.mark.parametrize("bad", [-5.0, 0.0, float("nan"), float("inf")])
@pytest.mark.parametrize("case", ["empty", "after_as_of", "populated"])
def test_half_life_is_validated_before_the_as_of_cut(bad: float, case: str) -> None:
    # The fit only runs on a non-empty selection, so an invalid half-life used
    # to be echoed back into the report instead of refused — including on the
    # "no data yet" path, which must not double as a validation bypass.
    with pytest.raises(InvalidOnlineSample) as excinfo:
        calibrate_online(_case_samples(case), as_of=AS_OF, half_life_days=bad)
    assert "half_life_days" in str(excinfo.value)


@pytest.mark.parametrize("bad", [-5.0, 0.0, float("nan"), float("inf")])
@pytest.mark.parametrize("case", ["empty", "after_as_of", "populated"])
def test_min_effective_is_validated_before_the_as_of_cut(bad: float, case: str) -> None:
    with pytest.raises(InvalidOnlineSample) as excinfo:
        calibrate_online(_case_samples(case), as_of=AS_OF, min_effective=bad)
    assert "min_effective" in str(excinfo.value)


def test_an_empty_selection_still_reports_no_data_rather_than_an_error() -> None:
    report = calibrate_online(_case_samples("after_as_of"), as_of=AS_OF)
    assert report.samples == 0
    assert report.pooled is None
    assert report.by_regime == {}
    assert report.excluded_after_as_of == 1
