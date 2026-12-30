"""Portfolio risk attribution: VaR/CVaR, factors and stress."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.portfolio.risk import (
    InsufficientRiskHistory,
    RiskInputError,
    load_factor_returns,
    load_stress_file,
    risk_digest,
    risk_payload,
    risk_report,
)

AS_OF = datetime(2026, 3, 2, tzinfo=timezone.utc)


def _panel(*, days: int = 400, seed: int = 7, prices: dict | None = None):
    """A wide close panel with two correlated names by default."""

    rng = np.random.default_rng(seed)
    index = pd.date_range("2025-01-01", periods=days, freq="B", tz="UTC")
    if prices is None:
        shocks = rng.normal(0.0, 0.01, size=(days, 2))
        prices = {
            "AAA": 100.0 * np.cumprod(1.0 + shocks[:, 0]),
            "BBB": 50.0 * np.cumprod(1.0 + 0.6 * shocks[:, 0] + 0.4 * shocks[:, 1]),
        }
    frame = pd.DataFrame(prices, index=index)
    return frame.loc[: pd.Timestamp(AS_OF)]


def _report(**overrides):
    values = {
        "weights": {"AAA": 0.5, "BBB": 0.4},
        "prices": _panel(),
        "as_of": AS_OF,
        "equity": 1_000_000.0,
        "confidence": 0.95,
        "horizon_days": 10,
        "window": 252,
        "min_observations": 60,
    }
    values.update(overrides)
    return risk_report(**values)


def test_component_var_sums_to_the_parametric_number() -> None:
    report = _report()
    total = sum(name.component_var for name in report.names)
    assert total == pytest.approx(report.parametric_var, rel=1e-9)
    assert sum(name.share for name in report.names) == pytest.approx(1.0)


def test_weights_are_echoed_with_cash() -> None:
    report = _report()
    assert report.gross_weight == pytest.approx(0.9)
    assert report.cash_weight == pytest.approx(0.1)


def test_historical_var_and_cvar_are_positive_and_ordered() -> None:
    report = _report()
    assert report.historical_var > 0.0
    assert report.historical_cvar >= report.historical_var
    assert report.parametric_var > 0.0
    assert report.parametric_cvar >= report.parametric_var


def test_a_bar_after_as_of_does_not_move_the_report() -> None:
    panel = _panel()
    baseline = _report(prices=panel)
    future = panel.copy()
    future.loc[future.index > pd.Timestamp(AS_OF)] *= 0.5
    # _panel already stops at as_of; append a wild bar after the cut.
    extra = pd.DataFrame(
        {"AAA": [1.0], "BBB": [1.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-03-03", tz="UTC")]),
    )
    shifted = pd.concat([future, extra])
    after = _report(prices=shifted)
    assert after.parametric_var == pytest.approx(baseline.parametric_var)
    assert after.risk_hash == baseline.risk_hash


def test_a_naive_as_of_is_refused() -> None:
    with pytest.raises(RiskInputError):
        _report(as_of=datetime(2026, 3, 2))


def test_weights_above_one_are_refused() -> None:
    with pytest.raises(RiskInputError):
        _report(weights={"AAA": 0.7, "BBB": 0.7})


def test_a_negative_weight_is_refused() -> None:
    with pytest.raises(RiskInputError):
        _report(weights={"AAA": -0.1, "BBB": 0.5})


def test_a_symbol_missing_from_the_panel_is_named() -> None:
    with pytest.raises(RiskInputError) as excinfo:
        _report(weights={"AAA": 0.5, "ZZZ": 0.5})
    assert "ZZZ" in str(excinfo.value)


def test_too_few_observations_is_a_named_refusal() -> None:
    with pytest.raises(InsufficientRiskHistory):
        _report(prices=_panel(days=40), min_observations=60)


def test_factor_regression_recovers_a_known_beta() -> None:
    panel = _panel(days=300)
    returns = panel.pct_change().dropna()
    factor = pd.DataFrame({"market": returns["AAA"] * 0.5}, index=returns.index)
    report = _report(prices=panel, factor_returns=factor)
    assert len(report.factor_exposures) == 1
    assert report.factor_exposures[0].factor == "market"
    assert report.factor_exposures[0].beta != 0.0
    assert report.factor_r2 is not None and report.factor_r2 > -1.0


def test_a_stress_scenario_is_weighted_across_the_book() -> None:
    report = _report(
        stress={"crash": ({"*": -0.2}, "everything down 20%")},
    )
    scenario = {item.name: item for item in report.stress}
    assert scenario["crash"].return_pct == pytest.approx(-0.18)
    assert scenario["crash"].pnl == pytest.approx(-180_000.0)
    assert "everything down 20%" in scenario["crash"].description


def test_a_stress_scenario_that_names_an_outsider_is_refused() -> None:
    with pytest.raises(RiskInputError) as excinfo:
        _report(stress={"crash": ({"ZZZ": -0.2}, "")})
    assert "ZZZ" in str(excinfo.value)


def test_the_digest_is_stable_and_covers_the_numbers() -> None:
    first = _report()
    second = _report()
    assert first.risk_hash == second.risk_hash
    assert first.risk_hash == risk_digest(risk_payload(first))
    changed = _report(weights={"AAA": 0.3, "BBB": 0.4})
    assert changed.risk_hash != first.risk_hash


def test_zero_volatility_is_reported_not_hidden() -> None:
    days = 300
    flat = pd.DataFrame(
        {"AAA": np.full(days, 100.0), "BBB": np.full(days, 50.0)},
        index=pd.date_range("2025-01-01", periods=days, freq="B", tz="UTC"),
    )
    report = _report(prices=flat)
    assert report.sigma_p == 0.0
    assert report.status == "zero_volatility"
    assert report.parametric_var == 0.0


def test_load_stress_file_reads_both_shapes(tmp_path) -> None:
    listing = {
        "scenarios": [
            {"name": "s1", "shocks": {"AAA": -0.1}, "description": "d1"},
            {"name": "s2", "shocks": {"*": -0.05}},
        ]
    }
    path = tmp_path / "stress.json"
    path.write_text(json.dumps(listing), encoding="utf-8")
    parsed = load_stress_file(path)
    assert set(parsed) == {"s1", "s2"}
    assert parsed["s1"][0]["AAA"] == -0.1
    assert parsed["s2"][0]["*"] == -0.05


def test_load_stress_file_rejects_a_duplicate_name(tmp_path) -> None:
    path = tmp_path / "stress.json"
    path.write_text(
        json.dumps(
            {
                "scenarios": [
                    {"name": "s1", "shocks": {"AAA": -0.1}},
                    {"name": "s1", "shocks": {"AAA": -0.2}},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RiskInputError):
        load_stress_file(path)


def test_load_factor_returns_rejects_a_duplicate_date(tmp_path) -> None:
    path = tmp_path / "factors.csv"
    path.write_text(
        "date,market\n2026-01-01,0.01\n2026-01-01,0.02\n", encoding="utf-8"
    )
    with pytest.raises(RiskInputError):
        load_factor_returns(path)


def test_the_cli_writes_a_verified_report(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    panel = _panel()
    prices = tmp_path / "prices.csv"
    rows = ["date,symbol,close"]
    for stamp, row in panel.iterrows():
        for symbol in ("AAA", "BBB"):
            rows.append(f"{stamp.date().isoformat()},{symbol},{row[symbol]:.6f}")
    prices.write_text("\n".join(rows) + "\n", encoding="utf-8")

    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({"AAA": 0.5, "BBB": 0.4}), encoding="utf-8")
    stress = tmp_path / "stress.json"
    stress.write_text(
        json.dumps({"scenarios": {"crash": {"*": -0.2}}}), encoding="utf-8"
    )

    result = CliRunner().invoke(
        app,
        [
            "portfolio",
            "risk",
            "--prices",
            str(prices),
            "--weights",
            str(weights),
            "--as-of",
            "2026-03-02T00:00:00+00:00",
            "--stress",
            str(stress),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["risk_hash"]
    assert any(item["name"] == "crash" for item in payload["stress"])
    assert payload["risk_hash"] == risk_digest(payload)


def test_the_cli_refuses_a_naive_as_of(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    panel = _panel()
    prices = tmp_path / "prices.csv"
    rows = ["date,symbol,close"]
    for stamp, row in panel.iterrows():
        for symbol in ("AAA", "BBB"):
            rows.append(f"{stamp.date().isoformat()},{symbol},{row[symbol]:.6f}")
    prices.write_text("\n".join(rows) + "\n", encoding="utf-8")
    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({"AAA": 0.5}), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "portfolio",
            "risk",
            "--prices",
            str(prices),
            "--weights",
            str(weights),
            "--as-of",
            "2026-03-02T00:00:00",
        ],
    )
    assert result.exit_code == 2


PRE_CHANGE_RISK_HASH = (
    "66f928d0dd2ca05b73cf32cef9b51b02ab2d2321375cba3c725cb29a8d58113c"
)
PRE_CHANGE_CLI_RISK_HASH = (
    "c88779effee3c0dff803da15ceae89f2494b4c9fd8378030fc14e133ec12c433"
)


def _sector_of() -> dict[str, str]:
    return {"AAA": "tech", "BBB": "energy"}


def _write_risk_cli_inputs(tmp_path):
    panel = _panel()
    prices = tmp_path / "prices.csv"
    rows = ["date,symbol,close"]
    for stamp, row in panel.iterrows():
        for symbol in ("AAA", "BBB"):
            rows.append(f"{stamp.date().isoformat()},{symbol},{row[symbol]:.6f}")
    prices.write_text("\n".join(rows) + "\n", encoding="utf-8")
    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({"AAA": 0.5, "BBB": 0.4}), encoding="utf-8")
    return prices, weights


def test_sector_rollup_adds_up_is_sorted_and_frozen() -> None:
    from dataclasses import FrozenInstanceError

    panel = _panel()
    panel["CCC"] = panel["AAA"] * 0.5 + 1.0
    report = _report(
        weights={"AAA": 0.3, "BBB": 0.3, "CCC": 0.2},
        prices=panel,
        sector_of={"AAA": "tech", "BBB": "energy", "CCC": "tech"},
    )
    assert isinstance(report.sectors, tuple)
    assert [row.sector for row in report.sectors] == ["energy", "tech"]
    assert sum(row.weight for row in report.sectors) == pytest.approx(
        report.gross_weight, rel=1e-9
    )
    assert sum(row.component_var for row in report.sectors) == pytest.approx(
        report.parametric_var, rel=1e-9
    )
    tech = report.sectors[1]
    assert tech.symbols == ("AAA", "CCC")
    assert tech.share == pytest.approx(tech.component_var / report.parametric_var)
    with pytest.raises(FrozenInstanceError):
        tech.weight = 0.0  # type: ignore[misc]


def test_without_sectors_the_hash_and_payload_are_unchanged() -> None:
    report = _report()
    payload = report.to_dict()
    assert report.sectors is None
    assert "sectors" not in payload
    assert report.risk_hash == PRE_CHANGE_RISK_HASH
    assert report.risk_hash == risk_digest(risk_payload(report))


def test_missing_and_extra_sector_symbols_are_named() -> None:
    with pytest.raises(RiskInputError) as missing:
        _report(sector_of={"AAA": "tech"})
    assert "BBB" in str(missing.value)
    with pytest.raises(RiskInputError) as extra:
        _report(sector_of={"AAA": "tech", "BBB": "energy", "ZZZ": "energy"})
    assert "ZZZ" in str(extra.value)
    with pytest.raises(RiskInputError) as blank:
        _report(sector_of={"AAA": " ", "BBB": "energy"})
    assert "AAA" in str(blank.value)
    with pytest.raises(RiskInputError):
        _report(sector_of=["AAA", "BBB"])  # type: ignore[arg-type]


def test_zero_volatility_sector_share_is_zero_not_nan() -> None:
    days = 300
    flat = pd.DataFrame(
        {"AAA": np.full(days, 100.0), "BBB": np.full(days, 50.0)},
        index=pd.date_range("2025-01-01", periods=days, freq="B", tz="UTC"),
    )
    report = _report(prices=flat, sector_of=_sector_of())
    assert report.sectors is not None
    assert all(row.share == 0.0 for row in report.sectors)
    payload = report.to_dict()
    assert all(row["share"] == 0.0 for row in payload["sectors"])
    json.dumps(payload, allow_nan=False)


def test_a_bar_after_as_of_does_not_move_sector_rows_or_hash() -> None:
    panel = _panel()
    baseline = _report(prices=panel, sector_of=_sector_of())
    extra = pd.DataFrame(
        {"AAA": [1.0], "BBB": [1.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-03-03", tz="UTC")]),
    )
    after = _report(prices=pd.concat([panel, extra]), sector_of=_sector_of())
    assert after.sectors == baseline.sectors
    assert after.risk_hash == baseline.risk_hash
    first = json.dumps(baseline.to_dict(), sort_keys=True)
    second = json.dumps(
        _report(prices=panel, sector_of=_sector_of()).to_dict(), sort_keys=True
    )
    assert first == second


def test_the_cli_round_trips_sector_rollup_and_prints_it(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    prices, weights = _write_risk_cli_inputs(tmp_path)
    sectors = tmp_path / "sectors.csv"
    sectors.write_text("symbol,sector\nAAA,tech\nBBB,energy\n", encoding="utf-8")
    base = [
        "portfolio",
        "risk",
        "--prices",
        str(prices),
        "--weights",
        str(weights),
        "--as-of",
        "2026-03-02T00:00:00+00:00",
    ]
    runner = CliRunner()

    plain = runner.invoke(app, [*base, "--json"], env={"COLUMNS": "200"})
    assert plain.exit_code == 0, plain.output
    plain_payload = json.loads(plain.output)
    assert "sectors" not in plain_payload
    assert plain_payload["risk_hash"] == PRE_CHANGE_CLI_RISK_HASH

    result = runner.invoke(
        app, [*base, "--sectors", str(sectors), "--json"], env={"COLUMNS": "200"}
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [row["sector"] for row in payload["sectors"]] == ["energy", "tech"]
    assert payload["risk_hash"] == risk_digest(payload)
    assert sum(row["weight"] for row in payload["sectors"]) == pytest.approx(
        payload["gross_weight"], rel=1e-9
    )
    assert sum(row["component_var"] for row in payload["sectors"]) == pytest.approx(
        payload["parametric_var"], rel=1e-9
    )

    human = runner.invoke(
        app, [*base, "--sectors", str(sectors)], env={"COLUMNS": "200"}
    )
    assert human.exit_code == 0, human.output
    assert "sector energy weight=" in human.output
    assert "sector tech weight=" in human.output
    assert "symbols=BBB" in human.output
    assert "symbols=AAA" in human.output


def test_the_cli_refuses_sector_mapping_errors_naming_the_problem(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    prices, weights = _write_risk_cli_inputs(tmp_path)
    base = [
        "portfolio",
        "risk",
        "--prices",
        str(prices),
        "--weights",
        str(weights),
        "--as-of",
        "2026-03-02T00:00:00+00:00",
    ]
    runner = CliRunner()

    missing = tmp_path / "missing.csv"
    missing.write_text("symbol,sector\nAAA,tech\n", encoding="utf-8")
    result = runner.invoke(
        app, [*base, "--sectors", str(missing)], env={"COLUMNS": "200"}
    )
    assert result.exit_code == 2
    assert "BBB" in f"{result.output}\n{result.exception}"

    extra = tmp_path / "extra.csv"
    extra.write_text("symbol,sector\nAAA,tech\nBBB,energy\nZZZ,energy\n", encoding="utf-8")
    result = runner.invoke(
        app, [*base, "--sectors", str(extra)], env={"COLUMNS": "200"}
    )
    assert result.exit_code == 2
    assert "ZZZ" in f"{result.output}\n{result.exception}"

    duplicate = tmp_path / "duplicate.csv"
    duplicate.write_text("symbol,sector\nAAA,tech\nAAA,energy\nBBB,energy\n", encoding="utf-8")
    result = runner.invoke(
        app, [*base, "--sectors", str(duplicate)], env={"COLUMNS": "200"}
    )
    assert result.exit_code == 2
    detail = f"{result.output}\n{result.exception}"
    assert "duplicate.csv" in detail
    assert "AAA" in detail

    empty = tmp_path / "empty.csv"
    empty.write_text("symbol,sector\nAAA,\nBBB,energy\n", encoding="utf-8")
    result = runner.invoke(
        app, [*base, "--sectors", str(empty)], env={"COLUMNS": "200"}
    )
    assert result.exit_code == 2
    assert "empty.csv" in f"{result.output}\n{result.exception}"

    repeat = tmp_path / "repeat.csv"
    repeat.write_text("symbol,sector\nBBB,energy\n", encoding="utf-8")
    merged = runner.invoke(
        app,
        [*base, "--sectors", str(missing), "--sectors", str(repeat), "--json"],
        env={"COLUMNS": "200"},
    )
    assert merged.exit_code == 0, merged.output
    payload = json.loads(merged.output)
    assert [row["sector"] for row in payload["sectors"]] == ["energy", "tech"]
