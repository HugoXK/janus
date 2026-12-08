from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.portfolio.optimizer import (
    InfeasibleConstraints,
    InsufficientOptimizerHistory,
    OptimizerError,
    covariance_from_prices,
    digest_payload,
    optimize,
)

runner = CliRunner()
AS_OF = datetime(2026, 2, 10, tzinfo=timezone.utc)


def _panel() -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=260, freq="B", tz="UTC")
    index = np.arange(len(dates), dtype=float)
    return pd.DataFrame(
        {
            "AAA": 100.0 * np.exp(0.0004 * index + 0.02 * np.sin(index / 7.0)),
            "BBB": 80.0 * np.exp(0.0002 * index + 0.03 * np.cos(index / 9.0)),
            "CCC": 50.0 * np.exp(0.0003 * index + 0.01 * np.sin(index / 5.0)),
        },
        index=dates,
    )


def _covariance() -> pd.DataFrame:
    covariance, _ = covariance_from_prices(_panel(), as_of=AS_OF)
    return covariance


def _write_prices(path: Path) -> None:
    panel = _panel()
    rows = [
        {"date": stamp.date().isoformat(), "symbol": symbol, "close": float(value)}
        for stamp, row in panel.iterrows()
        for symbol, value in row.items()
    ]
    pd.DataFrame(rows).to_csv(path, index=False)


def test_mean_variance_respects_the_box_sector_and_gross_caps() -> None:
    report = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
        max_weight=0.4,
        gross=0.9,
        sector_of={"AAA": "tech", "BBB": "tech", "CCC": "energy"},
        sector_max={"tech": 0.5, "energy": 0.4},
    )

    weights = {item.symbol: item.weight for item in report.weights}
    assert all(0.0 <= weight <= 0.4 for weight in weights.values())
    assert sum(weights.values()) <= 0.9 + 1e-12
    assert weights["AAA"] + weights["BBB"] <= 0.5 + 1e-12
    assert weights["CCC"] <= 0.4 + 1e-12
    assert report.cash_weight == pytest.approx(1.0 - sum(weights.values()), abs=1e-12)
    assert report.status in {"ok", "zero_allocation"}


def test_the_same_inputs_produce_the_same_weights_and_digest() -> None:
    first = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
    )
    second = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
    )

    assert first.to_dict() == second.to_dict()
    payload = digest_payload(first)
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert digest == first.optimizer_hash


def test_risk_parity_has_near_equal_risk_contributions() -> None:
    report = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
        objective="risk-parity",
        max_weight=1.0,
        gross=1.0,
    )

    contributions = [item.risk_contribution for item in report.weights]
    assert max(contributions) - min(contributions) < 1e-6 * max(1.0, max(contributions))


def test_an_impossible_sector_cap_is_a_typed_refusal() -> None:
    with pytest.raises(InfeasibleConstraints, match="zero cap"):
        optimize(
            _covariance(),
            {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
            as_of=AS_OF,
            objective="risk-parity",
            max_weight=1.0,
            gross=1.0,
            sector_of={"AAA": "tech", "BBB": "tech", "CCC": "energy"},
            sector_max={"tech": 0.0},
        )


def test_turnover_cap_limits_the_move_from_the_current_book() -> None:
    current = {"AAA": 0.3, "BBB": 0.3, "CCC": 0.3}
    report = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
        max_weight=1.0,
        gross=1.0,
        current_weights=current,
        max_turnover=0.02,
        cost_bps=10.0,
    )

    assert report.turnover <= 0.02 + 1e-12
    assert report.cost >= 0.0


def test_a_missing_expected_return_is_refused_by_name() -> None:
    with pytest.raises(OptimizerError, match="expected_returns missing: CCC"):
        optimize(
            _covariance(),
            {"AAA": 0.10, "BBB": 0.08},
            as_of=AS_OF,
        )


def test_a_short_panel_is_insufficient_history() -> None:
    panel = _panel().tail(20)
    with pytest.raises(InsufficientOptimizerHistory, match="aligned returns"):
        covariance_from_prices(panel, as_of=AS_OF)


def test_cli_emits_json_with_the_published_hash(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_prices(prices)

    result = runner.invoke(
        app,
        [
            "portfolio",
            "optimize",
            "--prices",
            str(prices),
            "--as-of",
            AS_OF.isoformat(),
            "--return",
            "AAA=0.10",
            "--return",
            "BBB=0.08",
            "--return",
            "CCC=0.06",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["objective"] == "mean-variance"
    assert len(payload["weights"]) == 3
    assert len(payload["optimizer_hash"]) == 64
    assert payload["status"] in {"ok", "zero_allocation"}


def test_cli_requires_every_priced_symbol(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_prices(prices)

    result = runner.invoke(
        app,
        [
            "portfolio",
            "optimize",
            "--prices",
            str(prices),
            "--as-of",
            AS_OF.isoformat(),
            "--return",
            "AAA=0.10",
        ],
    )

    assert result.exit_code == 3
    assert "expected_returns missing" in result.output


def test_cli_rejects_a_naive_as_of_at_the_usage_boundary(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_prices(prices)

    result = runner.invoke(
        app,
        [
            "portfolio",
            "optimize",
            "--prices",
            str(prices),
            "--as-of",
            "2026-02-10T00:00:00",
            "--return",
            "AAA=0.10",
        ],
    )

    assert result.exit_code == 2
    assert "timezone" in result.output.lower()


def test_a_turnover_cap_that_the_projection_cannot_keep_is_a_typed_refusal() -> None:
    """A held name above the box needs turnover the caller forbade.

    Interpolating toward ``--current`` and then re-projecting can push the
    realised move back over the cap; that case must be a refusal, never a
    report that keeps ``status=ok`` while ``turnover`` exceeds ``--max-turnover``.
    """

    with pytest.raises(InfeasibleConstraints, match="turnover"):
        optimize(
            _covariance(),
            {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
            as_of=AS_OF,
            max_weight=0.10,
            gross=0.95,
            current_weights={"AAA": 0.5, "BBB": 0.0, "CCC": 0.0},
            max_turnover=0.05,
        )


def test_a_feasible_turnover_cap_is_kept_on_the_reported_weights() -> None:
    report = optimize(
        _covariance(),
        {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
        as_of=AS_OF,
        max_weight=0.10,
        gross=0.95,
        current_weights={"AAA": 0.5, "BBB": 0.0, "CCC": 0.0},
        max_turnover=0.30,
    )

    assert report.status == "ok"
    assert report.turnover <= 0.30 + 1e-12


def test_a_current_weight_outside_the_panel_is_refused_by_name() -> None:
    """A held name with no price cannot be traded or priced; dropping it
    understates turnover, cost and cash, so it is refused instead."""

    with pytest.raises(OptimizerError, match="ZZZ"):
        optimize(
            _covariance(),
            {"AAA": 0.10, "BBB": 0.08, "CCC": 0.06},
            as_of=AS_OF,
            current_weights={"AAA": 0.1, "ZZZ": 0.6},
        )


def test_the_reference_doc_does_not_deny_the_allocator() -> None:
    doc = (Path(__file__).resolve().parent.parent / "docs" / "PORTFOLIO.md").read_text(
        encoding="utf-8"
    )

    assert "No optimiser." not in doc
    assert "portfolio optimize" in doc


def _current_file(tmp_path: Path, weights: dict[str, float]) -> Path:
    path = tmp_path / "current.json"
    path.write_text(json.dumps(weights), encoding="utf-8")
    return path


def test_cli_refuses_a_turnover_cap_the_box_makes_impossible(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_prices(prices)
    current = _current_file(tmp_path, {"AAA": 0.5})

    result = runner.invoke(
        app,
        [
            "portfolio",
            "optimize",
            "--prices",
            str(prices),
            "--as-of",
            AS_OF.isoformat(),
            "--return",
            "AAA=0.10",
            "--return",
            "BBB=0.08",
            "--return",
            "CCC=0.06",
            "--max-weight",
            "0.1",
            "--gross",
            "0.95",
            "--current",
            str(current),
            "--max-turnover",
            "0.05",
        ],
    )

    assert result.exit_code == 3, result.output
    assert "turnover cap 0.05 cannot be met" in result.output
    assert "Traceback" not in result.output


def test_cli_refuses_a_current_name_the_panel_does_not_price(tmp_path: Path) -> None:
    prices = tmp_path / "prices.csv"
    _write_prices(prices)
    current = _current_file(tmp_path, {"AAA": 0.1, "ZZZ": 0.6})

    result = runner.invoke(
        app,
        [
            "portfolio",
            "optimize",
            "--prices",
            str(prices),
            "--as-of",
            AS_OF.isoformat(),
            "--return",
            "AAA=0.10",
            "--return",
            "BBB=0.08",
            "--return",
            "CCC=0.06",
            "--current",
            str(current),
        ],
    )

    assert result.exit_code == 3, result.output
    assert "current_weights names outside the covariance panel: ZZZ" in result.output
