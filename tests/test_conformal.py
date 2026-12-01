"""Split-conformal calibration for direction sets and return intervals (#127).

The unit tests pin the arithmetic on small stated samples; the service/CLI
tests use a 40-prediction ledger whose outcome is perfectly separated by the
forecast, so conformal coverage is 1.0 and every number is reproducible.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.conformal import (
    CONFORMAL_VERSION,
    DirectionCalibration,
    DirectionSample,
    InsufficientCalibration,
    IntervalCalibration,
    IntervalSample,
    InvalidConformalInput,
    evaluate_direction,
    evaluate_interval,
    fit_direction,
    fit_interval,
    split_samples,
)
from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2025, 6, 1, tzinfo=timezone.utc)
SETTLED = datetime(2025, 2, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _direction_samples(
    n: int = 10, *, resolved_at: datetime = SETTLED
) -> list[DirectionSample]:
    samples = []
    for index in range(n):
        up = index % 2 == 0
        samples.append(
            DirectionSample(
                probability_up=0.9 if up else 0.1,
                outcome=1 if up else 0,
                horizon="1M" if index % 2 == 0 else "1W",
                regime="risk-on" if up else "risk-off",
                prediction_id=f"p-{index:02d}",
                resolved_at=resolved_at,
            )
        )
    return samples


def _interval_samples(n: int = 5) -> list[IntervalSample]:
    return [
        IntervalSample(
            point=0.0,
            actual=0.1 * (index + 1),
            horizon="1M",
            regime="risk-on",
            prediction_id=f"i-{index:02d}",
            resolved_at=SETTLED,
        )
        for index in range(n)
    ]


def test_direction_set_and_p_values_on_a_stated_sample() -> None:
    calibration = fit_direction(_direction_samples(10), alpha=0.1, min_samples=10)

    # Every calibration score is 0.1: 1 - p for an up outcome and p for a down
    # outcome. A confident up probe is score 0.1 for label 1 and 0.9 for label 0.
    assert calibration.n == 10
    assert list(calibration.scores) == pytest.approx([0.1] * 10)

    prediction = calibration.predict(0.9)
    assert prediction["labels"] == [1]
    assert prediction["p_values"]["1"] == pytest.approx(1.0)
    assert prediction["p_values"]["0"] == pytest.approx(1.0 / 11.0)
    assert prediction["coverage_level"] == pytest.approx(0.9)

    # At 95% coverage the same probe is ambiguous (both labels survive).
    ambiguous = fit_direction(
        [
            DirectionSample(probability_up=0.5, outcome=index % 2)
            for index in range(20)
        ],
        alpha=0.05,
        min_samples=20,
    )
    assert ambiguous.predict(0.5)["labels"] == [0, 1]


def test_direction_coverage_reports_horizon_and_regime_slices() -> None:
    samples = _direction_samples(10)
    calibration = fit_direction(samples[:5], alpha=0.2, min_samples=5)
    report = evaluate_direction(calibration, samples[5:])

    assert report.n == 5
    assert report.covered == 5
    assert report.coverage == pytest.approx(1.0)
    assert list(report.by_horizon) == ["1M", "1W"]
    assert list(report.by_regime) == ["risk-off", "risk-on"]
    assert report.by_horizon["1M"].covered == 2
    assert report.by_horizon["1W"].covered == 3


def test_interval_half_width_is_the_split_conformal_quantile() -> None:
    samples = _interval_samples(5)

    loose = fit_interval(samples, alpha=0.2, min_samples=5)
    assert loose.n == 5
    assert list(loose.residuals) == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5])
    # ceil((5 + 1) * 0.8) = 5 -> the largest residual.
    assert loose.half_width == pytest.approx(0.5)

    tight = fit_interval(samples, alpha=0.4, min_samples=5)
    # ceil((5 + 1) * 0.6) = 4 -> the 4th smallest residual.
    assert tight.half_width == pytest.approx(0.4)

    interval = loose.predict(1.0)
    assert (interval["lower"], interval["upper"]) == pytest.approx((0.5, 1.5))
    assert evaluate_interval(tight, samples).coverage == pytest.approx(0.8)


def test_too_small_a_calibration_set_fails_closed() -> None:
    with pytest.raises(InsufficientCalibration, match="need at least 20"):
        fit_direction(_direction_samples(19))
    with pytest.raises(InsufficientCalibration, match="needs more than 10"):
        fit_direction(_direction_samples(10), alpha=0.01, min_samples=10)
    with pytest.raises(InsufficientCalibration, match="calibration samples"):
        fit_interval(_interval_samples(3), alpha=0.1, min_samples=3)


def test_as_of_cut_excludes_later_resolutions_and_rejects_missing_times() -> None:
    samples = _direction_samples(20)
    samples.append(
        DirectionSample(
            probability_up=0.9,
            outcome=1,
            prediction_id="future",
            resolved_at=AS_OF + timedelta(days=1),
        )
    )
    calibration = fit_direction(samples, as_of=AS_OF, min_samples=20)
    assert calibration.n == 20

    missing = _direction_samples(20)
    missing[3] = DirectionSample(
        probability_up=0.5, outcome=1, prediction_id="no-time"
    )
    with pytest.raises(InvalidConformalInput, match="has no resolved_at"):
        fit_direction(missing, as_of=AS_OF, min_samples=20)


def test_invalid_inputs_are_typed_errors() -> None:
    with pytest.raises(InvalidConformalInput, match="probability_up"):
        DirectionSample(probability_up=1.2, outcome=1)
    with pytest.raises(InvalidConformalInput, match="outcome"):
        DirectionSample(probability_up=0.5, outcome=2)
    with pytest.raises(InvalidConformalInput, match="timezone-aware"):
        DirectionSample(
            probability_up=0.5, outcome=1, resolved_at=datetime(2025, 1, 1)
        )
    with pytest.raises(InvalidConformalInput, match="strictly between"):
        fit_direction(_direction_samples(10), alpha=1.0, min_samples=10)
    with pytest.raises(InvalidConformalInput, match="point and actual"):
        IntervalSample(point=float("nan"), actual=0.0)


def test_artifact_round_trip_is_stable_and_version_checked() -> None:
    calibration = fit_direction(_direction_samples(10), alpha=0.1, min_samples=10)
    clone = DirectionCalibration.from_dict(calibration.to_dict())
    assert clone == calibration
    assert clone.predict(0.9) == calibration.predict(0.9)

    intervals = fit_interval(_interval_samples(5), alpha=0.2, min_samples=5)
    restored = IntervalCalibration.from_dict(intervals.to_dict())
    assert restored == intervals

    broken = calibration.to_dict()
    broken["version"] = "conformal-v0"
    with pytest.raises(InvalidConformalInput, match="unsupported"):
        DirectionCalibration.from_dict(broken)


def test_shuffled_samples_produce_the_same_calibration() -> None:
    samples = _direction_samples(20)
    ordered = fit_direction(samples, alpha=0.1, min_samples=20)
    shuffled = fit_direction(
        [samples[index] for index in (3, 8, 1, 19, 0, 7, 2, 15, 11, 4,
                                      6, 18, 13, 5, 14, 9, 17, 10, 12, 16)],
        alpha=0.1,
        min_samples=20,
    )

    assert shuffled.scores == ordered.scores
    assert shuffled.predict(0.8) == ordered.predict(0.8)
    assert shuffled.version == CONFORMAL_VERSION


def test_split_samples_keeps_time_order_and_enforces_both_minimums() -> None:
    samples = list(range(40))
    calibration, evaluation = split_samples(
        samples, min_calibration=20, min_evaluation=10
    )
    assert calibration + evaluation == samples
    assert len(evaluation) == 13
    assert len(calibration) == 27

    with pytest.raises(InsufficientCalibration, match="need at least 30"):
        split_samples(samples[:29], min_calibration=20, min_evaluation=10)
    with pytest.raises(InvalidConformalInput, match="must be positive"):
        split_samples(samples, min_calibration=0)


def _settled_store(count: int = 40, path: str = ":memory:") -> JanusStore:
    store = JanusStore(path)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    ledger = PredictionLedger(store)
    for index in range(count):
        up = index % 2 == 0
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M" if index < count // 2 else "1W",
            as_of=datetime(2025, 1, 1, tzinfo=timezone.utc),
            model_version="logit-v1",
            features_hash="features",
            probability=0.9 if up else 0.1,
            quantiles={"0.5": 0.0},
        )
        ledger.settle(
            prediction.id,
            realized_value={"return": 0.01 * ((index % 5) - 2)},
            source="test",
            realized_at=SETTLED + timedelta(days=index),
            score=1.0 if up else 0.0,
        )
    return store


def test_service_reports_direction_and_interval_coverage_with_provenance() -> None:
    payload = JanusService(_settled_store()).conformal_report(AS_OF)

    assert payload["status"] == "ok"
    assert payload["version"] == CONFORMAL_VERSION
    assert payload["as_of"] == AS_OF.isoformat()
    assert payload["eligible_settled"] == 40

    direction = payload["direction"]
    assert direction["status"] == "ok"
    assert direction["calibration"]["n"] == 27
    assert direction["evaluation"]["n"] == 13
    assert direction["evaluation"]["coverage"] == pytest.approx(1.0)
    assert direction["skipped"] == 0
    assert len(direction["provenance"]["calibration_ids"]) == 27
    assert len(direction["provenance"]["evaluation_ids"]) == 13
    assert not set(direction["provenance"]["calibration_ids"]) & set(
        direction["provenance"]["evaluation_ids"]
    )
    assert len(
        set(direction["provenance"]["calibration_ids"])
        | set(direction["provenance"]["evaluation_ids"])
    ) == 40

    intervals = payload["intervals"]
    assert intervals["status"] == "ok"
    assert intervals["calibration"]["half_width"] == pytest.approx(0.02)
    assert intervals["evaluation"]["coverage"] == pytest.approx(1.0)


def test_service_as_of_cut_and_insufficient_data_are_explicit() -> None:
    payload = JanusService(_settled_store()).conformal_report(
        SETTLED + timedelta(days=19)
    )

    assert payload["status"] == "insufficient_data"
    assert payload["direction"]["status"] == "insufficient_data"
    assert payload["direction"]["samples"] == 20
    assert payload["direction"]["required"] == 30
    assert "need at least 30" in payload["direction"]["reason"]
    assert payload["intervals"]["samples"] == 20


def test_service_counts_predictions_that_cannot_be_scored() -> None:
    store = _settled_store(count=40)
    ledger = PredictionLedger(store)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    unscored = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=datetime(2025, 1, 1, tzinfo=timezone.utc),
        model_version="logit-v1",
        features_hash="features",
        probability=0.5,
    )
    ledger.settle(
        unscored.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=SETTLED,
        score=0.5,
    )

    payload = JanusService(store).conformal_report(AS_OF)
    assert payload["direction"]["skipped"] == 1
    assert payload["intervals"]["skipped"] == 1


def test_cli_json_and_text_expose_the_same_report(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _settled_store(path=str(db)).close()

    json_result = runner.invoke(
        app,
        [
            "conformal",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
            "--json",
        ],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert payload["status"] == "ok"
    assert payload["direction"]["evaluation"]["coverage"] == pytest.approx(1.0)

    text_result = runner.invoke(
        app, ["conformal", "--as-of", AS_OF.isoformat(), "--db", str(db)]
    )
    assert text_result.exit_code == 0, text_result.output
    assert "status=ok" in text_result.output
    assert "direction: calibration=27" in text_result.output


def test_cli_insufficient_data_exits_one(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    JanusStore(str(db)).close()

    result = runner.invoke(
        app, ["conformal", "--as-of", AS_OF.isoformat(), "--db", str(db)]
    )

    assert result.exit_code == 1
    assert "insufficient_data" in result.output


def test_cli_naive_as_of_is_rejected_before_opening_the_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        ["conformal", "--as-of", "2025-06-01T00:00:00", "--db", str(db)],
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output
    assert not db.exists()
