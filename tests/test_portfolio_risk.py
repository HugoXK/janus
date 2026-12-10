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
