"""Point-in-time earnings-quality analytics over as-filed fundamentals.

The module reads stored ``Observation.value`` dicts as ``data.sec_edgar`` writes
them. It never fetches, parses a raw blob, or writes: the caller supplies the
observations that were visible at ``as_of``, and every metric is a pure
function over those rows.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from ..memory.models import Observation

REVENUE_CONCEPTS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
)
NET_INCOME_CONCEPT = "NetIncomeLoss"
CFO_CONCEPTS = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
MIN_STABILITY_PERIODS = 3


class EarningsInputError(ValueError):
    """Invalid input the caller must fix (CLI exit 2)."""


class EarningsDataError(ValueError):
    """Insufficient data for a metric (CLI exit 3)."""


@dataclass(frozen=True)
class NetMarginPeriod:
    period_end: date
    revenue: float
    net_income: float
    margin: float
    observation_id: str
    filed: date

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_end": self.period_end.isoformat(),
            "revenue": self.revenue,
            "net_income": self.net_income,
            "margin": self.margin,
            "observation_id": self.observation_id,
            "filed": self.filed.isoformat(),
        }


@dataclass(frozen=True)
class CashQualityPeriod:
    period_end: date
    operating_cash_flow: Optional[float]
    accruals: Optional[float]
    cash_conversion: Optional[float]
    reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_end": self.period_end.isoformat(),
            "operating_cash_flow": self.operating_cash_flow,
            "accruals": self.accruals,
            "cash_conversion": self.cash_conversion,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Restatement:
    concept: str
    period_end: date
    first_value: float
    latest_value: float
    delta: float
    pct_delta: Optional[float]
    first_obs_id: str
    latest_obs_id: str
    first_filed: date
    latest_filed: date

    def to_dict(self) -> dict[str, Any]:
        return {
            "concept": self.concept,
            "period_end": self.period_end.isoformat(),
            "first_value": self.first_value,
            "latest_value": self.latest_value,
            "delta": self.delta,
            "pct_delta": self.pct_delta,
            "first_obs_id": self.first_obs_id,
            "latest_obs_id": self.latest_obs_id,
            "first_filed": self.first_filed.isoformat(),
            "latest_filed": self.latest_filed.isoformat(),
        }


@dataclass(frozen=True)
class ExcludedPeriod:
    period_end: date
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"period_end": self.period_end.isoformat(), "reason": self.reason}


@dataclass(frozen=True)
class MarginAnalysis:
    entity_id: str
    as_of: datetime
    periods: tuple[NetMarginPeriod, ...]
    excluded: tuple[ExcludedPeriod, ...]
    total_periods: int


@dataclass(frozen=True)
class EarningsQuality:
    entity_id: str
    as_of: datetime
    periods: tuple[NetMarginPeriod, ...]
    excluded: tuple[ExcludedPeriod, ...]
    total_periods: int
    stability: float
    restatements: tuple[Restatement, ...]
    cash_quality: tuple[CashQualityPeriod, ...] = ()
    cfo_coverage: str = "0/0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "as_of": _iso_z(self.as_of),
            "periods": [period.to_dict() for period in self.periods],
            "excluded": [item.to_dict() for item in self.excluded],
            "total_periods": self.total_periods,
            "stability": self.stability,
            "stability_periods": len(self.periods),
            "restatements": [item.to_dict() for item in self.restatements],
            "cash_quality": [item.to_dict() for item in self.cash_quality],
            "cfo_coverage": self.cfo_coverage,
            "quality_hash": quality_hash(self),
        }


@dataclass(frozen=True)
class _Fact:
    concept: str
    period_end: date
    value: float
    filed: date
    observation_id: str
    published_at: datetime


def _iso_z(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_date(value: Any) -> Optional[date]:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _fact(observation: Observation) -> Optional[_Fact]:
    payload = observation.value
    concept = payload.get("concept")
    if not isinstance(concept, str) or not concept:
        return None
    period_end = _parse_date(payload.get("period_end"))
    filed = _parse_date(payload.get("filed"))
    raw_value = payload.get("value")
    if period_end is None or filed is None:
        return None
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    value = float(raw_value)
    if not math.isfinite(value):
        return None
    return _Fact(
        concept=concept,
        period_end=period_end,
        value=value,
        filed=filed,
        observation_id=observation.id,
        published_at=observation.published_at,
    )


def _facts(observations: Iterable[Observation], *, as_of: datetime) -> list[_Fact]:
    facts: list[_Fact] = []
    for observation in observations:
        if observation.published_at > as_of:
            continue
        fact = _fact(observation)
        if fact is not None:
            facts.append(fact)
    return facts


def _latest_by_key(facts: Sequence[_Fact]) -> dict[tuple[str, date], _Fact]:
    chosen: dict[tuple[str, date], _Fact] = {}
    for fact in facts:
        key = (fact.concept, fact.period_end)
        current = chosen.get(key)
        if current is None or (fact.published_at, fact.observation_id) > (
            current.published_at,
            current.observation_id,
        ):
            chosen[key] = fact
    return chosen


def _entity_id(observations: Sequence[Observation]) -> str:
    return observations[0].entity_id if observations else ""


def analyze_margins(
    observations: Sequence[Observation],
    *,
    as_of: datetime,
    periods: int = 4,
) -> MarginAnalysis:
    """Select the latest visible vintage per period and compute net margin."""

    _require_aware(as_of)
    if periods < 1:
        raise EarningsInputError("invalid input — periods must be at least 1")
    entity_id = _entity_id(observations)
    facts = _facts(observations, as_of=as_of)
    latest = _latest_by_key(facts)

    revenue_by_period: dict[date, _Fact] = {}
    income_by_period: dict[date, _Fact] = {}
    for (concept, period_end), fact in latest.items():
        if concept in REVENUE_CONCEPTS:
            current = revenue_by_period.get(period_end)
            if current is None or REVENUE_CONCEPTS.index(concept) < REVENUE_CONCEPTS.index(
                current.concept
            ):
                revenue_by_period[period_end] = fact
        elif concept == NET_INCOME_CONCEPT:
            income_by_period[period_end] = fact

    candidates = sorted(set(revenue_by_period) | set(income_by_period))[-periods:]
    rows: list[NetMarginPeriod] = []
    excluded: list[ExcludedPeriod] = []
    for period_end in candidates:
        revenue = revenue_by_period.get(period_end)
        income = income_by_period.get(period_end)
        if revenue is None:
            excluded.append(ExcludedPeriod(period_end, "Revenues missing"))
            continue
        if income is None:
            excluded.append(ExcludedPeriod(period_end, "NetIncomeLoss missing"))
            continue
        if revenue.value == 0.0:
            raise EarningsInputError(
                f"invalid input — {entity_id} {period_end.isoformat()} "
                f"Revenues {revenue.value}, net margin undefined"
            )
        rows.append(
            NetMarginPeriod(
                period_end=period_end,
                revenue=revenue.value,
                net_income=income.value,
                margin=income.value / revenue.value,
                observation_id=revenue.observation_id,
                filed=revenue.filed,
            )
        )
    return MarginAnalysis(
        entity_id=entity_id,
        as_of=as_of,
        periods=tuple(rows),
        excluded=tuple(excluded),
        total_periods=len(candidates),
    )


def margin_series(
    observations: Sequence[Observation],
    *,
    as_of: datetime,
    periods: int = 4,
) -> list[NetMarginPeriod]:
    """Usable margin periods, ascending, using vintages visible at ``as_of``."""

    return list(analyze_margins(observations, as_of=as_of, periods=periods).periods)


def cash_quality(
    observations: Sequence[Observation],
    *,
    as_of: datetime,
    periods: Sequence[NetMarginPeriod],
) -> tuple[CashQualityPeriod, ...]:
    """CFO, accruals, and cash conversion for each margin period at ``as_of``.

    The latest visible vintage per ``(concept, period_end)`` is chosen and the
    first concept in :data:`CFO_CONCEPTS` wins, so a preferred-concept fact is
    never replaced by a continuing-operations fact. Missing cash flow yields
    ``None`` fields with a reason instead of a fabricated number; conversion is
    defined only for positive net income.
    """

    _require_aware(as_of)
    facts = _facts(observations, as_of=as_of)
    latest = _latest_by_key(facts)
    cfo_by_period: dict[date, _Fact] = {}
    for (concept, period_end), fact in latest.items():
        if concept not in CFO_CONCEPTS:
            continue
        current = cfo_by_period.get(period_end)
        if current is None or CFO_CONCEPTS.index(concept) < CFO_CONCEPTS.index(
            current.concept
        ):
            cfo_by_period[period_end] = fact

    rows: list[CashQualityPeriod] = []
    for period in periods:
        cfo_fact = cfo_by_period.get(period.period_end)
        cfo = None if cfo_fact is None else cfo_fact.value
        if cfo is None:
            rows.append(
                CashQualityPeriod(
                    period_end=period.period_end,
                    operating_cash_flow=None,
                    accruals=None,
                    cash_conversion=None,
                    reason="operating cash flow missing",
                )
            )
            continue
        accruals = period.net_income - cfo
        if period.net_income > 0:
            conversion: Optional[float] = cfo / period.net_income
            reason: Optional[str] = None
        else:
            conversion = None
            reason = "net income non-positive"
        rows.append(
            CashQualityPeriod(
                period_end=period.period_end,
                operating_cash_flow=cfo,
                accruals=accruals,
                cash_conversion=conversion,
                reason=reason,
            )
        )
    return tuple(rows)


def cfo_coverage(cash: Sequence[CashQualityPeriod]) -> str:
    """``covered/total`` over the margin periods in ``cash``."""

    covered = sum(1 for item in cash if item.operating_cash_flow is not None)
    return f"{covered}/{len(cash)}"


def margin_stability(periods: Sequence[NetMarginPeriod]) -> float:
    """Population standard deviation of net margin."""

    if len(periods) < MIN_STABILITY_PERIODS:
        raise EarningsDataError(
            f"insufficient data — margin_stability needs "
            f"{MIN_STABILITY_PERIODS} periods, {len(periods)} available"
        )
    values = [period.margin for period in periods]
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return math.sqrt(variance)


def restatements(
    observations: Sequence[Observation],
    *,
    as_of: datetime,
    concepts: Optional[Iterable[str]] = None,
) -> list[Restatement]:
    """Every ``(concept, period_end)`` with more than one visible vintage."""

    _require_aware(as_of)
    wanted = set(concepts) if concepts is not None else None
    facts = _facts(observations, as_of=as_of)
    grouped: dict[tuple[str, date], list[_Fact]] = {}
    for fact in facts:
        if wanted is not None and fact.concept not in wanted:
            continue
        grouped.setdefault((fact.concept, fact.period_end), []).append(fact)

    rows: list[Restatement] = []
    for (concept, period_end), vintages in grouped.items():
        if len(vintages) < 2:
            continue
        ordered = sorted(vintages, key=lambda item: (item.published_at, item.observation_id))
        first, latest = ordered[0], ordered[-1]
        delta = latest.value - first.value
        pct_delta = None if first.value == 0.0 else delta / first.value * 100.0
        rows.append(
            Restatement(
                concept=concept,
                period_end=period_end,
                first_value=first.value,
                latest_value=latest.value,
                delta=delta,
                pct_delta=pct_delta,
                first_obs_id=first.observation_id,
                latest_obs_id=latest.observation_id,
                first_filed=first.filed,
                latest_filed=latest.filed,
            )
        )
    rows.sort(key=lambda item: (item.concept, item.period_end, item.first_filed))
    return rows


def quality_hash(result: EarningsQuality) -> str:
    """Hash the sorted margin and restatement rows."""

    payload = {
        "entity_id": result.entity_id,
        "as_of": _iso_z(result.as_of),
        "periods": [period.to_dict() for period in result.periods],
        "stability": result.stability,
        "restatements": [item.to_dict() for item in result.restatements],
        "cash_quality": [
            item.to_dict()
            for item in sorted(result.cash_quality, key=lambda row: row.period_end)
        ],
        "cfo_coverage": result.cfo_coverage,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _require_aware(as_of: datetime) -> None:
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise EarningsInputError("as_of must be timezone-aware")
