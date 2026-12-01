"""Calibration drift tests (#140): the as-of cut, slice labels, thresholds, citations."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from janus.forecast.drift import (
    DRIFT_VERSION,
    DuplicateSample,
    InsufficientHistory,
    InvalidSample,
    SettledPoint,
    build_drift_report,
)

AS_OF = datetime(2026, 4, 1, tzinfo=timezone.utc)


def _point(
    identifier: str,
    *,
    probability: float,
    outcome: float,
    days_ago: int,
    regime: str | None = "trend",
    horizon: str | None = "1M",
    persona: str | None = "p1",
    source: str = "rss",
) -> SettledPoint:
    return SettledPoint(
        prediction_id=identifier,
        outcome_id=f"out-{identifier}",
        probability=probability,
        outcome=outcome,
        realized_at=AS_OF - timedelta(days=days_ago),
        source=source,
        horizon=horizon,
        persona=persona,
        regime=regime,
    )


def _stable(prefix: str, days_start: int, count: int = 4, **kwargs: object) -> list[SettledPoint]:
    rows = []
    for index in range(count):
        probability = 0.2 if index % 2 == 0 else 0.8
        outcome = 0.0 if index % 2 == 0 else 1.0
        rows.append(
            _point(
                f"{prefix}-{index}",
                probability=probability,
                outcome=outcome,
                days_ago=days_start + index,
                **kwargs,  # type: ignore[arg-type]
            )
        )
    return rows


def _degraded(prefix: str, days_start: int, count: int = 4, **kwargs: object) -> list[SettledPoint]:
    return [
        _point(
            f"{prefix}-{index}",
            probability=0.9,
            outcome=0.0,
            days_ago=days_start + index,
            **kwargs,  # type: ignore[arg-type]
        )
        for index in range(count)
    ]


def _report(points: list[SettledPoint], **overrides: object):
    params: dict[str, object] = {
        "as_of": AS_OF,
        "window_days": 30,
        "baseline_days": 90,
        "min_samples": 4,
    }
    params.update(overrides)
    return build_drift_report(points, **params)  # type: ignore[arg-type]


def test_stable_series_has_no_alerts_and_is_deterministic() -> None:
    points = _stable("base", 31) + _stable("recent", 1)
    first = _report(points)
    second = _report(list(reversed(points)))

    overall = first.slices[0]
    assert overall.kind == "overall"
    assert overall.status == "ok"
    assert first.alerts == ()
    assert first.status == "stable"
    assert first.version == DRIFT_VERSION
    assert len(first.digest) == 64
    assert first.to_dict() == second.to_dict()
    assert first.digest == second.digest
    assert overall.recent is not None and overall.baseline is not None
    assert overall.deltas is not None
    for metric in ("brier", "log_loss", "ece"):
        assert overall.deltas[metric] == pytest.approx(0.0, abs=1e-12)


def test_a_worse_recent_window_raises_metric_alerts_with_citations() -> None:
    points = _stable("base", 31) + _degraded("recent", 1)
    report = _report(points)

    assert report.status == "degraded"
    assert {alert.metric for alert in report.alerts} == {"brier", "log_loss", "ece"}
    overall = report.alerts[0]
    assert overall.slice_kind == "overall"
    assert overall.slice_label == "all"
    assert overall.recent > overall.baseline
    assert overall.delta >= overall.threshold
    assert overall.n_recent == 4
    assert overall.n_baseline == 4
    assert [item.prediction_id for item in overall.recent_samples] == [
        "recent-0",
        "recent-1",
        "recent-2",
        "recent-3",
    ]
    assert [item.prediction_id for item in overall.baseline_samples] == [
        "base-0",
        "base-1",
        "base-2",
        "base-3",
    ]
    payload = report.to_dict()
    assert json.dumps(payload, allow_nan=False)
    assert payload["alerts"][0]["recent_samples"][0]["outcome_id"] == "out-recent-0"
    assert payload["limitations"]


def test_alerts_are_grouped_by_regime_horizon_and_persona() -> None:
    baseline = _stable("base", 31, regime="trend") + _stable(
        "base-risk", 35, regime="risk-off"
    )
    recent = _stable("recent", 1, regime="trend") + _degraded(
        "recent-risk", 5, regime="risk-off"
    )
    report = _report(baseline + recent)

    degraded = [alert for alert in report.alerts if alert.slice_kind == "regime"]
    assert [(alert.slice_label, alert.metric) for alert in degraded] == [
        ("risk-off", "brier"),
        ("risk-off", "log_loss"),
        ("risk-off", "ece"),
    ]
    assert all(alert.slice_label != "trend" for alert in report.alerts)
    kinds = {(item.kind, item.label) for item in report.slices}
    assert ("regime", "trend") in kinds
    assert ("regime", "risk-off") in kinds
    assert ("horizon", "1M") in kinds
    assert ("persona", "p1") in kinds


def test_as_of_excludes_future_settlements_and_old_history() -> None:
    points = _stable("base", 31) + _stable("recent", 1)
    points.append(
        _point("future", probability=0.9, outcome=0.0, days_ago=-1)
    )
    points.append(_point("old", probability=0.9, outcome=0.0, days_ago=200))
    report = _report(points)

    assert report.excluded_after_as_of == 1
    assert report.excluded_before_baseline == 1
    assert "future" not in {
        sample.prediction_id
        for alert in report.alerts
        for sample in alert.recent_samples + alert.baseline_samples
    }


def test_moving_as_of_moves_a_named_point_across_the_window_edge() -> None:
    # AC1: a row's side is a function of as_of, so the same id is recent at one
    # cut and baseline at a later one, and the citations follow it.
    points = (
        _stable("base", 40)
        + [_point("edge", probability=0.2, outcome=0.0, days_ago=29)]
        + _degraded("recent", 1, count=3)
    )
    at_t = _report(points, min_samples=3)
    later = _report(points, as_of=AS_OF + timedelta(days=2), min_samples=3)
    assert (at_t.slices[0].recent["n"], at_t.slices[0].baseline["n"]) == (4, 4)
    assert "edge" in {item.prediction_id for item in at_t.alerts[0].recent_samples}
    assert (later.slices[0].recent["n"], later.slices[0].baseline["n"]) == (3, 5)
    assert "edge" in {item.prediction_id for item in later.alerts[0].baseline_samples}
    assert at_t.digest != later.digest

    # Half-open left edge: days_ago == window_days is baseline, not recent.
    edge = _report(
        points + [_point("boundary", probability=0.2, outcome=0.0, days_ago=30)],
        min_samples=3,
    )
    assert (edge.slices[0].recent["n"], edge.slices[0].baseline["n"]) == (4, 5)


def test_a_thin_slice_is_partial_not_stable() -> None:
    points = _stable("base", 31) + _stable("recent", 1)
    # Neutral evidence (calibrated exactly like the stable series) so the
    # overall slice stays stable while its own regime has no baseline sample.
    points.append(_point("new-regime", probability=0.2, outcome=0.0, days_ago=2, regime="new"))
    report = _report(points)

    assert report.status == "partial"
    new = [item for item in report.slices if item.kind == "regime" and item.label == "new"]
    assert len(new) == 1
    assert new[0].status == "insufficient"
    assert new[0].n_recent == 1
    assert new[0].n_baseline == 0
    assert report.to_dict()["insufficient"] == [
        {"kind": "regime", "label": "new", "n_recent": 1, "n_baseline": 0}
    ]


def test_missing_regime_is_counted_not_invented() -> None:
    points = _stable("base", 31, regime=None) + _stable("recent", 1, regime=None)
    report = _report(points)

    assert report.missing_regime == 8
    assert not any(item.kind == "regime" for item in report.slices)


def test_duplicate_and_invalid_samples_fail_closed() -> None:
    points = _stable("base", 31) + _stable("recent", 1)
    with pytest.raises(DuplicateSample, match="duplicate prediction id"):
        _report(points + [points[0]])

    # A duplicate id is fatal wherever it sits: the window rules run after the
    # identity check, so a stale copy outside the window still fails the report.
    stale = _point(points[0].prediction_id, probability=0.2, outcome=0.0, days_ago=200)
    with pytest.raises(DuplicateSample, match="duplicate prediction id"):
        _report(points + [stale])

    with pytest.raises(InsufficientHistory, match="recent=1 baseline=4"):
        _report(_stable("base", 31) + _stable("recent", 1, count=1))

    with pytest.raises(InvalidSample, match="probability"):
        _point("bad", probability=1.5, outcome=1.0, days_ago=1)
    with pytest.raises(InvalidSample, match="outcome must be 0 or 1"):
        _point("bad", probability=0.5, outcome=0.5, days_ago=1)
    with pytest.raises(InvalidSample, match="timezone-aware"):
        SettledPoint(
            prediction_id="bad",
            outcome_id="out",
            probability=0.5,
            outcome=1.0,
            realized_at=datetime(2026, 1, 1),
            source="rss",
        )
    with pytest.raises(InvalidSample, match="source"):
        _point("bad", probability=0.5, outcome=1.0, days_ago=1, source="")

