from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from janus.eval.beliefbench import BeliefBench, Scenario
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore


def _service() -> JanusService:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store.insert_observation(
        Observation(
            id="news-1",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=as_of - timedelta(days=1),
            value={"headline": "ACME wins a contract"},
            raw_hash="hash-1",
        )
    )
    return JanusService(store)


def test_as_of_query_and_thesis_forecast_flow() -> None:
    service = _service()
    query = service.as_of_query("ACME", "2026-01-01T00:00:00+00:00")
    assert [row["id"] for row in query] == ["news-1"]

    thesis = service.create_thesis(
        entity_id="ACME",
        statement="ACME holds its trend.",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
        falsifiers=["close below 50-day average"],
    )
    assert thesis["entity_id"] == "ACME"
    assert len(service.list_theses()) == 1

    forecast = service.create_forecast(
        thesis_id=thesis["id"],
        target="direction",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
        probability=0.7,
        model_version="logit-v1",
        features_hash="features",
    )
    assert forecast["probability"] == 0.7
    assert len(service.list_forecasts(thesis["id"])) == 1

    outcome = service.settle_forecast(
        prediction_id=forecast["id"],
        start_price=100.0,
        end_price=110.0,
        realized_at="2026-02-01T00:00:00+00:00",
    )
    assert outcome["score"] == 1.0

    review = service.debrief(
        prediction_id=forecast["id"],
        features={"rsi_14": 70.0, "return_21d": 0.1, "breadth": 0.7},
        regime="risk-on",
        lessons="trend held",
    )
    assert review["prediction_id"] == forecast["id"]
    assert abs(sum(review["attribution"].values()) - 1.0) < 1e-9

    report = service.calibrate()
    assert report["n"] == 1


def test_beliefbench_tool(tmp_path) -> None:
    service = JanusService(JanusStore(":memory:"), scenarios_root=tmp_path)
    bench = BeliefBench(
        [
            Scenario(
                id="s1",
                entity_id="ACME",
                as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
                resolved_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
                question="Did ACME rise?",
                resolution={"outcome": 1.0},
            )
        ]
    )
    path = bench.save(tmp_path / "bench.json")

    report = service.beliefbench(str(path), "always_up")

    assert report["n"] == 1
    assert report["directional_accuracy"] == 1.0


def test_beliefbench_rejects_paths_outside_root(tmp_path) -> None:
    service = JanusService(
        JanusStore(":memory:"), scenarios_root=tmp_path / "scenarios"
    )

    with pytest.raises(ValueError, match="outside"):
        service.beliefbench(str(tmp_path / "other" / "bench.json"))


def _combine_service() -> tuple[JanusService, str]:
    """One thesis, one model on two horizons, two settled outcomes per horizon."""

    service = JanusService(JanusStore(":memory:"))
    thesis = service.create_thesis(
        entity_id="ACME",
        statement="ACME holds its trend.",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
    )
    thesis_id = thesis["id"]
    for horizon in ("1M", "3M"):
        service.create_forecast(
            thesis_id=thesis_id,
            target="direction",
            horizon=horizon,
            as_of="2026-01-01T00:00:00+00:00",
            probability=0.6,
            model_version="baseline-v1",
            features_hash="features",
        )
    for index, horizon in enumerate(("1M", "3M", "1M", "3M")):
        settled = service.create_forecast(
            thesis_id=thesis_id,
            target="direction",
            horizon=horizon,
            as_of="2025-12-01T00:00:00+00:00",
            probability=0.6,
            model_version="baseline-v1",
            features_hash="features",
        )
        service.settle_forecast(
            prediction_id=settled["id"],
            start_price=100.0,
            end_price=110.0 if index % 2 == 0 else 95.0,
            realized_at="2025-12-15T00:00:00+00:00",
        )
    return service, thesis_id


def test_combine_stacks_two_horizons_of_one_model() -> None:
    service, thesis_id = _combine_service()

    payload = service.combine_forecasts(
        thesis_id, "2026-01-01T00:00:00+00:00", min_history=2
    )

    members = {row["member"]: row for row in payload["members"]}
    assert set(members) == {"baseline-v1:1M", "baseline-v1:3M"}
    assert members["baseline-v1:1M"]["samples"] == 2
    assert members["baseline-v1:3M"]["samples"] == 2


def test_combine_history_ignores_a_prediction_created_after_the_cut() -> None:
    service, thesis_id = _combine_service()
    late = service.create_forecast(
        thesis_id=thesis_id,
        target="direction",
        horizon="1M",
        as_of="2026-02-01T00:00:00+00:00",  # after the cut below
        probability=0.9,
        model_version="baseline-v1",
        features_hash="features",
    )
    service.settle_forecast(
        prediction_id=late["id"],
        start_price=100.0,
        end_price=120.0,
        realized_at="2025-12-20T00:00:00+00:00",  # backdated resolution
    )

    payload = service.combine_forecasts(
        thesis_id, "2026-01-01T00:00:00+00:00", min_history=2
    )

    member = next(
        row for row in payload["members"] if row["member"] == "baseline-v1:1M"
    )
    assert member["samples"] == 2
    assert late["id"] not in payload["provenance"]["prediction_ids"]
