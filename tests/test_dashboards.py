from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from janus.analysis.dashboards import (
    MarketDashboard,
    build_market_dashboard,
    build_sector_dashboard,
    build_stock_dashboard,
)
from janus.contracts import CONTRACT_MODELS, SCHEMA_VERSION, check_schema, export_schema
from janus.markets import MARKETS


def test_market_dashboard_round_trip() -> None:
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    dashboard = build_market_dashboard(
        as_of=as_of,
        regime="risk-on",
        breadth={"percent_above_ma": 0.6, "mcclellan": 12.0},
        volatility={"volatility": 0.2, "percentile": 0.4},
        indices={"SPX": 5000.0, "NDX": 18000.0},
        features_hash="abc123",
    )

    assert dashboard.regime == "risk-on"
    assert "risk-on" in dashboard.model_dump_json()
    assert dashboard.as_of == as_of


def test_sector_dashboard_rows() -> None:
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sectors = pd.DataFrame(
        {
            "relative_return_63d": [0.1, -0.1],
            "rs_ratio": [105.0, 95.0],
            "rs_momentum": [102.0, 98.0],
            "quadrant": ["leading", "lagging"],
            "breadth": [0.7, 0.3],
        },
        index=["Technology", "Energy"],
    )
    dashboard = build_sector_dashboard(
        as_of=as_of, benchmark="SPX", sectors=sectors, features_hash="abc123"
    )

    assert dashboard.benchmark == "SPX"
    assert [row.sector for row in dashboard.sectors] == ["Technology", "Energy"]
    assert dashboard.sectors[0].quadrant == "leading"


def test_stock_dashboard_and_contract_schema() -> None:
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    dashboard = build_stock_dashboard(
        as_of=as_of,
        entity_id="AAPL",
        close=200.0,
        features={"rsi_14": 58.0, "feature_version": "v1"},
        features_hash="abc123",
    )

    assert dashboard.entity_id == "AAPL"
    assert dashboard.features["rsi_14"] == 58.0
    for name in ("MarketDashboard", "SectorRow", "SectorDashboard", "StockDashboard"):
        assert name in CONTRACT_MODELS

# --- #584: the panel names its market (schema v6) ---------------------------


def _panel(**overrides: object) -> MarketDashboard:
    fields: dict[str, object] = {
        "as_of": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "regime": "risk-on",
        "breadth": {"percent_above_ma": 0.6},
        "volatility": {"volatility": 0.2},
        "indices": {"SPX": 5000.0},
        "features_hash": "abc123",
    }
    fields.update(overrides)
    return MarketDashboard(**fields)  # type: ignore[arg-type]


def test_market_defaults_to_xnys() -> None:
    assert _panel().market == "XNYS"
    built = build_market_dashboard(
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        regime="risk-on",
        breadth={},
        volatility={},
        indices={},
        features_hash="x",
    )
    assert built.market == "XNYS"


def test_market_roundtrip() -> None:
    panel = _panel(market="XSHG")

    again = MarketDashboard.model_validate_json(panel.model_dump_json())

    assert again.market == "XSHG"
    assert again.as_of == panel.as_of
    assert again.model_dump() == panel.model_dump()


def test_market_field_is_mic_only() -> None:
    assert _panel(market="XHKG").market == "XHKG"

    for refused in ("HKEX", "xshg"):
        with pytest.raises(ValidationError) as excinfo:
            _panel(market=refused)

        assert refused in str(excinfo.value)


def test_unknown_market() -> None:
    with pytest.raises(ValueError) as excinfo:
        _panel(market="XLON")

    message = str(excinfo.value)
    assert "XLON" in message
    assert "XNYS" in message
    with pytest.raises(ValueError):
        build_market_dashboard(
            as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
            regime="risk-on",
            breadth={},
            volatility={},
            indices={},
            features_hash="x",
            market="XLON",
        )


def test_v5_backcompat() -> None:
    v5 = {
        "as_of": "2026-01-01T00:00:00Z",
        "regime": "risk-on",
        "breadth": {"percent_above_ma": 0.6},
        "volatility": {"volatility": 0.2},
        "indices": {"SPX": 5000.0},
        "features_hash": "abc123",
        "regime_probabilities": {},
        "regime_stability": None,
        "regime_model": None,
        "drift": {},
    }

    loaded = MarketDashboard.model_validate(v5)
    assert loaded.market == "XNYS"
    assert "market" in loaded.model_dump()


def test_schema_version_six_and_market_enum() -> None:
    schema = export_schema()

    assert SCHEMA_VERSION == 6
    assert schema["schema_version"] == 6
    market = schema["$defs"]["MarketDashboard"]["properties"]["market"]
    assert market["enum"] == sorted(MARKETS)
    assert market["default"] == "XNYS"
    ok, reason = check_schema("schemas/janus.schema.json")
    assert ok, reason


def test_schema_enum_matches_model() -> None:
    model_enum = MarketDashboard.model_json_schema()["properties"]["market"]["enum"]
    published = json.loads(
        Path("schemas/janus.schema.json").read_text(encoding="utf-8")
    )["$defs"]["MarketDashboard"]["properties"]["market"]["enum"]

    assert model_enum == sorted(MARKETS)
    assert published == model_enum
