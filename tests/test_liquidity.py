"""Liquidity and capacity features (#121).

The pure module is exercised on a stated 20-day bars fixture so the formulas are
reproducible without a store. The service/CLI tests cover the as-of cut,
provenance, and the explicit missing/stale failures.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.analysis.liquidity import (
    InsufficientLiquidityHistory,
    LiquidityConfig,
    LiquidityInputError,
    StaleLiquidityInput,
    liquidity_profile,
)
from janus.cli import app
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

AS_OF = datetime(2026, 1, 20, 23, 59, 59, tzinfo=timezone.utc)
runner = CliRunner()


def _frame(days: int = 20, *, volume: float = 1_000_000.0) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=days, freq="D")
    close = pd.Series([100.0 + offset for offset in range(days)], index=index)
    return pd.DataFrame(
        {
            "close": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "volume": volume,
        },
        index=index,
    )


def _observation(entity: str, day: date, close: float, *, source: str = "tiingo") -> Observation:
    published = datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)
    return Observation(
        id=f"{source}:price:{entity}:{day.isoformat()}",
        entity_id=entity,
        kind=ObservationKind.price,
        source=source,
        published_at=published,
        observed_at=published,
        value={
            "date": day.isoformat(),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000.0,
            "adjClose": close,
            "adjHigh": close * 1.01,
            "adjLow": close * 0.99,
            "adjVolume": 1_000_000.0,
        },
        unit="USD",
        confidence=1.0,
        raw_hash="a" * 64,
    )


def _store_with_bars(entity: str = "ACME", days: int = 20) -> JanusStore:
    store = JanusStore(":memory:")
    start = date(2026, 1, 1)
    for offset in range(days):
        store.insert_observation(
            _observation(entity, start + timedelta(days=offset), 100.0 + offset)
        )
    return store


def test_stated_fixture_reproduces_the_documented_formulas() -> None:
    frame = _frame()
    report = liquidity_profile(frame, as_of=AS_OF)
    again = liquidity_profile(frame, as_of=AS_OF)

    assert report.to_dict() == again.to_dict()
    assert report.observations == 20
    assert report.available == 20

    dollar_volume = frame["close"] * frame["volume"]
    assert report.adv_usd == pytest.approx(float(dollar_volume.mean()))
    assert report.latest_dollar_volume_usd == pytest.approx(
        float(dollar_volume.iloc[-1])
    )
    assert report.turnover_ratio == pytest.approx(1.0)
    assert report.spread_high_low == pytest.approx(0.02)

    returns = frame["close"].pct_change().dropna()
    expected_volatility = float(returns.std(ddof=1))
    covariance = float(returns.iloc[1:].cov(returns.iloc[:-1]))
    expected_roll = 2.0 * math.sqrt(max(0.0, -covariance))
    assert report.volatility_daily == pytest.approx(expected_volatility)
    assert report.volatility_annual == pytest.approx(
        expected_volatility * math.sqrt(252)
    )
    assert report.spread_roll == pytest.approx(expected_roll)

    assert [band.participation_rate for band in report.capacity_bands] == [
        0.01,
        0.05,
        0.10,
    ]
    for band in report.capacity_bands:
        assert band.max_notional_usd == pytest.approx(
            report.adv_usd * band.participation_rate
        )
        assert band.impact_bps == pytest.approx(
            0.5
            * expected_volatility
            * math.sqrt(band.participation_rate)
            * 10_000.0
        )


def test_as_of_cut_ignores_future_bars_and_a_future_bad_row() -> None:
    frame = _frame()
    baseline = liquidity_profile(frame, as_of=AS_OF)

    future = frame.copy()
    future.loc[pd.Timestamp("2026-02-01")] = {
        "close": 10_000.0,
        "high": 10_000.0,
        "low": 10_000.0,
        "volume": 0.0,
    }
    after = liquidity_profile(future.sort_index(), as_of=AS_OF)

    assert after.to_dict() == baseline.to_dict()


def test_a_window_uses_the_newest_rows_and_reports_available() -> None:
    frame = _frame(days=25)
    late_as_of = datetime(2026, 1, 25, 23, 59, 59, tzinfo=timezone.utc)
    report = liquidity_profile(frame, as_of=late_as_of)

    assert report.available == 25
    assert report.observations == 20
    assert report.adv_usd == pytest.approx(float((frame["close"] * frame["volume"]).tail(20).mean()))


def test_stale_input_is_a_typed_error() -> None:
    frame = _frame()
    stale_as_of = AS_OF + timedelta(days=6)

    with pytest.raises(StaleLiquidityInput, match="older than as_of"):
        liquidity_profile(frame, as_of=stale_as_of)


def test_short_history_is_a_typed_error() -> None:
    with pytest.raises(InsufficientLiquidityHistory, match="need 15"):
        liquidity_profile(_frame(days=10), as_of=datetime(2026, 1, 10, 23, 59, tzinfo=timezone.utc))


def test_missing_required_column_is_a_typed_error() -> None:
    frame = _frame().drop(columns=["high"])

    with pytest.raises(LiquidityInputError, match="high"):
        liquidity_profile(frame, as_of=AS_OF)


def test_duplicate_timestamp_is_a_typed_error() -> None:
    frame = _frame()
    duplicated = pd.concat([frame, frame.tail(1)])

    with pytest.raises(LiquidityInputError, match="duplicate bar timestamps"):
        liquidity_profile(duplicated, as_of=AS_OF)


def test_non_positive_volume_is_a_typed_error() -> None:
    frame = _frame()
    frame.loc[frame.index[-1], "volume"] = 0.0

    with pytest.raises(LiquidityInputError, match="positive volume"):
        liquidity_profile(frame, as_of=AS_OF)


def test_unsorted_input_is_sorted_deterministically() -> None:
    frame = _frame()
    shuffled = frame.sample(frac=1.0, random_state=7)

    assert liquidity_profile(shuffled, as_of=AS_OF).to_dict() == liquidity_profile(
        frame, as_of=AS_OF
    ).to_dict()


def test_provenance_keeps_the_ids_of_the_used_window() -> None:
    frame = _frame(days=25)
    late_as_of = datetime(2026, 1, 25, 23, 59, 59, tzinfo=timezone.utc)
    ids = pd.Series([f"obs-{offset}" for offset in range(25)], index=frame.index)
    sources = pd.Series(["tiingo"] * 25, index=frame.index)

    report = liquidity_profile(
        frame, as_of=late_as_of, provenance=ids, sources=sources
    )

    assert report.observation_ids == tuple(f"obs-{offset}" for offset in range(5, 25))
    assert report.sources == ("tiingo",)


def test_naive_as_of_is_rejected() -> None:
    with pytest.raises(LiquidityInputError, match="timezone-aware"):
        liquidity_profile(
            _frame(), as_of=datetime(2026, 1, 20, 23, 59, 59)
        )


def test_service_attaches_entity_and_provenance() -> None:
    store = _store_with_bars()
    payload = JanusService(store).liquidity_profile("ACME", AS_OF)

    assert payload["entity_id"] == "ACME"
    assert payload["observations"] == 20
    assert payload["available"] == 20
    assert payload["observation_ids"][-1] == "tiingo:price:ACME:2026-01-20"
    assert payload["sources"] == ["tiingo"]
    assert payload["adv_usd"] > 0


def test_service_rejects_unknown_entity_without_bars() -> None:
    store = JanusStore(":memory:")

    with pytest.raises(LiquidityInputError, match="no price observations"):
        JanusService(store).liquidity_profile("MISSING", AS_OF)


def test_cli_json_payload_matches_the_service(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    start = date(2026, 1, 1)
    for offset in range(20):
        store.insert_observation(
            _observation("ACME", start + timedelta(days=offset), 100.0 + offset)
        )
    store.close()

    result = runner.invoke(
        app,
        [
            "liquidity",
            "ACME",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["entity_id"] == "ACME"
    assert payload["capacity_bands"][0]["participation_rate"] == 0.01
    assert payload["sources"] == ["tiingo"]


def test_cli_json_is_byte_identical_across_two_runs(tmp_path: Path) -> None:
    """Two runs over the same store at the same as-of must emit identical bytes."""
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    start = date(2026, 1, 1)
    for offset in range(20):
        store.insert_observation(
            _observation("ACME", start + timedelta(days=offset), 100.0 + offset)
        )
    store.close()

    args = [
        "liquidity",
        "ACME",
        "--as-of",
        AS_OF.isoformat(),
        "--db",
        str(db),
        "--json",
    ]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.stdout == second.stdout
    json.loads(first.stdout)


def test_cli_naive_as_of_is_rejected_before_opening_the_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = runner.invoke(
        app, ["liquidity", "ACME", "--as-of", "2026-01-20T23:59:59", "--db", str(db)]
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output
    assert not db.exists()


def test_cli_stale_input_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    start = date(2026, 1, 1)
    for offset in range(20):
        store.insert_observation(
            _observation("ACME", start + timedelta(days=offset), 100.0 + offset)
        )
    store.close()

    result = runner.invoke(
        app,
        [
            "liquidity",
            "ACME",
            "--as-of",
            (AS_OF + timedelta(days=10)).isoformat(),
            "--db",
            str(db),
        ],
    )

    assert result.exit_code == 1
    assert "older than as_of" in result.output


def test_custom_participation_and_window_change_the_result() -> None:
    frame = _frame()
    report = liquidity_profile(
        frame,
        as_of=AS_OF,
        config=LiquidityConfig(
            adv_window=10,
            min_observations=8,
            participation_rates=(0.02,),
        ),
    )

    assert report.adv_window == 10
    assert report.observations == 10
    assert [band.participation_rate for band in report.capacity_bands] == [0.02]
    assert report.adv_usd == pytest.approx(float((frame["close"] * frame["volume"]).tail(10).mean()))
