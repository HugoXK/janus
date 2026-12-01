from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from janus.analysis.earnings import (
    EarningsInputError,
    EarningsQuality,
    analyze_margins,
    margin_series,
    margin_stability,
    quality_hash,
    restatements,
)
from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()
ENTITY = "0000000001"
JAN = "2026-01-15T00:00:00Z"
JUNE = "2026-06-30T00:00:00Z"


def _obs(
    number: int,
    concept: str,
    period_end: str,
    value: float,
    filed: str,
    entity: str = ENTITY,
) -> Observation:
    return Observation(
        id=f"f{number:02d}",
        entity_id=entity,
        kind=ObservationKind.fundamental,
        source="sec_edgar",
        published_at=datetime.combine(
            date.fromisoformat(filed), time(23, 59, 59), tzinfo=timezone.utc
        ),
        valid_from=datetime.combine(
            date.fromisoformat(period_end), time(0, 0, 0), tzinfo=timezone.utc
        ),
        value={
            "concept": concept,
            "period_end": period_end,
            "value": value,
            "filed": filed,
            "accn": f"acc-{number}",
        },
        unit="USD",
        raw_hash=f"hash-{number}",
    )


def _base_observations() -> list[Observation]:
    return [
        _obs(1, "Revenues", "2025-03-31", 100.0, "2025-05-02"),
        _obs(2, "NetIncomeLoss", "2025-03-31", 10.0, "2025-05-02"),
        _obs(3, "Revenues", "2025-06-30", 110.0, "2025-08-01"),
        _obs(4, "NetIncomeLoss", "2025-06-30", 9.9, "2025-08-01"),
        _obs(5, "Revenues", "2025-09-30", 120.0, "2025-10-31"),
        _obs(6, "NetIncomeLoss", "2025-09-30", 12.0, "2025-10-31"),
        _obs(7, "Revenues", "2025-12-31", 130.0, "2026-02-01"),
        _obs(8, "NetIncomeLoss", "2025-12-31", 13.0, "2026-02-01"),
        _obs(9, "Revenues", "2025-06-30", 108.0, "2026-02-01"),
    ]


def _store(path: Path, observations: list[Observation]) -> Path:
    store = JanusStore(path)
    for observation in observations:
        store.insert_observation(observation)
    return path


def _run(path: Path, *args: str):
    return runner.invoke(app, ["fundamentals", "quality", ENTITY, "--db", str(path), *args])


def test_asof_excludes_restatement(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", JAN)

    assert result.exit_code == 0, result.output
    assert result.output.count("revenue ") == 3
    assert "margin 0.1000000" in result.output
    assert "margin 0.0900000" in result.output
    assert "margin_stability 0.00471405 on 3 periods" in result.output
    assert "no restatements filed at or before 2026-01-15" in result.output
    assert "108.0" not in result.output


def test_asof_includes_restatement(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", JUNE)

    assert result.exit_code == 0, result.output
    assert result.output.count("revenue ") == 4
    assert "revenue 108.000000 net_income 9.900000 margin 0.0916667" in result.output
    assert "obs f09 filed 2026-02-01" in result.output
    assert "margin_stability 0.00360844 on 4 periods" in result.output
    assert (
        "Revenues 2025-06-30 110.0 -> 108.0 (-2.0, -1.8182%) "
        "filed 2025-08-01 -> 2026-02-01 obs f03 -> f09"
    ) in result.output


def test_zero_revenue_is_invalid_input(tmp_path: Path) -> None:
    observations = [
        _obs(1, "Revenues", "2025-03-31", 0.0, "2025-05-02"),
        _obs(2, "NetIncomeLoss", "2025-03-31", 10.0, "2025-05-02"),
        _obs(3, "Revenues", "2025-06-30", 110.0, "2025-08-01"),
        _obs(4, "NetIncomeLoss", "2025-06-30", 9.9, "2025-08-01"),
        _obs(5, "Revenues", "2025-09-30", 120.0, "2025-10-31"),
        _obs(6, "NetIncomeLoss", "2025-09-30", 12.0, "2025-10-31"),
    ]
    path = _store(tmp_path / "janus.db", observations)
    result = _run(path, "--as-of", JUNE)

    assert result.exit_code == 2, result.output
    assert (
        "invalid input — 0000000001 2025-03-31 Revenues 0.0, net margin undefined"
    ) in result.output


def test_no_fundamentals_before_as_of(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", "2025-01-01T00:00:00Z")

    assert result.exit_code == 3, result.output
    assert (
        "insufficient data — no fundamental observation filed at or before "
        "2025-01-01 for 0000000001"
    ) in result.output


def test_missing_revenue_names_the_period(tmp_path: Path) -> None:
    observations = [item for item in _base_observations() if not (item.id == "f05")]
    path = _store(tmp_path / "janus.db", observations)
    result = _run(path, "--as-of", JUNE)

    assert result.exit_code == 3, result.output
    assert "excluded 2025-09-30 Revenues missing" in result.output
    assert "margin_stability 0.00392837 on 3 of 4 periods" in result.output
    assert ("insufficient data — Revenues missing for 0000000001 2025-09-30") in result.output


def test_stability_needs_three_periods(tmp_path: Path) -> None:
    observations = [
        item
        for item in _base_observations()
        if item.value["period_end"] in {"2025-03-31", "2025-06-30"}
    ]
    path = _store(tmp_path / "janus.db", observations)
    result = _run(path, "--as-of", JUNE)

    assert result.exit_code == 3, result.output
    assert "insufficient data — margin_stability needs 3 periods, 2 available" in (result.output)


def test_naive_as_of_is_rejected(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", "2026-01-15T00:00:00")

    assert result.exit_code == 2, result.output
    assert "must include a timezone offset" in result.output


def test_revenue_concept_preference() -> None:
    observations = _base_observations() + [
        _obs(
            10,
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "2025-03-31",
            105.0,
            "2025-05-02",
        )
    ]
    periods = margin_series(
        observations,
        as_of=datetime(2026, 6, 30, tzinfo=timezone.utc),
    )
    first = periods[0]
    assert first.period_end == date(2025, 3, 31)
    assert first.revenue == 100.0
    assert first.margin == pytest.approx(0.1)


def test_determinism_and_hash_sensitivity() -> None:
    observations = _base_observations()
    stamp = datetime(2026, 6, 30, tzinfo=timezone.utc)
    analysis = analyze_margins(observations, as_of=stamp)
    result = EarningsQuality(
        entity_id=ENTITY,
        as_of=stamp,
        periods=analysis.periods,
        excluded=analysis.excluded,
        total_periods=analysis.total_periods,
        stability=margin_stability(analysis.periods),
        restatements=tuple(restatements(observations, as_of=stamp)),
    )
    again = EarningsQuality(
        entity_id=ENTITY,
        as_of=stamp,
        periods=analysis.periods,
        excluded=analysis.excluded,
        total_periods=analysis.total_periods,
        stability=margin_stability(analysis.periods),
        restatements=tuple(restatements(observations, as_of=stamp)),
    )
    assert quality_hash(result) == quality_hash(again)

    moved = [
        item.model_copy(
            update={"value": {**item.value, "value": 100.01} if item.id == "f01" else item.value}
        )
        for item in observations
    ]
    moved_analysis = analyze_margins(moved, as_of=stamp)
    moved_result = EarningsQuality(
        entity_id=ENTITY,
        as_of=stamp,
        periods=moved_analysis.periods,
        excluded=moved_analysis.excluded,
        total_periods=moved_analysis.total_periods,
        stability=margin_stability(moved_analysis.periods),
        restatements=tuple(restatements(moved, as_of=stamp)),
    )
    assert quality_hash(moved_result) != quality_hash(result)


def test_provenance_footer(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", JAN)

    assert result.exit_code == 0, result.output
    assert "2025-03-31 revenue 100.000000 net_income 10.000000" in result.output
    assert "obs f01 filed 2025-05-02" in result.output
    assert "fundamentals 0000000001 as_of 2026-01-15T00:00:00Z quality_hash " in (result.output)


def test_json_output(tmp_path: Path) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())
    result = _run(path, "--as-of", JUNE, "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["entity_id"] == ENTITY
    assert payload["as_of"] == "2026-06-30T00:00:00Z"
    assert len(payload["periods"]) == 4
    assert payload["stability"] == pytest.approx(0.00360844, abs=5e-9)
    assert payload["stability_periods"] == 4
    assert len(payload["restatements"]) == 1
    assert payload["restatements"][0]["delta"] == -2.0
    assert len(payload["quality_hash"]) == 64


def test_read_path_constructs_no_http_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _store(tmp_path / "janus.db", _base_observations())

    def _boom(*args, **kwargs):
        raise AssertionError("the read path must not construct an HTTP client")

    monkeypatch.setattr(httpx, "Client", _boom)
    result = _run(path, "--as-of", JAN)

    assert result.exit_code == 0, result.output
    assert "margin_stability" in result.output


def test_analyze_rejects_naive_as_of() -> None:
    with pytest.raises(EarningsInputError, match="timezone-aware"):
        analyze_margins(_base_observations(), as_of=datetime(2026, 6, 30))
