#!/usr/bin/env python3
"""Regenerate the settled-forecast fixture used to evaluate regime labels (#737).

The evaluation needs forecasts paired with the committed 420-row regime price
fixture. Rather than commit numbers nobody can trace, the forecast set is
derived deterministically from `tests/fixtures/regime/prices.csv`:

* every 7th price row starting at row 120, while a 5-row horizon still fits;
* `probability` is the breadth-derived baseline
  ``clamp(0.5 + (breadth - 0.5) * 0.4, 0.05, 0.95)``;
* `outcome` is 1 when close rose over the 5-row horizon, else 0;
* `realized_at` is the row at the end of that horizon.

Usage: ``python scripts/gen_regime_forecasts.py [--check]``. ``--check`` writes
nothing and exits 1 when the checked-in fixture differs from what the price
fixture yields. Re-running the generator is how the checked-in bytes change.
"""

from __future__ import annotations

import argparse
import sys
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

from janus.analysis.regime_eval import read_price_csv  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PRICES = ROOT / "tests" / "fixtures" / "regime" / "prices.csv"
FORECASTS = ROOT / "tests" / "fixtures" / "regime" / "forecasts.csv"
FIRST_ROW = 120
STEP = 7
HORIZON = 5
HEADER = (
    "prediction_id,as_of,probability,outcome,realized_at,horizon"
)


def _aware(stamp: object) -> str:
    return stamp.to_pydatetime().replace(tzinfo=timezone.utc).isoformat()


def render() -> str:
    frame = read_price_csv(PRICES)
    lines = [HEADER]
    for index in range(FIRST_ROW, len(frame) - HORIZON - 1, STEP):
        change = float(frame["close"].iloc[index + HORIZON]) - float(
            frame["close"].iloc[index]
        )
        breadth = float(frame["breadth"].iloc[index])
        probability = min(max(0.5 + (breadth - 0.5) * 0.4, 0.05), 0.95)
        lines.append(
            ",".join(
                (
                    f"p{index}",
                    _aware(frame.index[index]),
                    f"{probability:.6f}",
                    "1" if change > 0 else "0",
                    _aware(frame.index[index + HORIZON]),
                    "1W",
                )
            )
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of writing")
    args = parser.parse_args(argv)

    rendered = render()
    if args.check:
        try:
            committed = FORECASTS.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"{FORECASTS}: cannot read: {exc}", file=sys.stderr)
            return 1
        if committed != rendered:
            print(
                f"{FORECASTS}: out of date; re-run "
                "python scripts/gen_regime_forecasts.py",
                file=sys.stderr,
            )
            return 1
        print(f"{FORECASTS}: forecast fixture is up to date")
        return 0

    FORECASTS.write_text(rendered, encoding="utf-8")
    print(f"{FORECASTS}: wrote {rendered.count(chr(10)) - 1} forecasts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
