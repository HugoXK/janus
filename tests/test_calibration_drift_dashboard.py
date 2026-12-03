"""The market dashboard's calibration-drift block (#42).

The card asks for `drift: {status, recent_brier, reference_brier, samples}` per
horizon (or a documented equivalent) with `insufficient_sample` as a status, and
for a miscalibrated recent cohort to flip the status. The fixture below settles
40 predictions at ten-day spacing; the newest twelve are deliberately wrong, so
the flip is a deterministic fact of the data rather than a seeded coin.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from janus.analysis.dashboards import build_market_dashboard
from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 1, 27, tzinfo=timezone.utc)
EARLY = datetime(2025, 9, 29, tzinfo=timezone.utc)
BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)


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
        horizon = "1M" if index % 2 == 0 else "3M"
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction" if up else "up",
            horizon=horizon,
            as_of=BASE,
            model_version="logit-v1",
            features_hash="features",
            probability=0.9 if up else 0.1,
        )
        correct = index < count - 12
        score = 1.0 if up == correct else 0.0
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=BASE + timedelta(days=10 * index),
            score=score,
        )
    return store


def test_dashboard_drift_names_each_horizon_with_its_briers() -> None:
    payload = JanusService(_settled_store()).calibration_drift(
        AS_OF,
        window_days=120,
        baseline_days=200,
        min_samples=5,
        regime_resolver=lambda prediction: prediction.target,
    )

    assert payload["status"] == "drift"
    assert payload["window"]["recent_days"] == 120
    assert payload["window"]["baseline_days"] == 200
    assert set(payload["by_horizon"]) == {"1M", "3M"}
    for panel in payload["by_horizon"].values():
        assert panel["status"] == "drift"
        assert panel["recent_brier"] == pytest.approx(0.81, abs=1e-6)
        assert panel["reference_brier"] == pytest.approx(0.01, abs=1e-6)
        assert panel["samples"] == panel["n_recent"] + panel["n_baseline"]
        assert panel["n_recent"] == 6
        assert panel["n_baseline"] == 10
    assert set(payload["by_regime"]) == {"direction", "up"}
    assert payload["digest"]


def test_an_earlier_as_of_flips_the_dashboard_status_back_to_ok() -> None:
    service = JanusService(_settled_store())

    degraded = service.calibration_drift(
        AS_OF, window_days=120, baseline_days=200, min_samples=5
    )
    earlier = service.calibration_drift(
        EARLY, window_days=120, baseline_days=200, min_samples=5
    )

    assert degraded["status"] == "drift"
    assert earlier["status"] == "ok"
    assert set(earlier["by_horizon"]) == {"1M", "3M"}
    for panel in earlier["by_horizon"].values():
        assert panel["status"] == "ok"
        assert panel["recent_brier"] == pytest.approx(0.01, abs=1e-6)


def test_below_floor_reports_insufficient_sample_with_counts() -> None:
    payload = JanusService(_settled_store(count=30)).calibration_drift(
        AS_OF,
        window_days=120,
        baseline_days=200,
        min_samples=20,
    )

    assert payload["status"] == "insufficient_sample"
    assert payload["recent_samples"] == 2
    assert payload["baseline_samples"] == 20
    assert payload["min_samples"] == 20
    assert payload["by_horizon"] == {}
    assert payload["by_regime"] == {}


def test_the_market_dashboard_payload_carries_the_drift_block() -> None:
    service = JanusService(_settled_store())
    drift = service.calibration_drift(
        AS_OF, window_days=120, baseline_days=200, min_samples=5
    )

    dashboard = build_market_dashboard(
        as_of=AS_OF,
        regime="risk-on",
        breadth={"percent_above_ma": 0.62},
        volatility={"vix": 16.8},
        indices={"SPX": 6025.0},
        features_hash="fixture-market",
        drift=drift,
    )
    payload = json.loads(dashboard.model_dump_json())

    assert payload["drift"]["status"] == "drift"
    assert payload["drift"]["by_horizon"]["1M"]["recent_brier"] == pytest.approx(
        0.81, abs=1e-6
    )


def test_the_drift_read_rejects_a_naive_timestamp() -> None:
    service = JanusService(_settled_store())

    with pytest.raises(ValueError, match="timezone"):
        service.calibration_drift("2026-01-27T00:00:00")
