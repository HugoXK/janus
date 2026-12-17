"""`janus_portfolio_budget` is a read tool with one job: hand back the payload.

The arithmetic lives in `portfolio/risk_budget.py` and is tested there. What is
tested here is the wiring — that the tool takes CSV *text* (an MCP caller has no
filesystem), that it returns exactly `BudgetReport.to_dict()`, and that a bad
input arrives as a typed error rather than a traceback.
"""

from __future__ import annotations

import io
import json
from datetime import datetime

import pandas as pd
import pytest

from janus.analysis.factors import load_panel_csv
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.portfolio.risk_budget import BudgetInputError, budget_payload, risk_budget

AS_OF = "2026-02-27T00:00:00+00:00"
FORECASTS = {"AAA": 0.62, "BBB": 0.55}


def panel_csv(periods: int = 90) -> str:
    dates = pd.bdate_range(end="2026-02-27", periods=periods)
    rows = []
    for index, stamp in enumerate(dates):
        rows.append(
            {
                "date": stamp.strftime("%Y-%m-%d"),
                "symbol": "AAA",
                "close": 100.0 * 1.002**index,
                "volume": 1_000_000.0,
            }
        )
        rows.append(
            {
                "date": stamp.strftime("%Y-%m-%d"),
                "symbol": "BBB",
                "close": 50.0 * (1.0 + 0.001 * ((index % 5) - 2)),
                "volume": 500_000.0,
            }
        )
    return pd.DataFrame(rows).to_csv(index=False)


def _service() -> JanusService:
    return JanusService(JanusStore(":memory:"))


def _module_payload(**overrides):
    panel, volumes = load_panel_csv(io.StringIO(panel_csv()))
    report = risk_budget(
        FORECASTS,
        panel,
        volumes=volumes,
        as_of=datetime.fromisoformat(AS_OF),
        equity=1_000_000.0,
        drawdown_budget=0.15,
        horizon_days=20,
        confidence=0.95,
        max_weight=0.10,
        participation_rate=0.10,
        **overrides,
    )
    return {**budget_payload(report), "budget_hash": report.budget_hash}


def test_the_tool_returns_exactly_the_report_payload() -> None:
    payload = _service().portfolio_budget(
        prices_csv=panel_csv(),
        as_of=AS_OF,
        equity=1_000_000.0,
        forecasts=FORECASTS,
    )

    # The served record carries its provenance marker beside the report
    # payload (#495); everything else is the module's own document.
    assert {key: value for key, value in payload.items() if key != "provenance"} == (
        _module_payload()
    )
    assert payload["provenance"] == "computed"
    # Strict JSON: a NaN would come out as a bare token and read as valid.
    assert "NaN" not in json.dumps(payload, allow_nan=False)


def test_the_slice_two_keys_follow_the_same_rule_as_the_hash() -> None:
    service = _service()
    plain = service.portfolio_budget(
        prices_csv=panel_csv(), as_of=AS_OF, equity=1_000_000.0, forecasts=FORECASTS
    )
    shrunk = service.portfolio_budget(
        prices_csv=panel_csv(),
        as_of=AS_OF,
        equity=1_000_000.0,
        forecasts=FORECASTS,
        shrinkage=0.5,
        sector_of={"AAA": "tech", "BBB": "tech"},
    )

    assert "shrinkage_applied" not in plain and "sector_weights" not in plain
    assert shrunk["shrinkage_applied"] == 0.5
    assert [item["sector"] for item in shrunk["sector_weights"]] == ["tech"]


def test_a_panel_without_the_volume_column_names_the_input() -> None:
    csv = "\n".join(
        ",".join(line.split(",")[:3]) for line in panel_csv().strip().splitlines()
    )

    with pytest.raises(ValueError, match=r"^prices_csv: "):
        _service().portfolio_budget(
            prices_csv=csv, as_of=AS_OF, equity=1_000_000.0, forecasts=FORECASTS
        )


def test_a_sector_map_that_misses_a_name_is_refused_by_name() -> None:
    with pytest.raises(Exception, match="missing a sector for BBB"):
        _service().portfolio_budget(
            prices_csv=panel_csv(),
            as_of=AS_OF,
            equity=1_000_000.0,
            forecasts=FORECASTS,
            sector_of={"AAA": "tech"},
        )


# --- #912: shrinkage="auto" ------------------------------------------------


def three_name_panel_csv(periods: int = 90) -> str:
    dates = pd.bdate_range(end="2026-02-27", periods=periods)
    patterns = {
        "AAA": [0.01, 0.0, -0.01, 0.0],
        "BBB": [0.0, 0.02, 0.0, -0.02],
        "CCC": [0.005, -0.002, 0.004, -0.001],
    }
    rows = []
    for symbol, pattern in patterns.items():
        closes = [100.0]
        for index in range(periods - 1):
            closes.append(closes[-1] * (1.0 + pattern[index % len(pattern)]))
        for stamp, close in zip(dates, closes):
            rows.append(
                {
                    "date": stamp.strftime("%Y-%m-%d"),
                    "symbol": symbol,
                    "close": close,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows).to_csv(index=False)


def test_auto_shrinkage_runs_through_the_service_and_matches_the_module() -> None:
    csv = three_name_panel_csv()
    forecasts = {"AAA": 0.62, "BBB": 0.55, "CCC": 0.60}

    payload = _service().portfolio_budget(
        prices_csv=csv,
        as_of=AS_OF,
        equity=1_000_000.0,
        forecasts=forecasts,
        shrinkage="auto",
    )

    panel, volumes = load_panel_csv(io.StringIO(csv))
    report = risk_budget(
        forecasts,
        panel,
        volumes=volumes,
        as_of=datetime.fromisoformat(AS_OF),
        equity=1_000_000.0,
        drawdown_budget=0.15,
        horizon_days=20,
        confidence=0.95,
        max_weight=0.10,
        participation_rate=0.10,
        shrinkage="auto",
    )
    expected = {**budget_payload(report), "budget_hash": report.budget_hash}
    assert {key: value for key, value in payload.items() if key != "provenance"} == (
        expected
    )
    assert payload["provenance"] == "computed"
    assert 0.0 < payload["shrinkage_applied"] < 1.0
    assert payload["shrinkage_applied"] == pytest.approx(
        report.shrinkage_applied, abs=1e-15
    )
    assert "NaN" not in json.dumps(payload, allow_nan=False)


@pytest.mark.parametrize("shrinkage", ["AUTO", "banana", 1.5])
def test_auto_shrinkage_refuses_unsupported_values_by_name(shrinkage) -> None:
    with pytest.raises(BudgetInputError, match=r"shrinkage must be .*auto"):
        _service().portfolio_budget(
            prices_csv=panel_csv(),
            as_of=AS_OF,
            equity=1_000_000.0,
            forecasts=FORECASTS,
            shrinkage=shrinkage,
        )
