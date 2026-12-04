"""Macro sensitivity: per-entity and per-sector factor betas (#123).

The question is not "does this entity react to rates?" but "by how much, on the
data the world could have known at ``as_of``". Two clocks therefore bind this
module:

- **The vintage clock.** Macro values are read through
  :func:`janus.data.macro.load_macro_observations`, so a revision published after
  ``as_of`` never enters a series. A series is keyed by the reference period a
  value describes (``value["date"]``, else ``valid_from``), and the newest
  vintage of each period at or before ``as_of`` wins, so the row is a function of
  stored data, not of query order.
- **The session clock.** The period changes of a series, each dated by the later
  vintage's publication day, are forward-filled onto the price panel's sessions
  up to ``as_of``; a bar after ``as_of`` is invisible.

The estimate is an ordinary least squares with an intercept over the last
``window`` common sessions. A row that cannot be estimated says
``insufficient_history`` rather than ``0.0``; a collinear design raises instead of
silently dropping a factor.

This is historical measurement, not a forecast: the report says so, and nothing
here promises a return or reaches an execution path.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from ..data.macro import load_macro_observations
from ..memory.store import JanusStore

#: Beta, stderr, t and R² are rounded to ten decimals. The estimate is a linear
#: solve on daily returns; beyond ten decimals the digits are float noise and
#: only make the stored answer harder to compare.
VALUE_DECIMALS = 10

TRANSFORMS = ("diff", "pct")
STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient_history"
KIND_ENTITY = "entity"
KIND_SECTOR = "sector"
READ_MODES = ("published", "observed")


class MacroBetaInputError(ValueError):
    """Invalid caller input (CLI exit 2)."""


class MacroBetaSeriesMissing(MacroBetaInputError):
    """A named factor series has no observation at or before ``as_of`` (CLI exit 3)."""


class MacroBetaDataError(ValueError):
    """Usable input, unusable data (CLI exit 3)."""


class MacroBetaError(MacroBetaDataError):
    """The design matrix is singular; the collinear pair is named."""


@dataclass(frozen=True)
class FactorSpec:
    """One macro factor: a stored series and how its level becomes a change."""

    name: str
    series_id: str
    transform: str = "diff"

    def __post_init__(self) -> None:
        name = str(self.name).strip()
        series = str(self.series_id).strip()
        transform = str(self.transform).strip()
        if not name:
            raise MacroBetaInputError("factor name cannot be empty")
        if not series:
            raise MacroBetaInputError(f"factor {name!r} needs a series_id")
        if transform not in TRANSFORMS:
            raise MacroBetaInputError(
                f"factor {name!r}: transform must be one of {', '.join(TRANSFORMS)}, "
                f"got {transform!r}"
            )
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "series_id", series)
        object.__setattr__(self, "transform", transform)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "series_id": self.series_id, "transform": self.transform}


@dataclass(frozen=True)
class MacroBetaConfig:
    """How much history one estimate uses and when a factor counts as stale."""

    window: int = 126
    min_observations: int = 60
    max_staleness_days: int = 10

    def __post_init__(self) -> None:
        if self.window < 2:
            raise MacroBetaInputError("window must be at least 2 sessions")
        if self.min_observations < 2:
            raise MacroBetaInputError("min_observations must be at least 2")
        if self.min_observations > self.window:
            raise MacroBetaInputError("min_observations cannot exceed window")
        if self.max_staleness_days < 0:
            raise MacroBetaInputError("max_staleness_days cannot be negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "min_observations": self.min_observations,
            "max_staleness_days": self.max_staleness_days,
        }


@dataclass(frozen=True)
class MacroBetaRow:
    """One ``(kind, name, factor)`` estimate plus the state that qualifies it."""

    kind: str
    name: str
    factor: str
    beta: Optional[float]
    stderr: Optional[float]
    t: Optional[float]
    r2: Optional[float]
    n: int
    status: str
    stale: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "factor": self.factor,
            "beta": _optional_round(self.beta),
            "stderr": _optional_round(self.stderr),
            "t": _optional_round(self.t),
            "r2": _optional_round(self.r2),
            "n": self.n,
            "status": self.status,
            "stale": self.stale,
        }


@dataclass(frozen=True)
class MacroBetaReport:
    """Sorted beta rows, the provenance that reproduces them, and a content hash."""

    as_of: datetime
    rows: tuple[MacroBetaRow, ...]
    provenance: Mapping[str, Any]
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "as_of": self.as_of.astimezone(timezone.utc).isoformat(),
            "rows": [row.to_dict() for row in self.rows],
            "provenance": dict(self.provenance),
            "warnings": list(self.warnings),
        }
        payload["beta_hash"] = _hash(payload)
        return payload

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def beta_hash(self) -> str:
        return _hash(
            {
                "as_of": self.as_of.astimezone(timezone.utc).isoformat(),
                "rows": [row.to_dict() for row in self.rows],
                "provenance": dict(self.provenance),
                "warnings": list(self.warnings),
            }
        )


def _optional_round(value: Optional[float]) -> Optional[float]:
    return None if value is None else _round(float(value))


def _round(value: float) -> float:
    return round(float(value), VALUE_DECIMALS)


def _hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _require_aware(value: Any, label: str = "as_of") -> datetime:
    if not isinstance(value, datetime):
        raise MacroBetaInputError(f"{label} must be a datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise MacroBetaInputError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _finite_number(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def _naive_index(index: pd.Index) -> pd.DatetimeIndex:
    try:
        stamps = pd.DatetimeIndex(index)
    except (TypeError, ValueError) as exc:
        raise MacroBetaInputError(
            "invalid input — price panel index must be session dates"
        ) from exc
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    return stamps


def _period_of(observation: Any) -> Optional[date]:
    """The reference period a vintage describes: ``value["date"]``, else ``valid_from``."""

    raw = observation.value.get("date")
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    if observation.valid_from is not None:
        return observation.valid_from.astimezone(timezone.utc).date()
    return None


@dataclass(frozen=True)
class _FactorBuild:
    """A transformed factor series plus what had to be discarded to get it."""

    series: pd.Series
    superseded_vintages: int
    skipped_no_period: int
    dropped_non_finite_changes: int
    latest_release_date: Optional[date]


def _series_from_observations(
    factor: FactorSpec,
    observations: Sequence[Any],
    *,
    as_of: datetime,
) -> _FactorBuild:
    """One value per reference period, then one change per release day.

    An ALFRED pull writes one row per reference period at a single
    ``published_at``, so the chain identity is the period a value describes
    (``value["date"]``, else ``valid_from``), never the publication day. For each
    period the newest vintage published at or before ``as_of`` wins; the rest are
    counted in ``superseded_vintages``. Periods are ordered and transformed, and
    each change is then placed on the day the later vintage became visible — the
    first day the change could have been known. Several period changes that one
    release day makes knowable aggregate into that day's single change (sum for
    ``diff``, compounding for ``pct``), so the session forward fill still sees one
    value per day.

    A row that names no period and has no ``valid_from`` cannot be placed on the
    clock; it is skipped and counted rather than guessed onto ``published_at``.
    """

    points: list[tuple[date, datetime, str, float]] = []
    skipped_no_period = 0
    for observation in observations:
        value = _finite_number(observation.value.get("value"))
        if value is None:
            continue
        period = _period_of(observation)
        if period is None:
            skipped_no_period += 1
            continue
        published = observation.published_at.astimezone(timezone.utc)
        if published > as_of:
            # Observed-mode reads can carry a row published after the clock; the
            # vintage clock still hides it.
            continue
        points.append((period, published, observation.id, value))
    if not points:
        raise MacroBetaSeriesMissing(
            f"macro series {factor.series_id} has no observation at or before as_of"
        )
    points.sort()
    picked: dict[date, tuple[datetime, str, float]] = {}
    superseded = 0
    for period, _published, _observation_id, value in points:
        if period in picked:
            superseded += 1
        picked[period] = (_published, _observation_id, value)

    periods = sorted(picked)
    levels = pd.Series(
        [picked[period][2] for period in periods],
        index=pd.DatetimeIndex([pd.Timestamp(period) for period in periods]),
        dtype=float,
    )
    if factor.transform == "diff":
        changed = levels.diff().iloc[1:]
    else:
        changed = levels.pct_change().iloc[1:]
    changed.index = pd.DatetimeIndex(
        [
            pd.Timestamp(max(picked[earlier][0], picked[later][0]).date())
            for earlier, later in zip(periods, periods[1:])
        ]
    )
    changed.name = factor.name

    finite = np.isfinite(changed.to_numpy(dtype=float))
    dropped = int((~finite).sum())
    changed = changed[finite]
    if not changed.empty:
        if factor.transform == "diff":
            changed = changed.groupby(level=0).sum()
        else:
            changed = (1.0 + changed).groupby(level=0).prod() - 1.0
    latest = max(published for published, _observation_id, _value in picked.values()).date()
    return _FactorBuild(
        series=changed,
        superseded_vintages=superseded,
        skipped_no_period=skipped_no_period,
        dropped_non_finite_changes=dropped,
        latest_release_date=latest,
    )


def load_factor_series(
    store: JanusStore,
    factors: Sequence[FactorSpec],
    *,
    as_of: datetime,
    mode: str = "published",
) -> dict[str, pd.Series]:
    """Reference-period factor-change series, each read by the vintage clock.

    The series is indexed by the day the change became visible — the publication
    day of the later vintage — and transformed by the factor's ``diff``/``pct``
    rule. It is not yet aligned to the price panel: the loader does not receive
    the panel, so the trading-calendar forward fill happens in
    :func:`macro_betas`, where both sides are in hand.

    ``mode`` only accepts ``published``/``observed``. A series with no row at or
    before ``as_of`` raises :class:`MacroBetaSeriesMissing` naming it — an empty
    series would silently turn into a zero beta.
    """

    stamp = _require_aware(as_of)
    if mode not in READ_MODES:
        raise MacroBetaInputError("mode must be 'published' or 'observed'")
    resolved: list[FactorSpec] = [_as_factor(item) for item in factors]
    names = [factor.name for factor in resolved]
    if len(set(names)) != len(names):
        raise MacroBetaInputError("factor names must be unique")

    result: dict[str, pd.Series] = {}
    for factor in resolved:
        observations = load_macro_observations(
            store, as_of=stamp, series_id=factor.series_id, mode=mode
        )
        build = _series_from_observations(factor, observations, as_of=stamp)
        series = build.series
        series.attrs["series_id"] = factor.series_id
        series.attrs["transform"] = factor.transform
        series.attrs["mode"] = mode
        series.attrs["superseded_vintages"] = build.superseded_vintages
        series.attrs["skipped_no_period"] = build.skipped_no_period
        series.attrs["dropped_non_finite_changes"] = build.dropped_non_finite_changes
        series.attrs["latest_release_date"] = (
            None if build.latest_release_date is None else build.latest_release_date.isoformat()
        )
        result[factor.name] = series
    return result


def _as_factor(item: Any) -> FactorSpec:
    if isinstance(item, FactorSpec):
        return item
    raise MacroBetaInputError(f"factors must be FactorSpec instances, got {type(item).__name__}")


def _align_to_sessions(series: pd.Series, sessions: pd.DatetimeIndex) -> pd.Series:
    """Forward-fill a release-date series onto the panel's sessions."""

    if series.empty:
        return pd.Series(dtype=float, index=sessions)
    union = series.index.union(sessions).sort_values()
    filled = series.reindex(union).ffill()
    return filled.reindex(sessions)


def _collinear_pair(design: np.ndarray, names: Sequence[str]) -> tuple[str, str]:
    for left in range(1, design.shape[1]):
        for right in range(left + 1, design.shape[1]):
            if np.linalg.matrix_rank(design[:, [left, right]]) < 2:
                return names[left - 1], names[right - 1]
    for column in range(1, design.shape[1]):
        if np.linalg.matrix_rank(design[:, [0, column]]) < 2:
            return names[column - 1], "intercept"
    return names[0], "intercept"


def _estimate(
    frame: pd.DataFrame,
    factor_names: Sequence[str],
    *,
    kind: str,
    name: str,
    config: MacroBetaConfig,
    stale_factors: Mapping[str, bool],
) -> list[MacroBetaRow]:
    """OLS with an intercept over ``frame``; one row per factor."""

    n = len(frame)
    if n < config.min_observations or n <= len(factor_names) + 1:
        return [
            MacroBetaRow(
                kind=kind,
                name=name,
                factor=factor,
                beta=None,
                stderr=None,
                t=None,
                r2=None,
                n=n,
                status=STATUS_INSUFFICIENT,
                stale=stale_factors.get(factor, False),
            )
            for factor in factor_names
        ]

    target = frame["y"].to_numpy(dtype=float)
    design = np.column_stack(
        [np.ones(n)] + [frame[factor].to_numpy(dtype=float) for factor in factor_names]
    )
    if not (np.isfinite(target).all() and np.isfinite(design).all()):
        raise MacroBetaDataError(
            f"non-finite input for {kind} {name!r}: refusing to report a coefficient "
            "computed from a non-finite return"
        )
    if np.linalg.matrix_rank(design) < design.shape[1]:
        left, right = _collinear_pair(design, factor_names)
        raise MacroBetaError(
            f"design matrix is singular for {name!r}: factors {left!r} and {right!r} "
            "are collinear; drop one of them instead of letting it be dropped silently"
        )

    coefficients, _residuals, _rank, _singular = np.linalg.lstsq(design, target, rcond=None)
    fitted = design @ coefficients
    residuals = target - fitted
    degrees = n - design.shape[1]
    ss_res = float(residuals @ residuals)
    ss_tot = float(((target - target.mean()) ** 2).sum())
    r2 = 0.0 if ss_tot == 0.0 else 1.0 - ss_res / ss_tot
    sigma2 = ss_res / degrees
    covariance = sigma2 * np.linalg.inv(design.T @ design)
    stderr = np.sqrt(np.diag(covariance))
    if not (
        np.isfinite(coefficients).all()
        and np.isfinite(stderr).all()
        and math.isfinite(r2)
    ):
        raise MacroBetaDataError(
            f"non-finite estimate for {kind} {name!r}: the fitted coefficients or "
            "standard errors are not representable"
        )

    rows: list[MacroBetaRow] = []
    for offset, factor in enumerate(factor_names, start=1):
        beta = float(coefficients[offset])
        error = float(stderr[offset])
        rows.append(
            MacroBetaRow(
                kind=kind,
                name=name,
                factor=factor,
                beta=beta,
                stderr=error,
                t=None if error == 0.0 else beta / error,
                r2=float(r2),
                n=n,
                status=STATUS_OK,
                stale=stale_factors.get(factor, False),
            )
        )
    return rows


def _reject_infinite(returns: pd.DataFrame | pd.Series) -> None:
    """Refuse a non-finite return, naming the symbol and the session.

    A zero (or otherwise non-positive) previous close makes ``pct_change``
    infinite. Leaving that in the design produces a NaN coefficient while the row
    still says ``status="ok"``, so it is refused here instead. A plain ``NaN`` is
    different: it means the panel has no observation for that session, and the
    frame build drops that session.
    """

    if isinstance(returns, pd.Series):
        frame = returns.to_frame(name=str(returns.name))
    else:
        frame = returns
    infinite = np.isinf(frame.to_numpy(dtype=float))
    if not infinite.any():
        return
    row, column = np.argwhere(infinite)[0]
    symbol = str(frame.columns[column])
    session = frame.index[row]
    raise MacroBetaDataError(
        f"non-finite return for {symbol!r} on {session.date().isoformat()}: "
        "a non-positive close cannot produce a finite return"
    )


def _panel_returns(
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    benchmark: Optional[str],
) -> pd.DataFrame:
    if not isinstance(prices, pd.DataFrame):
        raise MacroBetaInputError("prices must be a DataFrame indexed by session")
    if prices.empty:
        raise MacroBetaInputError("invalid input — price panel has no rows")
    frame = prices.copy()
    frame.index = _naive_index(frame.index)
    frame = frame.sort_index()
    if benchmark is not None and benchmark not in frame.columns:
        raise MacroBetaInputError(
            f"invalid input — benchmark {benchmark!r} is not in the price panel"
        )
    stamp = pd.Timestamp(as_of).tz_convert("UTC").tz_localize(None)
    frame = frame.loc[frame.index <= stamp]
    if len(frame) < 2:
        raise MacroBetaInputError(
            f"invalid input — no two sessions at or before {stamp.date().isoformat()}"
        )
    prices_only = frame.drop(columns=[benchmark]) if benchmark is not None else frame
    returns = prices_only.pct_change().iloc[1:]
    _reject_infinite(returns)
    if benchmark is not None:
        benchmark_returns = frame[benchmark].pct_change().iloc[1:]
        _reject_infinite(benchmark_returns.rename(benchmark))
        returns = returns.sub(benchmark_returns, axis=0)
    return returns.sort_index(axis=1)


def _sector_returns(
    returns: pd.DataFrame,
    sector_of: Mapping[str, str],
) -> tuple[dict[str, pd.Series], dict[str, int]]:
    symbols = set(returns.columns)
    mapping = {str(key): str(value).strip() for key, value in sector_of.items()}
    missing = sorted(symbols - set(mapping))
    if missing:
        raise MacroBetaInputError(
            "sector map is missing price-panel symbol(s): " + ", ".join(missing)
        )
    unknown = sorted(set(mapping) - symbols)
    if unknown:
        raise MacroBetaInputError(
            "sector map names symbol(s) that are not in the price panel: "
            + ", ".join(unknown)
        )
    if any(not value for value in mapping.values()):
        raise MacroBetaInputError("sector map contains an empty sector name")

    sectors: dict[str, pd.Series] = {}
    excluded: dict[str, int] = {}
    for sector in sorted(set(mapping.values())):
        members = sorted(symbol for symbol, value in mapping.items() if value == sector)
        if not members:
            continue
        block = returns[members]
        complete = block.dropna()
        excluded[sector] = int(len(block) - len(complete))
        sectors[sector] = complete.mean(axis=1)
    return sectors, excluded


def macro_betas(
    prices: pd.DataFrame,
    factor_series: Mapping[str, pd.Series],
    *,
    as_of: datetime,
    factors: Sequence[FactorSpec],
    config: MacroBetaConfig = MacroBetaConfig(),
    sector_of: Optional[Mapping[str, str]] = None,
    benchmark: Optional[str] = None,
) -> MacroBetaReport:
    """Estimate factor betas for every panel entity and mapped sector.

    Rows with fewer than ``config.min_observations`` common sessions are reported
    as ``insufficient_history`` with ``beta=None``; a singular design raises
    :class:`MacroBetaError` naming the collinear pair. A factor whose latest
    release is older than ``config.max_staleness_days`` marks its rows ``stale``
    and adds one warning, but still reports the estimate. A non-finite price
    return raises :class:`MacroBetaDataError` naming the symbol and session.
    """

    stamp = _require_aware(as_of)
    if not isinstance(config, MacroBetaConfig):
        raise MacroBetaInputError("config must be a MacroBetaConfig")
    resolved = [_as_factor(item) for item in factors]
    if not resolved:
        raise MacroBetaInputError("at least one factor is required")
    names = [factor.name for factor in resolved]
    if len(set(names)) != len(names):
        raise MacroBetaInputError("factor names must be unique")
    missing = [name for name in names if name not in factor_series]
    if missing:
        raise MacroBetaInputError("factor series missing: " + ", ".join(sorted(missing)))

    returns = _panel_returns(prices, as_of=stamp, benchmark=benchmark)
    aligned = pd.DataFrame(
        {name: _align_to_sessions(factor_series[name], returns.index) for name in names},
        index=returns.index,
    )

    stale_factors: dict[str, bool] = {}
    warnings: list[str] = []
    for name in names:
        attrs = factor_series[name].attrs
        no_period = int(attrs.get("skipped_no_period", 0))
        if no_period:
            warnings.append(
                f"factor {name}: ignored {no_period} observation(s) with no reference "
                "period (neither value['date'] nor valid_from)"
            )
        dropped = int(attrs.get("dropped_non_finite_changes", 0))
        if dropped:
            warnings.append(
                f"factor {name}: dropped {dropped} non-finite change(s) from the transform"
            )
        latest = attrs.get("latest_release_date")
        stale = False
        if latest is not None:
            published = date.fromisoformat(str(latest))
            age = (stamp.date() - published).days
            stale = age > config.max_staleness_days
            if stale:
                warnings.append(
                    f"factor {name} is stale: latest release {published.isoformat()} "
                    f"is {age} day(s) before as_of (limit {config.max_staleness_days})"
                )
        stale_factors[name] = stale

    rows: list[MacroBetaRow] = []
    for entity in sorted(returns.columns):
        frame = pd.concat([returns[entity].rename("y"), aligned], axis=1).dropna()
        frame = frame.tail(config.window)
        rows.extend(
            _estimate(
                frame,
                names,
                kind=KIND_ENTITY,
                name=entity,
                config=config,
                stale_factors=stale_factors,
            )
        )

    sector_excluded: dict[str, int] = {}
    if sector_of is not None:
        sectors, sector_excluded = _sector_returns(returns, sector_of)
        for sector in sorted(sectors):
            frame = pd.concat([sectors[sector].rename("y"), aligned], axis=1).dropna()
            frame = frame.tail(config.window)
            rows.extend(
                _estimate(
                    frame,
                    names,
                    kind=KIND_SECTOR,
                    name=sector,
                    config=config,
                    stale_factors=stale_factors,
                )
            )

    rows.sort(key=lambda row: (row.kind, row.name, row.factor))
    provenance: dict[str, Any] = {
        "as_of": stamp.isoformat(),
        "mode": _mode_of(factor_series, names),
        "factors": [
            {
                **factor.to_dict(),
                "superseded_vintages": int(
                    factor_series[factor.name].attrs.get("superseded_vintages", 0)
                ),
                "skipped_no_period": int(
                    factor_series[factor.name].attrs.get("skipped_no_period", 0)
                ),
                "dropped_non_finite_changes": int(
                    factor_series[factor.name].attrs.get(
                        "dropped_non_finite_changes", 0
                    )
                ),
                "latest_release_date": factor_series[factor.name].attrs.get(
                    "latest_release_date"
                ),
            }
            for factor in resolved
        ],
        "config": config.to_dict(),
        "benchmark": benchmark,
        "entities": sorted(returns.columns),
        "sectors": sorted(sector_excluded) if sector_of is not None else [],
        "sector_excluded_sessions": dict(sorted(sector_excluded.items())),
        "tie_break": (
            "per reference period: newest (published_at, observation_id) at or before "
            "as_of; a change is dated by the later vintage's publication day"
        ),
        "not_a_forecast": "historical sensitivity over a fixed window; not a return forecast",
    }
    return MacroBetaReport(
        as_of=stamp,
        rows=tuple(rows),
        provenance=provenance,
        warnings=tuple(sorted(warnings)),
    )


def _mode_of(factor_series: Mapping[str, pd.Series], names: Sequence[str]) -> Optional[str]:
    modes = {factor_series[name].attrs.get("mode") for name in names}
    if len(modes) == 1:
        return next(iter(modes))
    return None
