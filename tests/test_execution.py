"""Execution and capacity simulation (#138).

The simulator is exercised on the card's stated fixture (``adv_usd=1_000_000``,
``spread_roll=0.002``, bands at 1% and 10%) so the formulas are reproducible
without a store. The CLI tests build a real SQLite store and prove the as-of
rejection, the named file errors, and byte-identical output across two runs.
"""

from __future__ import annotations

import dataclasses
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from janus.analysis.liquidity import CapacityBand
from janus.cli import app
from janus.eval.execution import (
    EntityLiquidity,
    ExecutionConfig,
    ExecutionInputError,
    ExecutionOrder,
    MissingLiquidityProfile,
    StaleLiquidityInput,
    simulate_execution,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

AS_OF = datetime(2026, 1, 20, 23, 59, 59, tzinfo=timezone.utc)
BANDS = (
    CapacityBand(participation_rate=0.01, max_notional_usd=10_000.0, impact_bps=5.0),
    CapacityBand(participation_rate=0.10, max_notional_usd=100_000.0, impact_bps=20.0),
)
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling so assertions see the message, not the highlighter."""

    return _ANSI.sub("", text)


def _profile(
    *,
    entity: str = "",
    as_of: datetime = AS_OF,
    adv_usd: float = 1_000_000.0,
    spread_roll: float = 0.002,
    bands: tuple[CapacityBand, ...] = BANDS,
) -> EntityLiquidity:
    del entity  # profiles are keyed by the caller, not by the profile itself
    return EntityLiquidity(
        as_of=as_of,
        adv_usd=adv_usd,
        spread_roll=spread_roll,
        capacity_bands=bands,
    )


def _config(**overrides: Any) -> ExecutionConfig:
    values: dict[str, Any] = {"holding_days": 10}
    values.update(overrides)
    return ExecutionConfig(**values)


def _run(orders: list[ExecutionOrder], profiles: dict[str, EntityLiquidity]):
    return simulate_execution(orders, profiles, AS_OF, _config())


# --- AC1: one order's fill and cost -----------------------------------------


def test_ac1_stated_fixture_reproduces_participation_and_cost() -> None:
    report = _run(
        [ExecutionOrder("ACME", "buy", 50_000.0)],
        {"ACME": _profile()},
    )

    (row,) = report.rows
    assert row.participation == 0.05
    assert row.half_spread_bps == 10.0
    assert row.impact_bps == 20.0
    assert row.total_cost_usd == 150.0
    assert row.filled_notional_usd == 50_000.0
    assert row.unfilled_notional_usd == 0.0
    assert row.truncated is False
    assert row.band_capped is False


def test_ac1_oversized_order_is_truncated_at_the_participation_cap() -> None:
    report = _run(
        [ExecutionOrder("ACME", "buy", 200_000.0)],
        {"ACME": _profile()},
    )

    (row,) = report.rows
    assert row.filled_notional_usd == 100_000.0
    assert row.unfilled_notional_usd == 100_000.0
    assert row.participation == 0.10
    assert row.truncated is True
    assert row.total_cost_usd == 300.0


def test_ac1_impact_uses_the_smallest_band_at_or_above_participation() -> None:
    report = _run(
        [ExecutionOrder("ACME", "buy", 5_000.0)],
        {"ACME": _profile()},
    )

    (row,) = report.rows
    assert row.participation == 0.005
    assert row.impact_bps == 5.0
    assert row.band_capped is False


def test_ac1_band_capped_when_no_band_is_large_enough() -> None:
    report = _run(
        [ExecutionOrder("ACME", "buy", 200_000.0)],
        {"ACME": _profile()},
    )

    (row,) = report.rows
    assert row.participation == 0.10
    assert row.band_capped is False

    capped = simulate_execution(
        [ExecutionOrder("ACME", "buy", 200_000.0)],
        {"ACME": _profile(bands=BANDS[:1])},
        AS_OF,
        _config(participation_rate=0.50),
    )
    (capped_row,) = capped.rows
    assert capped_row.participation == 0.20
    assert capped_row.impact_bps == 5.0
    assert capped_row.band_capped is True


def test_ac1_rows_are_sorted_by_entity_and_side_and_rounded_to_six_places() -> None:
    orders = [
        ExecutionOrder("ZETA", "sell", 10_000.0),
        ExecutionOrder("ACME", "sell", 10_000.0),
        ExecutionOrder("ACME", "buy", 10_000.0),
    ]
    report = _run(orders, {"ACME": _profile(), "ZETA": _profile()})

    assert [(row.entity_id, row.side) for row in report.rows] == [
        ("ACME", "buy"),
        ("ACME", "sell"),
        ("ZETA", "sell"),
    ]
    for row in report.rows:
        for field in (
            "requested_notional_usd",
            "filled_notional_usd",
            "unfilled_notional_usd",
            "participation",
            "half_spread_bps",
            "impact_bps",
            "borrow_cost_usd",
            "total_cost_usd",
        ):
            assert round(getattr(row, field), 6) == getattr(row, field)


# --- AC2: no-cost / costed pair ---------------------------------------------


def test_ac2_no_cost_and_costed_pair_share_the_filled_notional() -> None:
    report = _run(
        [
            ExecutionOrder("ACME", "buy", 50_000.0),
            ExecutionOrder("ACME", "sell", 200_000.0),
        ],
        {"ACME": _profile()},
    )

    assert report.no_cost.total_cost_usd == 0.0
    assert report.no_cost.filled_notional_usd == report.costed.filled_notional_usd
    assert report.no_cost.unfilled_notional_usd == report.costed.unfilled_notional_usd
    assert report.costed.filled_notional_usd == 150_000.0
    assert report.costed.unfilled_notional_usd == 100_000.0
    assert report.costed.total_cost_usd == 450.0
    assert report.net_filled_notional_usd == 149_550.0


def test_ac2_costed_total_equals_the_sum_of_row_costs() -> None:
    report = _run(
        [
            ExecutionOrder("ACME", "buy", 50_000.0),
            ExecutionOrder("ACME", "sell", 200_000.0),
            ExecutionOrder("ZETA", "buy", 10_000.0),
        ],
        {"ACME": _profile(), "ZETA": _profile()},
    )

    assert abs(report.costed.total_cost_usd - sum(row.total_cost_usd for row in report.rows)) < 1e-6
    assert (
        abs(report.costed.total_cost_usd - (report.no_cost.filled_notional_usd - report.net_filled_notional_usd))
        < 1e-6
    )


# --- AC3: typed failures, explicit assumptions ------------------------------


def test_ac3_missing_profile_names_the_entity() -> None:
    with pytest.raises(MissingLiquidityProfile, match="GHOST"):
        _run([ExecutionOrder("GHOST", "buy", 1_000.0)], {"ACME": _profile()})


def test_ac3_stale_profile_as_of_is_a_typed_error() -> None:
    stale = _profile(as_of=AS_OF - timedelta(days=1))

    with pytest.raises(StaleLiquidityInput, match="ACME"):
        _run([ExecutionOrder("ACME", "buy", 1_000.0)], {"ACME": stale})


def test_ac3_naive_as_of_is_rejected() -> None:
    with pytest.raises(TypeError, match="timezone-aware"):
        simulate_execution(
            [ExecutionOrder("ACME", "buy", 1_000.0)],
            {"ACME": _profile()},
            datetime(2026, 1, 20, 23, 59, 59),
            _config(),
        )


def test_ac3_naive_profile_as_of_is_rejected() -> None:
    with pytest.raises(TypeError, match="timezone-aware"):
        _run(
            [ExecutionOrder("ACME", "buy", 1_000.0)],
            {"ACME": _profile(as_of=datetime(2026, 1, 20, 23, 59, 59))},
        )


def test_ac3_zero_adv_is_an_input_error_naming_the_entity() -> None:
    with pytest.raises(ExecutionInputError, match="ACME.*adv_usd"):
        _run(
            [ExecutionOrder("ACME", "buy", 1_000.0)],
            {"ACME": _profile(adv_usd=0.0)},
        )


def test_ac3_empty_capacity_bands_names_the_entity_and_field() -> None:
    with pytest.raises(ExecutionInputError, match="ACME.*capacity_bands"):
        _run(
            [ExecutionOrder("ACME", "buy", 1_000.0)],
            {"ACME": _profile(bands=())},
        )


def test_ac3_no_zero_cost_row_is_produced_when_an_input_is_bad() -> None:
    for profile in (
        _profile(adv_usd=0.0),
        _profile(adv_usd=-1.0),
        _profile(spread_roll=-0.001),
        _profile(bands=()),
    ):
        with pytest.raises(ExecutionInputError):
            _run([ExecutionOrder("ACME", "buy", 1_000.0)], {"ACME": profile})


def test_ac3_borrow_and_delisting_are_explicit_assumptions() -> None:
    report = _run(
        [ExecutionOrder("ACME", "buy", 50_000.0, delist_flag=True)],
        {"ACME": _profile()},
    )

    assert (
        "borrow: 0.0 (no borrow data source; input assumption, not measured)"
        in report.assumptions
    )
    assert "delisting: flagged by input, no delisting model" in report.assumptions
    (row,) = report.rows
    assert row.delisting_flagged is True
    assert row.borrow_cost_usd == 0.0


def test_ac3_configured_borrow_cost_uses_holding_days() -> None:
    report = simulate_execution(
        [ExecutionOrder("ACME", "buy", 50_000.0)],
        {"ACME": _profile()},
        AS_OF,
        _config(borrow_bps_annual=100.0, holding_days=365),
    )

    (row,) = report.rows
    assert row.borrow_cost_usd == 500.0
    assert row.total_cost_usd == 650.0
    assert not any(line.startswith("borrow: 0.0") for line in report.assumptions)


# --- AC4: determinism --------------------------------------------------------


def test_ac4_simulation_is_byte_identical_across_two_runs() -> None:
    orders = [
        ExecutionOrder("ACME", "buy", 50_000.0),
        ExecutionOrder("ACME", "sell", 200_000.0),
        ExecutionOrder("ZETA", "buy", 10_000.0, delist_flag=True),
    ]
    profiles = {"ACME": _profile(), "ZETA": _profile()}

    first = simulate_execution(orders, profiles, AS_OF, _config())
    second = simulate_execution(orders, profiles, AS_OF, _config())

    assert first.to_dict() == second.to_dict()
    assert json.dumps(first.to_dict(), sort_keys=True) == json.dumps(
        second.to_dict(), sort_keys=True
    )


def test_ac4_holding_days_is_a_required_config_field_after_cost_model() -> None:
    names = [field.name for field in dataclasses.fields(ExecutionConfig)]
    assert names == [
        "participation_rate",
        "borrow_bps_annual",
        "cost_model",
        "holding_days",
    ]
    with pytest.raises(TypeError, match="holding_days"):
        ExecutionConfig()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        simulate_execution([], {}, AS_OF, _config(), holding_days=5)  # type: ignore[call-arg]


# --- CLI: as-of rejection, named file errors, byte-identical output ---------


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


def _store_with_bars(db: Path, *, entity: str = "ACME", days: int = 20) -> None:
    store = JanusStore(str(db))
    start = date(2026, 1, 1)
    for offset in range(days):
        store.insert_observation(
            _observation(entity, start + timedelta(days=offset), 100.0 + offset)
        )
    store.close()


def _orders_file(tmp_path: Path, orders: list[dict[str, Any]]) -> Path:
    path = tmp_path / "orders.json"
    path.write_text(json.dumps(orders), encoding="utf-8")
    return path


def _cli_args(db: Path, orders: Path) -> list[str]:
    return [
        "exec",
        "simulate",
        "--as-of",
        AS_OF.isoformat(),
        "--orders",
        str(orders),
        "--holding-days",
        "10",
        "--db",
        str(db),
        "--json",
    ]


def test_ac4_cli_naive_as_of_is_rejected_before_the_store_is_opened(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    orders = _orders_file(tmp_path, [{"entity_id": "ACME", "side": "buy", "notional_usd": 1_000.0}])

    result = runner.invoke(
        app,
        [
            "exec",
            "simulate",
            "--as-of",
            "2026-01-20T23:59:59",
            "--orders",
            str(orders),
            "--holding-days",
            "10",
            "--db",
            str(db),
        ],
    )

    plain = _plain(result.output)

    assert result.exit_code == 2
    assert "--as-of" in plain
    assert "must include a timezone offset" in plain
    assert not db.exists()


def test_ac4_cli_missing_orders_file_names_the_file(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"

    result = runner.invoke(
        app,
        [
            "exec",
            "simulate",
            "--as-of",
            AS_OF.isoformat(),
            "--orders",
            str(missing),
            "--holding-days",
            "10",
            "--db",
            str(tmp_path / "janus.db"),
        ],
    )

    assert result.exit_code != 0
    assert str(missing) in result.output


def test_ac4_cli_malformed_orders_file_names_the_problem(tmp_path: Path) -> None:
    path = tmp_path / "orders.json"
    path.write_text(json.dumps([{"entity_id": "ACME", "side": "buy"}]), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "exec",
            "simulate",
            "--as-of",
            AS_OF.isoformat(),
            "--orders",
            str(path),
            "--holding-days",
            "10",
            "--db",
            str(tmp_path / "janus.db"),
        ],
    )

    assert result.exit_code != 0
    assert str(path) in result.output
    assert "notional_usd" in result.output


def test_ac4_cli_entity_without_bars_exits_one_not_zero_cost(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store_with_bars(db)
    orders = _orders_file(tmp_path, [{"entity_id": "GHOST", "side": "buy", "notional_usd": 1_000.0}])

    result = runner.invoke(app, _cli_args(db, orders))

    assert result.exit_code == 1
    assert "GHOST" in result.output
    assert "no price observations" in result.output


def test_ac4_cli_json_is_byte_identical_across_two_runs(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store_with_bars(db)
    orders = _orders_file(
        tmp_path,
        [
            {"entity_id": "ACME", "side": "buy", "notional_usd": 50_000.0},
            {"entity_id": "ACME", "side": "sell", "notional_usd": 50_000_000.0},
        ],
    )
    args = _cli_args(db, orders)

    first = runner.invoke(app, args)
    second = runner.invoke(app, args)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.stdout == second.stdout

    payload = json.loads(first.stdout)
    assert payload["no_cost"]["total_cost_usd"] == 0.0
    assert payload["costed"]["total_cost_usd"] > 0.0
    assert [row["side"] for row in payload["rows"]] == ["buy", "sell"]


# --- config and order validation -------------------------------------------


def test_order_rejects_non_positive_notional_and_unknown_side() -> None:
    with pytest.raises(ExecutionInputError, match="positive"):
        ExecutionOrder("ACME", "buy", 0.0)
    with pytest.raises(ExecutionInputError, match="positive"):
        ExecutionOrder("ACME", "sell", -10.0)
    with pytest.raises(ExecutionInputError, match="side"):
        ExecutionOrder("ACME", "hold", 10.0)


def test_config_rejects_a_participation_rate_outside_the_unit_interval() -> None:
    for rate in (0.0, -0.1, 1.01):
        with pytest.raises(ValueError, match="participation_rate"):
            _config(participation_rate=rate)


def test_config_rejects_an_unknown_cost_model_and_negative_holding_days() -> None:
    with pytest.raises(ValueError, match="cost_model"):
        _config(cost_model="sqrt")
    with pytest.raises(ValueError, match="holding_days"):
        _config(holding_days=-1)


def test_empty_orders_yield_a_zero_report() -> None:
    report = _run([], {"ACME": _profile()})

    assert report.rows == ()
    assert report.no_cost.filled_notional_usd == 0.0
    assert report.costed.total_cost_usd == 0.0
    assert report.net_filled_notional_usd == 0.0
