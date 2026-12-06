from __future__ import annotations

import math
from datetime import datetime
from typing import Annotated, Any

import pandas as pd
from pydantic import Field, field_validator

from ..markets import MARKETS
from ..memory.models import UtcModel

# The wire contract names one market per panel, MIC-only. The enum is generated
# from the registry so there is no second list to drift, and validation accepts
# exactly that enum: an alias such as `HKEX` is a CLI convenience that
# `resolve_market()` rewrites, not a wire value.
MarketCode = Annotated[str, Field(json_schema_extra={"enum": sorted(MARKETS)})]


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(number) or math.isinf(number):
        return default
    return number


class MarketDashboard(UtcModel):
    market: MarketCode = "XNYS"
    as_of: datetime
    regime: str
    breadth: dict[str, float]
    volatility: dict[str, float]
    indices: dict[str, float]
    features_hash: str
    # Additive surface for the probabilistic regime model (#34). The rule-based
    # `regime` label above stays the default field; these fields are empty when
    # no model has run, so an existing dashboard payload is unchanged.
    regime_probabilities: dict[str, float] = {}
    regime_stability: float | None = None
    regime_model: str | None = None
    # Calibration drift per horizon and per regime (#42). Empty when the panel
    # was built without ledger evidence, so existing payloads are unchanged.
    drift: dict[str, Any] = {}

    @field_validator("market")
    @classmethod
    def _mic_only(cls, value: str) -> str:
        if value not in MARKETS:
            raise ValueError(f"market must be one of {sorted(MARKETS)}; got {value!r}")
        return value


class SectorRow(UtcModel):
    sector: str
    relative_return_63d: float
    rs_ratio: float
    rs_momentum: float
    quadrant: str
    breadth: float


class SectorDashboard(UtcModel):
    as_of: datetime
    benchmark: str
    sectors: list[SectorRow]
    features_hash: str


class StockDashboard(UtcModel):
    as_of: datetime
    entity_id: str
    close: float
    features: dict[str, Any]
    features_hash: str


def build_market_dashboard(
    *,
    as_of: datetime,
    market: str = "XNYS",
    regime: str,
    breadth: dict[str, float],
    volatility: dict[str, float],
    indices: dict[str, float],
    features_hash: str,
    regime_probabilities: dict[str, float] | None = None,
    regime_stability: float | None = None,
    regime_model: str | None = None,
    drift: dict[str, Any] | None = None,
) -> MarketDashboard:
    return MarketDashboard(
        market=market,
        as_of=as_of,
        regime=regime,
        breadth={key: _finite(value) for key, value in breadth.items()},
        volatility={key: _finite(value) for key, value in volatility.items()},
        indices={key: _finite(value) for key, value in indices.items()},
        features_hash=features_hash,
        regime_probabilities={
            key: _finite(value)
            for key, value in (regime_probabilities or {}).items()
        },
        regime_stability=(
            None if regime_stability is None else _finite(regime_stability)
        ),
        regime_model=regime_model,
        drift=dict(drift or {}),
    )


def build_sector_dashboard(
    *,
    as_of: datetime,
    benchmark: str,
    sectors: pd.DataFrame,
    features_hash: str,
) -> SectorDashboard:
    rows = []
    for sector, row in sectors.iterrows():
        rows.append(
            SectorRow(
                sector=str(sector),
                relative_return_63d=_finite(row.get("relative_return_63d")),
                rs_ratio=_finite(row.get("rs_ratio"), 100.0),
                rs_momentum=_finite(row.get("rs_momentum"), 100.0),
                quadrant=str(row.get("quadrant", "neutral")),
                breadth=_finite(row.get("breadth")),
            )
        )
    return SectorDashboard(
        as_of=as_of,
        benchmark=benchmark,
        sectors=rows,
        features_hash=features_hash,
    )


def build_stock_dashboard(
    *,
    as_of: datetime,
    entity_id: str,
    close: float,
    features: dict[str, Any],
    features_hash: str,
) -> StockDashboard:
    return StockDashboard(
        as_of=as_of,
        entity_id=entity_id,
        close=_finite(close),
        features=features,
        features_hash=features_hash,
    )
