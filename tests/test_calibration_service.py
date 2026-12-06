from __future__ import annotations

from datetime import datetime, timezone

import pytest

from janus.forecast.calibration import (
    brier_score,
    expected_calibration_error,
    reliability_curve,
)
from janus.forecast.calibration_service import (
    CalibrationService,
    IsotonicCalibrator,
    PlattCalibrator,
)
from janus.forecast.ledger import PredictionLedger
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker


def test_platt_reduces_overconfidence_and_round_trips() -> None:
    probabilities = [0.9, 0.9, 0.1, 0.1]
    outcomes = [1.0, 0.0, 0.0, 1.0]
    before = brier_score(probabilities, outcomes)

    calibrator = PlattCalibrator().fit(probabilities, outcomes)
    transformed = [calibrator.transform(value) for value in probabilities]

    assert all(0.0 <= value <= 1.0 for value in transformed)
    assert brier_score(transformed, outcomes) < before

    clone = PlattCalibrator.from_dict(calibrator.to_dict())
    assert clone.transform(0.9) == pytest.approx(calibrator.transform(0.9))


def test_isotonic_is_monotonic() -> None:
    calibrator = IsotonicCalibrator().fit(
        [0.1, 0.2, 0.3, 0.7, 0.8, 0.9],
        [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
    )
    transformed = [
        calibrator.transform(value) for value in [0.1, 0.2, 0.3, 0.7, 0.8, 0.9]
    ]

    assert transformed == sorted(transformed)
    assert all(0.0 <= value <= 1.0 for value in transformed)


def test_report_groups_by_metadata() -> None:
    service = CalibrationService()
    report = service.report(
        [0.7, 0.4, 0.8],
        [1.0, 0.0, 1.0],
        [
            {"regime": "risk-on", "horizon": "1M", "persona": "Buffett"},
            {"regime": "risk-off", "horizon": "1W", "persona": "Soros"},
            {"regime": "risk-on", "horizon": "1M", "persona": "Buffett"},
        ],
    )

    assert report.n == 3
    assert report.by_regime["risk-on"]["n"] == 2.0
    assert report.by_horizon["1M"]["n"] == 2.0
    assert report.by_persona["Buffett"]["n"] == 2.0


def test_report_from_store() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=as_of,
        persona_id="buffett",
    )
    ledger = PredictionLedger(store)
    prediction = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=as_of,
        model_version="logit-v1",
        features_hash="features",
        probability=0.7,
    )
    ledger.settle(
        prediction.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=as_of,
        score=1.0,
    )

    report = CalibrationService.from_store(
        store, regime_resolver=lambda prediction: "risk-on"
    )

    assert report.n == 1
    assert report.by_horizon["1M"]["n"] == 1.0
    assert report.by_persona["buffett"]["n"] == 1.0
    assert report.by_regime["risk-on"]["n"] == 1.0


@pytest.mark.parametrize("bins", [0, -1, 2.5, True, "10"])
def test_bins_must_be_positive_int(bins: object) -> None:
    probabilities = [0.9, 0.1]
    outcomes = [1.0, 0.0]

    with pytest.raises(ValueError, match="bins"):
        reliability_curve(probabilities, outcomes, bins=bins)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"bins.*>= 1"):
        expected_calibration_error(probabilities, outcomes, bins=bins)  # type: ignore[arg-type]


def test_default_bins_curve_and_ece_stay_bit_identical() -> None:
    probabilities = [0.9, 0.1, 0.55, 0.4, 0.8]
    outcomes = [1.0, 0.0, 1.0, 0.0, 1.0]

    curve = reliability_curve(probabilities, outcomes, bins=10)

    assert [
        (
            bucket["bin_lower"],
            bucket["bin_upper"],
            bucket["count"],
            bucket["mean_predicted"],
            bucket["observed_frequency"],
        )
        for bucket in curve
    ] == [
        (0.0, 0.1, 0, None, None),
        (0.1, 0.2, 1, 0.1, 0.0),
        (0.2, 0.30000000000000004, 0, None, None),
        (0.30000000000000004, 0.4, 0, None, None),
        (0.4, 0.5, 1, 0.4, 0.0),
        (0.5, 0.6000000000000001, 1, 0.55, 1.0),
        (0.6000000000000001, 0.7000000000000001, 0, None, None),
        (0.7000000000000001, 0.8, 0, None, None),
        (0.8, 0.9, 1, 0.8, 1.0),
        (0.9, 1.0, 1, 0.9, 1.0),
    ]
    assert expected_calibration_error(probabilities, outcomes, bins=10) == 0.24999999999999997
