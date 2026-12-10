"""Build a walk-forward BeliefBench pack from an operator price panel (#730).

The committed pack is synthetic on purpose: it is reproducible without licensed
data. A real evaluation needs the same schema built from the operator's own
panel, with every question fixed at an ``as_of`` and resolved only from a later
close. This module is that builder.

It is deliberately narrow:

* the only input is a wide close panel (rows are session dates, columns are
  entity ids), so a question can be reconstructed from the data;
* a scenario is minted at ``t`` and resolved at ``t + horizon``; the question,
  the threshold and the evidence are the close at ``t`` and earlier, never a
  later row;
* the outcome is ``1`` when the resolved close is strictly above the threshold;
* the regime is a deterministic reading of the trailing 50-session trend and
  20-session volatility at ``t``, not a label chosen after the outcome;
* the provenance says the pack is operator-supplied and carries the panel's
  SHA-256, so it is never mistaken for the in-repo corpus and
  ``load_pack(..., allow_external=True)`` is required to read it.

The output is clock-free and byte-stable: keys are sorted, the row set is
ordered, and no path or wall-clock value enters the JSON.
"""

from __future__ import annotations

import hashlib
import json
import os

import pandas as pd
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .beliefbench import REGIMES

#: Horizon label -> sessions to resolution.
HORIZONS: dict[str, int] = {
    "1D": 1,
    "1W": 5,
    "1M": 21,
    "3M": 63,
    "1Y": 252,
}
MIN_HISTORY = 50
VOL_WINDOW = 20


class PackBuildError(ValueError):
    """The panel cannot produce an honest pack."""


@dataclass(frozen=True)
class BuiltPack:
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.payload

    def __len__(self) -> int:
        return len(self.payload["scenarios"])


def panel_sha256(prices: pd.DataFrame) -> str:
    """A content hash over canonical rows, not the CSV bytes."""

    rows = [
        [stamp.isoformat(), str(symbol), float(prices.at[stamp, symbol])]
        for stamp in prices.index
        for symbol in prices.columns
    ]
    return hashlib.sha256(
        json.dumps(rows, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _regime(closes: pd.Series) -> str:
    """Trailing-only regime: trend and volatility at the cut, never after it."""

    window = closes.tail(MIN_HISTORY)
    if len(window) < MIN_HISTORY:
        return "mixed"
    average = float(window.mean())
    last = float(window.iloc[-1])
    returns = window.pct_change().dropna().tail(VOL_WINDOW)
    volatility = float(returns.std()) if len(returns) > 1 else 0.0
    if last > average and volatility <= 0.02:
        return "risk-on"
    if last < average and volatility > 0.02:
        return "risk-off"
    return "mixed"


def _threshold_text(value: float) -> str:
    return format(value, ".6f").rstrip("0").rstrip(".")


def build_walk_forward_pack(
    prices: pd.DataFrame,
    *,
    pack_id: str,
    version: str = "1.0.0",
    horizons: Sequence[str] = tuple(HORIZONS),
    fold_every: int = 21,
    sectors: Optional[Mapping[str, str]] = None,
    split: str = "dev",
) -> BuiltPack:
    """Mint scenarios at every ``fold_every`` sessions for each horizon."""

    if not isinstance(prices.index, pd.DatetimeIndex):
        raise PackBuildError("panel index must be a DatetimeIndex")
    frame = prices.sort_index().astype(float)
    if frame.empty or not len(frame.columns):
        raise PackBuildError("panel is empty")
    if frame.isna().any().any():
        raise PackBuildError("panel contains NaN; align the series first")
    if not 1 <= fold_every <= 252:
        raise PackBuildError("fold_every must be in [1, 252]")
    unknown = [name for name in horizons if name not in HORIZONS]
    if unknown:
        raise PackBuildError(
            "unknown horizon(s): " + ", ".join(unknown) + "; choose from "
            + ", ".join(HORIZONS)
        )
    if not horizons:
        raise PackBuildError("at least one horizon is required")
    sector_of = {str(key): str(value) for key, value in (sectors or {}).items()}

    scenarios: list[dict[str, Any]] = []
    for symbol in sorted(str(column) for column in frame.columns):
        closes = frame[symbol].dropna()
        latest = max(HORIZONS[name] for name in horizons)
        if len(closes) <= max(MIN_HISTORY, latest):
            raise PackBuildError(
                f"symbol {symbol} has {len(closes)} sessions; needs more than "
                f"max({MIN_HISTORY}, {latest})"
            )
        for position in range(MIN_HISTORY - 1, len(closes) - latest, fold_every):
            stamp = closes.index[position]
            base = float(closes.iloc[position])
            as_of = stamp.to_pydatetime()
            if as_of.tzinfo is None:
                as_of = as_of.replace(tzinfo=timezone.utc)
            as_of = as_of.astimezone(timezone.utc)
            for horizon in horizons:
                resolved_position = position + HORIZONS[horizon]
                resolved_stamp = closes.index[resolved_position]
                resolved_at = resolved_stamp.to_pydatetime()
                if resolved_at.tzinfo is None:
                    resolved_at = resolved_at.replace(tzinfo=timezone.utc)
                resolved_at = resolved_at.astimezone(timezone.utc)
                resolved_close = float(closes.iloc[resolved_position])
                outcome = 1 if resolved_close > base else 0
                question = (
                    f"Will {symbol} close above {_threshold_text(base)} on "
                    f"{resolved_at.date().isoformat()}?"
                )
                scenarios.append(
                    {
                        "id": (
                            f"real-{symbol}-{as_of.date().isoformat()}-"
                            f"{horizon}".lower()
                        ),
                        "entity_id": symbol,
                        "as_of": as_of.isoformat(),
                        "resolved_at": resolved_at.isoformat(),
                        "question": question,
                        "resolution": {
                            "outcome": outcome,
                            "answer": "up" if outcome else "down",
                            "threshold": base,
                            "resolved_close": resolved_close,
                        },
                        "horizon": horizon,
                        "tags": [sector_of.get(symbol, "equity")],
                        "regime": _regime(closes.iloc[: position + 1]),
                        "evidence": [
                            {
                                "text": (
                                    f"{symbol} closed at {_threshold_text(base)} on "
                                    f"{as_of.date().isoformat()}"
                                ),
                                "observed_at": as_of.isoformat(),
                            }
                        ],
                    }
                )
    if not scenarios:
        raise PackBuildError("the panel produced no scenarios; add history")
    scenarios.sort(key=lambda row: row["id"])
    identities = [row["id"] for row in scenarios]
    if len(set(identities)) != len(identities):
        raise PackBuildError("the panel produced duplicate scenario ids")

    payload = {
        "pack_id": pack_id,
        "version": version,
        "split": split,
        "provenance": {
            "authored": "operator-supplied",
            "note": (
                "Built from the operator's price panel by "
                "janus eval beliefbench-build; the panel is not redistributed."
            ),
            "panel_sha256": panel_sha256(frame),
            "scenarios": len(scenarios),
        },
        "scenarios": scenarios,
    }
    return BuiltPack(payload)


def write_pack(path: str | Path, built: BuiltPack) -> Path:
    """Write canonical bytes atomically; return the path."""

    target = Path(path)
    body = json.dumps(
        built.to_dict(), indent=2, sort_keys=True, allow_nan=False
    ) + "\n"
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(body, encoding="utf-8", newline="\n")
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise PackBuildError(f"cannot write {target}: {exc}") from exc
    return target


def coverage(built: BuiltPack) -> dict[str, Any]:
    """Counts a caller can print before deciding whether to publish."""

    scenarios = built.payload["scenarios"]
    horizons: dict[str, int] = {}
    tags: dict[str, int] = {}
    regimes: dict[str, int] = {}
    for row in scenarios:
        horizons[row["horizon"]] = horizons.get(row["horizon"], 0) + 1
        for tag in row["tags"]:
            tags[tag] = tags.get(tag, 0) + 1
        regimes[row["regime"]] = regimes.get(row["regime"], 0) + 1
    return {
        "scenarios": len(scenarios),
        "horizons": horizons,
        "tags": tags,
        "regimes": regimes,
        "missing_regimes": sorted(set(REGIMES) - set(regimes)),
    }
