"""Portfolio risk attribution: VaR/CVaR, component risk, factors and stress.

The existing ``portfolio.budget`` spends a drawdown budget and reports a
parametric proxy. That answers "how big may the book be", not "where does the
risk sit" or "what happens if this scenario repeats". This module reads a price
panel and an explicit weight vector and reports:

* daily portfolio volatility and its annualised form;
* parametric VaR/CVaR at a horizon, using the same normal quantile convention
  as the budget;
* historical VaR/CVaR from overlapping horizon returns, so a fat tail is not
  hidden by the normal assumption;
* each name's component VaR, which sums to the parametric number;
* optional factor betas and R² from a regression of portfolio returns on an
  operator-supplied factor panel;
* explicit stress scenarios applied to the weights, plus the worst historical
  day as a named scenario.

It is a research output. It does not size a position, place an order, or speak
to a broker. A weight vector is an input, not a recommendation.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import numpy as np
import pandas as pd

from .risk_budget import TRADING_DAYS, BudgetInputError, _aware, _prepare, _returns

STRESS_WILDCARD = "*"
MAX_FACTOR_HISTORY = 10_000


class RiskInputError(BudgetInputError):
    """A weight, panel or scenario that cannot produce an honest risk report."""


class InsufficientRiskHistory(RiskInputError):
    """Too few aligned observations for the requested window or horizon."""


@dataclass(frozen=True)
class NameRisk:
    """One name's weight and its additive share of parametric VaR."""

    symbol: str
    weight: float
    volatility: float
    component_var: float
    share: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "weight": self.weight,
            "volatility": self.volatility,
            "component_var": self.component_var,
            "share": self.share,
        }


@dataclass(frozen=True)
class SectorRisk:
    """One sector's additive share of parametric VaR."""

    sector: str
    weight: float
    component_var: float
    share: float
    symbols: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "weight": self.weight,
            "component_var": self.component_var,
            "share": self.share,
            "symbols": list(self.symbols),
        }


@dataclass(frozen=True)
class FactorExposure:
    """One factor beta from the portfolio-return regression."""

    factor: str
    beta: float

    def to_dict(self) -> dict[str, Any]:
        return {"factor": self.factor, "beta": self.beta}


@dataclass(frozen=True)
class StressResult:
    """One scenario's portfolio return and currency P&L."""

    name: str
    return_pct: float
    pnl: float
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "return_pct": self.return_pct,
            "pnl": self.pnl,
            "description": self.description,
        }


@dataclass(frozen=True)
class RiskReport:
    as_of: datetime
    confidence: float
    horizon_days: int
    window: int
    min_observations: int
    observations: int
    equity: float
    gross_weight: float
    cash_weight: float
    sigma_p: float
    annualized_volatility: float
    parametric_var: float
    parametric_cvar: float
    historical_var: float
    historical_cvar: float
    historical_observations: int
    worst_day: str
    worst_day_return: float
    status: str
    names: tuple[NameRisk, ...]
    factor_exposures: tuple[FactorExposure, ...] = ()
    factor_r2: Optional[float] = None
    stress: tuple[StressResult, ...] = ()
    sectors: Optional[tuple[SectorRisk, ...]] = None
    risk_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "as_of": self.as_of.isoformat(),
            "confidence": self.confidence,
            "horizon_days": self.horizon_days,
            "window": self.window,
            "min_observations": self.min_observations,
            "observations": self.observations,
            "equity": self.equity,
            "gross_weight": self.gross_weight,
            "cash_weight": self.cash_weight,
            "sigma_p": self.sigma_p,
            "annualized_volatility": self.annualized_volatility,
            "parametric_var": self.parametric_var,
            "parametric_cvar": self.parametric_cvar,
            "historical_var": self.historical_var,
            "historical_cvar": self.historical_cvar,
            "historical_observations": self.historical_observations,
            "worst_day": self.worst_day,
            "worst_day_return": self.worst_day_return,
            "status": self.status,
            "names": [name.to_dict() for name in self.names],
            "factor_exposures": [item.to_dict() for item in self.factor_exposures],
            "factor_r2": self.factor_r2,
            "stress": [item.to_dict() for item in self.stress],
            "risk_hash": self.risk_hash,
        }
        if self.sectors is not None:
            payload["sectors"] = [item.to_dict() for item in self.sectors]
        return payload


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def risk_digest(payload: Mapping[str, Any]) -> str:
    """Hash a report payload without its own hash field."""

    body = {key: value for key, value in payload.items() if key != "risk_hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _weights(raw: Mapping[str, Any]) -> dict[str, float]:
    if not isinstance(raw, Mapping) or not raw:
        raise RiskInputError("weights must name at least one symbol")
    parsed: dict[str, float] = {}
    for symbol, value in raw.items():
        if not isinstance(symbol, str) or not symbol.strip():
            raise RiskInputError("weight symbols must be non-empty strings")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RiskInputError(f"weight {symbol!r} must be a number")
        number = float(value)
        if not math.isfinite(number) or number < 0.0:
            raise RiskInputError(f"weight {symbol!r} must be finite and >= 0")
        parsed[symbol.strip()] = number
    total = sum(parsed.values())
    if total > 1.0 + 1e-9:
        raise RiskInputError(f"weights sum to {total:.6f}; they must not exceed 1.0")
    return parsed


def _scenarios(raw: Any) -> dict[str, tuple[Mapping[str, float], str]]:
    """Parse ``{"scenarios": [...]}`` or ``{"scenarios": {...}}``."""

    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise RiskInputError("stress file must be a JSON object")
    entries = raw.get("scenarios")
    if entries is None:
        raise RiskInputError("stress file must carry a 'scenarios' member")
    parsed: dict[str, tuple[Mapping[str, float], str]] = {}
    if isinstance(entries, Mapping):
        iterable: Iterable[tuple[str, Any]] = entries.items()
    elif isinstance(entries, list):
        iterable = []
        for item in entries:
            if not isinstance(item, Mapping) or "name" not in item:
                raise RiskInputError("each stress scenario needs a name")
            iterable.append((str(item["name"]), item))
    else:
        raise RiskInputError("scenarios must be an object or a list")
    for name, body in iterable:
        if not isinstance(name, str) or not name:
            raise RiskInputError("stress scenario names must be non-empty strings")
        if name in parsed:
            raise RiskInputError(f"duplicate stress scenario {name!r}")
        if isinstance(body, Mapping) and "shocks" in body:
            shocks = body["shocks"]
            description = str(body.get("description", ""))
        else:
            shocks = body
            description = ""
        if not isinstance(shocks, Mapping) or not shocks:
            raise RiskInputError(f"stress scenario {name!r} needs a non-empty shocks object")
        cleaned: dict[str, float] = {}
        for symbol, value in shocks.items():
            if not isinstance(symbol, str) or not symbol:
                raise RiskInputError(f"stress scenario {name!r} has an empty symbol")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise RiskInputError(f"stress scenario {name!r} shock for {symbol!r} must be a number")
            number = float(value)
            if not math.isfinite(number):
                raise RiskInputError(f"stress scenario {name!r} shock for {symbol!r} must be finite")
            cleaned[symbol] = number
        parsed[name] = (cleaned, description)
    return parsed


def load_factor_returns(path: Path | str) -> pd.DataFrame:
    """Read a wide ``date,factor1,factor2,...`` CSV of factor returns."""

    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise RiskInputError(f"cannot read factor panel: {exc}") from exc
    if "date" not in frame.columns:
        raise RiskInputError("factor panel needs a date column")
    if len(frame) > MAX_FACTOR_HISTORY:
        raise RiskInputError(
            f"factor panel has {len(frame)} rows, over the {MAX_FACTOR_HISTORY}-row cap"
        )
    try:
        frame["date"] = pd.to_datetime(frame["date"], utc=True)
    except (TypeError, ValueError) as exc:
        raise RiskInputError(f"factor panel has a bad date: {exc}") from exc
    if frame["date"].duplicated().any():
        raise RiskInputError("factor panel has duplicate dates")
    frame = frame.set_index("date").sort_index()
    if frame.empty or frame.shape[1] == 0:
        raise RiskInputError("factor panel has no factor columns")
    try:
        frame = frame.apply(pd.to_numeric, errors="raise")
    except (TypeError, ValueError) as exc:
        raise RiskInputError(f"factor panel is not numeric: {exc}") from exc
    if frame.isna().any().any():
        raise RiskInputError("factor panel has missing values")
    return frame


def load_stress_file(path: Path | str) -> dict[str, tuple[Mapping[str, float], str]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RiskInputError(f"cannot read stress file: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RiskInputError(f"stress file is not valid JSON: {exc}") from exc
    return _scenarios(raw)


def risk_report(
    weights: Mapping[str, float],
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    equity: float = 1_000_000.0,
    confidence: float = 0.95,
    horizon_days: int = 20,
    window: int = TRADING_DAYS,
    min_observations: int = 60,
    factor_returns: Optional[pd.DataFrame] = None,
    stress: Optional[Mapping[str, tuple[Mapping[str, float], str]]] = None,
    sector_of: Optional[Mapping[str, str]] = None,
) -> RiskReport:
    """Compute VaR/CVaR, component risk, optional factor betas and stresses."""

    try:
        stamp = _aware(as_of)
    except BudgetInputError as exc:
        raise RiskInputError(str(exc)) from exc
    book = _weights(weights)
    sector_lookup: Optional[dict[str, str]] = None
    if sector_of is not None:
        if not isinstance(sector_of, Mapping):
            raise RiskInputError("sector_of must be a mapping")
        missing = sorted(symbol for symbol in book if symbol not in sector_of)
        if missing:
            raise RiskInputError(
                "sector_of is missing a sector for " + ", ".join(missing)
            )
        blank = sorted(
            symbol
            for symbol in book
            if not isinstance(sector_of[symbol], str) or not sector_of[symbol].strip()
        )
        if blank:
            raise RiskInputError(
                "sector_of needs a non-empty string sector for " + ", ".join(blank)
            )
        extra = sorted(str(symbol) for symbol in sector_of if symbol not in book)
        if extra:
            raise RiskInputError(
                "sector_of names symbol(s) not in the book: " + ", ".join(extra)
            )
        sector_lookup = {symbol: sector_of[symbol].strip() for symbol in book}
    if not math.isfinite(equity) or equity <= 0:
        raise RiskInputError("equity must be a positive finite number")
    if not 0.0 < confidence < 1.0:
        raise RiskInputError("confidence must be in (0, 1)")
    if isinstance(horizon_days, bool) or not isinstance(horizon_days, int) or horizon_days < 1:
        raise RiskInputError("horizon_days must be an integer >= 1")
    if isinstance(window, bool) or not isinstance(window, int) or window < min_observations:
        raise RiskInputError("window must be an integer >= min_observations")
    if isinstance(min_observations, bool) or not isinstance(min_observations, int) or min_observations < 2:
        raise RiskInputError("min_observations must be an integer >= 2")

    frame, _ = _prepare(prices, None)
    frame = frame.loc[frame.index <= stamp]
    if frame.empty:
        raise RiskInputError(f"no bars at or before {as_of.isoformat()}")
    symbols = sorted(book)
    missing = [symbol for symbol in symbols if symbol not in frame.columns]
    if missing:
        raise RiskInputError("prices is missing symbol(s): " + ", ".join(missing))

    returns: dict[str, pd.Series] = {}
    for symbol in symbols:
        history = _returns(frame[symbol], window=window)
        if len(history) < min_observations:
            raise InsufficientRiskHistory(
                f"{symbol} has {len(history)} return observations before "
                f"{as_of.isoformat()}, fewer than the {min_observations} this report needs"
            )
        returns[symbol] = history
    aligned = pd.DataFrame(returns).dropna()
    observations = int(len(aligned))
    if observations < min_observations:
        raise InsufficientRiskHistory(
            "the symbols do not share "
            f"{min_observations} sessions (aligned observations: {observations})"
        )

    weights_series = pd.Series(book, dtype="float64").reindex(symbols)
    block = aligned[symbols].cov()
    marginal = block @ weights_series
    variance = float(weights_series @ marginal)
    sigma = math.sqrt(max(variance, 0.0))
    z_score = statistics.NormalDist().inv_cdf(confidence)
    scale = z_score * sigma * math.sqrt(horizon_days)
    parametric_var = scale
    parametric_cvar = (
        statistics.NormalDist().pdf(z_score) / (1.0 - confidence)
    ) * sigma * math.sqrt(horizon_days)

    daily = aligned[symbols] @ weights_series
    gross = (1.0 + daily).cumprod()
    horizon_returns = (gross / gross.shift(horizon_days) - 1.0).dropna()
    historical_observations = int(len(horizon_returns))
    if historical_observations < min_observations:
        raise InsufficientRiskHistory(
            f"only {historical_observations} overlapping {horizon_days}-session "
            f"returns; {min_observations} are needed"
        )
    quantile = float(horizon_returns.quantile(1.0 - confidence))
    tail = horizon_returns[horizon_returns <= quantile]
    historical_var = -quantile
    historical_cvar = -float(tail.mean()) if len(tail) else historical_var

    names: list[NameRisk] = []
    for symbol in symbols:
        weight = float(weights_series[symbol])
        if variance > 0.0:
            component = float(weight * marginal[symbol] / variance * parametric_var)
        else:
            component = 0.0
        names.append(
            NameRisk(
                symbol=symbol,
                weight=weight,
                volatility=float(math.sqrt(max(block.at[symbol, symbol], 0.0))),
                component_var=component,
                share=(component / parametric_var) if parametric_var > 0.0 else 0.0,
            )
        )

    sector_risks: Optional[tuple[SectorRisk, ...]] = None
    if sector_lookup is not None:
        buckets: dict[str, list[NameRisk]] = {}
        for holding in names:
            buckets.setdefault(sector_lookup[holding.symbol], []).append(holding)
        rows: list[SectorRisk] = []
        for sector, members in sorted(buckets.items()):
            weight = math.fsum(member.weight for member in members)
            component = math.fsum(member.component_var for member in members)
            share = component / parametric_var if parametric_var != 0.0 else 0.0
            rows.append(
                SectorRisk(
                    sector=sector,
                    weight=weight,
                    component_var=component,
                    share=share,
                    symbols=tuple(sorted(member.symbol for member in members)),
                )
            )
        sector_risks = tuple(rows)

    worst_index = daily.idxmin()
    worst_return = float(daily.loc[worst_index])
    status = "ok" if sigma > 0.0 else "zero_volatility"

    exposures: list[FactorExposure] = []
    factor_r2: Optional[float] = None
    if factor_returns is not None:
        exposures, factor_r2 = _factor_regression(daily, factor_returns, min_observations)

    scenarios: list[StressResult] = [
        StressResult(
            name="worst_historical_day",
            return_pct=worst_return,
            pnl=equity * worst_return,
            description=f"observed {worst_index.date().isoformat()}",
        )
    ]
    scenario_map = stress or {}
    for name in sorted(scenario_map):
        shocks, description = scenario_map[name]
        unknown = sorted(symbol for symbol in shocks if symbol != STRESS_WILDCARD and symbol not in book)
        if unknown:
            raise RiskInputError(
                f"stress scenario {name!r} names symbol(s) not in the book: "
                + ", ".join(unknown)
            )
        portfolio_return = sum(
            book[symbol] * shocks.get(symbol, shocks.get(STRESS_WILDCARD, 0.0))
            for symbol in symbols
        )
        scenarios.append(
            StressResult(
                name=name,
                return_pct=portfolio_return,
                pnl=equity * portfolio_return,
                description=description,
            )
        )

    report = RiskReport(
        as_of=stamp.to_pydatetime().replace(tzinfo=timezone.utc),
        confidence=confidence,
        horizon_days=horizon_days,
        window=window,
        min_observations=min_observations,
        observations=observations,
        equity=equity,
        gross_weight=float(weights_series.sum()),
        cash_weight=1.0 - float(weights_series.sum()),
        sigma_p=sigma,
        annualized_volatility=sigma * math.sqrt(TRADING_DAYS),
        parametric_var=parametric_var,
        parametric_cvar=parametric_cvar,
        historical_var=historical_var,
        historical_cvar=historical_cvar,
        historical_observations=historical_observations,
        worst_day=worst_index.date().isoformat(),
        worst_day_return=worst_return,
        status=status,
        names=tuple(names),
        factor_exposures=tuple(exposures),
        factor_r2=factor_r2,
        stress=tuple(scenarios),
        sectors=sector_risks,
    )
    payload = report.to_dict()
    payload["risk_hash"] = risk_digest(payload)
    return RiskReport(
        **{
            **report.__dict__,
            "risk_hash": payload["risk_hash"],
        }
    )


def risk_payload(report: RiskReport) -> dict[str, Any]:
    """The hash-bearing payload a reader verifies."""

    payload = report.to_dict()
    payload["risk_hash"] = risk_digest(payload)
    return payload


def replay_digest(payload: Mapping[str, Any]) -> str:
    """Hash a replay payload without its own ``replay_hash`` field."""
    body = {key: value for key, value in payload.items() if key != "replay_hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _window_date(value: Any, label: str) -> date:
    if isinstance(value, datetime):
        try:
            return _aware(value).date()
        except BudgetInputError as exc:
            raise RiskInputError(f"{label} {value!r}: {exc}") from exc
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise RiskInputError(f"{label} {value!r} is not a YYYY-MM-DD date") from exc
    raise RiskInputError(f"{label} {value!r} is not a date")


def load_stress_factors(path: Path | str) -> tuple[pd.DataFrame, dict[str, float]]:
    """Read ``{factor: {"beta": b, "returns": {date: r}}}``."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RiskInputError(f"cannot read factor file {path}: {exc}") from exc
    if not isinstance(raw, Mapping) or not raw:
        raise RiskInputError("factor file must be a non-empty object")
    betas: dict[str, float] = {}
    cells: dict[str, dict[str, float]] = {}
    for name, body in raw.items():
        returns = body.get("returns") if isinstance(body, Mapping) else None
        if not isinstance(name, str) or not name or not isinstance(returns, Mapping) or (
            not returns or not _finite(body.get("beta"))
        ):
            raise RiskInputError(f"factor {name!r} needs a finite beta and non-empty returns")
        betas[name] = float(body["beta"])
        for day, value in returns.items():
            if not _finite(value):
                raise RiskInputError(f"factor {name!r} return on {day} must be a finite number")
            cells.setdefault(str(day), {})[name] = float(value)
    try:
        frame = pd.DataFrame(cells).T
        frame.index = pd.to_datetime(frame.index, utc=True)
    except (TypeError, ValueError) as exc:
        raise RiskInputError(f"factor file has a bad date: {exc}") from exc
    return frame.sort_index()[sorted(betas)], betas


def historical_stress_replay(
    prices: pd.DataFrame, weights: Mapping[str, float], *, as_of: datetime, start: Any, end: Any,
    factor_returns: Optional[pd.DataFrame] = None, factor_betas: Optional[Mapping[str, float]] = None,
    provenance: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Revalue current weights over ``[start, end]``; rows after ``as_of`` are dropped.

    The returned JSON-ready dict carries ``replay_hash``; optional factors add
    ``beta * factor_return`` per day plus the residual.
    """
    try:
        stamp = _aware(as_of)
    except BudgetInputError as exc:
        raise RiskInputError(f"as_of {as_of!r}: {exc}") from exc
    stamp_iso = as_of.astimezone(timezone.utc).isoformat()
    start_date, end_date = _window_date(start, "start"), _window_date(end, "end")
    span = f"{start_date.isoformat()}..{end_date.isoformat()}"
    if start_date > end_date:
        raise RiskInputError(f"start {start_date.isoformat()} is after end {end_date.isoformat()}")
    if end_date > stamp.date():
        raise RiskInputError(f"end {end_date.isoformat()} is after as_of {stamp_iso}")
    book = _weights(weights)
    try:
        frame, _ = _prepare(prices, None)
    except BudgetInputError as exc:
        raise RiskInputError(str(exc)) from exc
    frame = frame.loc[frame.index <= stamp]
    symbols = sorted(book)
    missing = [symbol for symbol in symbols if symbol not in frame.columns]
    if missing:
        raise RiskInputError("prices is missing symbol(s): " + ", ".join(missing))
    upper = pd.Timestamp(end_date + timedelta(days=1))
    window = frame.loc[(frame.index >= pd.Timestamp(start_date)) & (frame.index < upper)]
    if window.empty:
        raise InsufficientRiskHistory(f"no bars in window {span} at or before {stamp_iso}")
    for symbol in symbols:
        bad = [ts.date().isoformat() for ts, value in window[symbol].items() if not math.isfinite(float(value))]
        if bad:
            raise RiskInputError(f"{symbol} has a missing or non-finite close on {bad[0]}")
    observations = len(window) - 1
    if observations < 2:
        raise InsufficientRiskHistory(f"window {span} has {observations} return observation(s); at least 2 are needed")
    dates = list(window.index[1:])
    daily = [
        (ts, math.fsum(book[s] * (float(window.at[ts, s]) / float(window[s].iloc[pos - 1]) - 1.0) for s in symbols))
        for pos, ts in enumerate(dates, start=1)
    ]
    if (factor_returns is None) != (factor_betas is None):
        raise RiskInputError("factor_returns and factor_betas must be supplied together")
    factor_names: list[str] = []
    betas: dict[str, float] = {}
    factors: Optional[pd.DataFrame] = None
    if factor_returns is not None and factor_betas is not None:
        if not isinstance(factor_returns, pd.DataFrame) or factor_returns.empty:
            raise RiskInputError("factor_returns must be a non-empty DataFrame")
        if not isinstance(factor_betas, Mapping):
            raise RiskInputError("factor_betas must be a mapping")
        factors = factor_returns.copy()
        if factors.index.tz is not None:
            factors.index = factors.index.tz_convert("UTC").tz_localize(None)
        factors, factor_names = factors.sort_index(), sorted(factors.columns)
        for name in factor_names:
            if not _finite(factor_betas.get(name)):
                raise RiskInputError(f"factor beta for {name!r} must be a finite number")
            betas[name] = float(factor_betas[name])
        for ts in dates:
            if ts not in factors.index:
                raise RiskInputError(f"factor_returns is missing factor(s) {', '.join(factor_names)} on {ts.date().isoformat()}")
            for name in factor_names:
                if not math.isfinite(float(factors.at[ts, name])):
                    raise RiskInputError(f"factor {name} has a missing or non-finite return on {ts.date().isoformat()}")
    totals: dict[str, list[float]] = {name: [] for name in factor_names}
    residuals: list[float] = []
    days: list[dict[str, Any]] = []
    growth = 1.0
    for ts, ret in daily:
        growth *= 1.0 + ret
        day: dict[str, Any] = {"date": ts.date().isoformat(), "portfolio_return": ret,
                               "portfolio_loss": -ret, "cumulative_loss": 1.0 - growth}
        if factors is not None:
            day["factor_contributions"] = [
                {"factor": name, "contribution": betas[name] * float(factors.at[ts, name])} for name in factor_names
            ]
            for item in day["factor_contributions"]:
                totals[item["factor"]].append(item["contribution"])
            residuals.append(ret - math.fsum(item["contribution"] for item in day["factor_contributions"]))
            day["residual"] = residuals[-1]
        days.append(day)
    worst_ts, worst_return = min(daily, key=lambda item: (item[1], item[0]))
    prov: dict[str, Any] = {
        "as_of": stamp_iso, "start": start_date.isoformat(), "end": end_date.isoformat(),
        "symbols": symbols, "weights": {symbol: book[symbol] for symbol in symbols},
        "factor_betas": {name: betas[name] for name in factor_names} if factor_names else None,
    }
    if provenance is not None:
        if not isinstance(provenance, Mapping) or set(provenance) & prov.keys():
            raise RiskInputError("provenance must be a mapping without reserved keys")
        prov.update(provenance)
    attribution: Optional[dict[str, Any]] = None
    if factors is not None:
        attribution = {
            "factors": [{"factor": name, "beta": betas[name], "total_contribution": math.fsum(totals[name])}
                        for name in factor_names],
            "residual_total": math.fsum(residuals),
        }
    payload: dict[str, Any] = {
        "as_of": stamp_iso, "start": start_date.isoformat(), "end": end_date.isoformat(),
        "symbols": symbols, "window_observations": observations,
        "cumulative_return": growth - 1.0, "cumulative_loss": 1.0 - growth,
        "worst_day": worst_ts.date().isoformat(), "worst_day_return": worst_return,
        "worst_day_loss": -worst_return, "days": days,
        "factor_attribution": attribution, "provenance": prov,
    }
    payload["replay_hash"] = replay_digest(payload)
    return payload


def _factor_regression(
    portfolio: pd.Series,
    factor_returns: pd.DataFrame,
    min_observations: int,
) -> tuple[list[FactorExposure], Optional[float]]:
    if not isinstance(factor_returns, pd.DataFrame) or factor_returns.empty:
        raise RiskInputError("factor_returns must be a non-empty DataFrame")
    frame = factor_returns.copy()
    if frame.index.tz is not None:
        frame.index = frame.index.tz_convert("UTC").tz_localize(None)
    frame = frame.sort_index()
    frame = frame.loc[frame.index <= portfolio.index.max()]
    joined = pd.concat([portfolio.rename("__portfolio__"), frame], axis=1, join="inner").dropna()
    if len(joined) < min_observations:
        raise InsufficientRiskHistory(
            f"only {len(joined)} aligned factor observations; {min_observations} are needed"
        )
    y = joined["__portfolio__"].to_numpy(dtype="float64")
    factors = [column for column in frame.columns]
    x = np.column_stack(
        [np.ones(len(joined), dtype="float64")]
        + [joined[factor].to_numpy(dtype="float64") for factor in factors]
    )
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    fitted = x @ beta
    residual = y - fitted
    total = float(((y - y.mean()) ** 2).sum())
    r2 = None if total == 0.0 else 1.0 - float((residual**2).sum()) / total
    return (
        [FactorExposure(factor=factors[index], beta=float(beta[index + 1])) for index in range(len(factors))],
        r2,
    )
