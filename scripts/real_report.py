#!/usr/bin/env python3
"""Deterministic walk-forward report CLI for janus (#730).

Two entry points:

* ``--fixture --json`` / ``--fixture --check`` run the committed synthetic
  fixture end to end on a clean checkout and prove byte-for-byte determinism;
* ``--prices ... --sectors ... --pack-id ... --out ... --json ...`` runs the
  operator's own panel (optionally with ``--holdout-prices``) and writes the
  markdown and JSON reports.

The fixture panel is synthetic and is not market data. No orders are placed and
the report makes no claim about future performance.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "core"))

from janus.eval.real_report import (  # noqa: E402
    DEFAULT_BOOTSTRAP,
    DEFAULT_COSTS_BPS,
    DEFAULT_FOLD_EVERY,
    DEFAULT_MIN_TRAIN_ROWS,
    DEFAULT_SEED,
    RealReportError,
    build_report,
    load_price_panel,
    load_report_pack,
    load_sectors,
    render_json,
    render_markdown,
    validate_config,
)
from janus.eval.real_pack import HORIZONS  # noqa: E402

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "real_report"
FIXTURE_PRICES = FIXTURE_DIR / "prices.csv"
FIXTURE_HOLDOUT_PRICES = FIXTURE_DIR / "holdout_prices.csv"
FIXTURE_SECTORS = FIXTURE_DIR / "sectors.csv"
FIXTURE_EXPECTED = FIXTURE_DIR / "expected.json"

FIXTURE_PACK_ID = "fixture-real-report"
FIXTURE_HORIZONS: tuple[str, ...] = ("1D", "1W", "1M")
FIXTURE_FOLD_EVERY = 12
FIXTURE_BOOTSTRAP = 500
FIXTURE_SEED = 7
FIXTURE_COSTS_BPS = 10.0
FIXTURE_MIN_TRAIN_ROWS = 10


def build_fixture_report() -> dict[str, Any]:
    """Build the committed synthetic fixture report (fixed config)."""

    prices = load_price_panel(FIXTURE_PRICES)
    holdout = load_price_panel(FIXTURE_HOLDOUT_PRICES)
    sectors = load_sectors(FIXTURE_SECTORS)
    return build_report(
        prices,
        pack_id=FIXTURE_PACK_ID,
        horizons=FIXTURE_HORIZONS,
        version="1.0.0",
        fold_every=FIXTURE_FOLD_EVERY,
        sectors=sectors,
        costs_bps=FIXTURE_COSTS_BPS,
        bootstrap=FIXTURE_BOOTSTRAP,
        seed=FIXTURE_SEED,
        min_train_rows=FIXTURE_MIN_TRAIN_ROWS,
        require_clean=True,
        provenance="synthetic-fixture",
        holdout_panel=holdout,
    )


def _write_text(path: str | Path, body: str) -> None:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise RealReportError("io_error", f"cannot write {target}: {exc}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Deterministic walk-forward BeliefBench report over a prices-only pack. "
            "No orders are executed and no claim is made about future returns."
        )
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="run the committed synthetic fixture (NOT market data)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="with --fixture, compare canonical JSON to tests/fixtures/real_report/expected.json",
    )
    parser.add_argument(
        "--json",
        nargs="?",
        const="-",
        default=None,
        metavar="PATH",
        help="write canonical JSON to PATH; '-' or omitted value prints stdout in fixture mode",
    )
    parser.add_argument("--out", default=None, metavar="PATH", help="markdown report path")
    parser.add_argument("--prices", default=None, metavar="CSV", help="operator panel: date,symbol,close")
    parser.add_argument("--sectors", default=None, metavar="CSV", help="optional symbol,sector CSV")
    parser.add_argument("--pack-id", default=None, metavar="ID", help="id embedded in the report pack")
    parser.add_argument("--pack", default=None, metavar="JSON", help="optional existing BeliefBench pack JSON")
    parser.add_argument("--holdout-prices", default=None, metavar="CSV", help="held-out panel evaluated once, never trained on")
    parser.add_argument("--allow-external", action="store_true", help="allow a pack whose provenance is not in-repo")
    parser.add_argument("--allow-holdout", action="store_true", help="allow loading a holdout split pack (in-repo packs also verify HOLDOUT.sha256)")
    parser.add_argument("--require-clean", action="store_true", help="refuse to render when contamination checks find a hit")
    parser.add_argument("--horizon", action="append", default=None, metavar="LABEL", help="horizon to mint (repeatable; default all)")
    parser.add_argument("--fold-every", type=int, default=DEFAULT_FOLD_EVERY, help="sessions between fold cuts")
    parser.add_argument("--min-train-rows", type=int, default=DEFAULT_MIN_TRAIN_ROWS, help="minimum resolved training rows per fold")
    parser.add_argument("--costs-bps", type=float, default=DEFAULT_COSTS_BPS, help="turnover cost in basis points")
    parser.add_argument("--bootstrap", type=int, default=DEFAULT_BOOTSTRAP, help="bootstrap resamples per arm")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="seed for random arm and bootstrap")
    return parser


def _check_fixture(args: argparse.Namespace) -> int:
    report = build_fixture_report()
    if args.check:
        fresh = render_json(report)
        try:
            expected = FIXTURE_EXPECTED.read_text(encoding="utf-8")
        except OSError as exc:
            raise RealReportError("drift", f"cannot read fixture expectation: {exc}") from exc
        if fresh != expected:
            print(
                "error [drift]: fixture report differs from "
                "tests/fixtures/real_report/expected.json; refresh it only from a "
                "clean checkout of the same inputs",
                file=sys.stderr,
            )
            return 1
        print("fixture report matches tests/fixtures/real_report/expected.json")
        return 0
    if args.out:
        _write_text(args.out, render_markdown(report))
    if args.json == "-":
        print(render_json(report), end="")
    elif args.json is not None:
        _write_text(args.json, render_json(report))
    elif not args.out:
        print(render_markdown(report), end="")
    return 0


def _run_operator(args: argparse.Namespace) -> int:
    if not args.prices:
        raise RealReportError("invalid_arguments", "--prices is required unless --fixture is used")
    if args.out is None or args.json is None:
        raise RealReportError("invalid_arguments", "operator runs require --out PATH and --json PATH")
    if args.holdout_prices and args.pack is None and not args.pack_id:
        raise RealReportError("invalid_arguments", "--pack-id is required")
    panel = load_price_panel(args.prices)
    sectors = load_sectors(args.sectors) if args.sectors else None
    holdout = load_price_panel(args.holdout_prices) if args.holdout_prices else None
    horizons = tuple(args.horizon) if args.horizon else tuple(HORIZONS)
    pack_payload = None
    pack_id = args.pack_id
    if args.pack:
        pack_payload = load_report_pack(
            args.pack,
            allow_external=args.allow_external,
            allow_holdout=args.allow_holdout,
        )
        if pack_payload.get("split", "dev") == "holdout":
            raise RealReportError(
                "holdout_refused",
                "a holdout pack cannot be evaluated as the dev pack; use --holdout-prices "
                "or the harness holdout isolation path",
            )
        pack_id = pack_id or str(pack_payload.get("pack_id") or "")
    if not pack_id:
        raise RealReportError("invalid_arguments", "--pack-id is required")
    report = build_report(
        panel,
        pack_id=pack_id,
        horizons=horizons,
        version="1.0.0",
        fold_every=args.fold_every,
        sectors=sectors,
        costs_bps=args.costs_bps,
        bootstrap=args.bootstrap,
        seed=args.seed,
        min_train_rows=args.min_train_rows,
        require_clean=args.require_clean,
        provenance="operator-panel",
        holdout_panel=holdout,
        pack_payload=pack_payload,
        allow_external=args.allow_external,
        allow_holdout=args.allow_holdout,
        pack_path=args.pack,
    )
    body = render_json(report)
    markdown = render_markdown(report)
    _write_text(args.out, markdown)
    if args.json == "-":
        print(body, end="")
    else:
        _write_text(args.json, body)
    if args.json != "-":
        print(f"wrote {args.out} and {args.json}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2
    try:
        if args.fixture and (args.prices or args.pack or args.holdout_prices):
            raise RealReportError(
                "invalid_arguments", "--fixture cannot be combined with operator inputs"
            )
        if args.check and not args.fixture:
            raise RealReportError("invalid_arguments", "--check requires --fixture")
        validate_config(
            horizons=tuple(args.horizon) if args.horizon else tuple(HORIZONS),
            fold_every=args.fold_every,
            costs_bps=args.costs_bps,
            bootstrap=args.bootstrap,
            min_train_rows=args.min_train_rows,
        )
        if args.fixture:
            return _check_fixture(args)
        return _run_operator(args)
    except RealReportError as exc:
        print(f"error [{exc.code}]: {exc.detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
