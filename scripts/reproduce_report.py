#!/usr/bin/env python3
"""Reproduce every number in ``docs/TECHNICAL-REPORT.md`` from a clean checkout.

One command, no arguments, offline: it loads the committed BeliefBench pack,
runs its baseline arms, then builds a fixed synthetic settled-forecast set in an
in-memory store and reports its calibration. The output is one JSON object with
sorted keys and six-decimal floats, so two runs are byte-identical.

``--write`` rewrites the fenced JSON between the generated markers in the
report; ``--check`` (what ``tests/test_technical_report.py`` runs) compares them and
exits 1 on any drift. Bad input is a named error and exit 2, never a traceback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "core"))

from janus.eval.baselines import run_baselines  # noqa: E402
from janus.eval.beliefbench import load_pack  # noqa: E402
from janus.forecast.calibration_service import CalibrationService  # noqa: E402
from janus.forecast.ledger import PredictionLedger  # noqa: E402
from janus.memory.store import JanusStore  # noqa: E402
from janus.thesis.tracker import ThesisTracker  # noqa: E402

PACK = REPO_ROOT / "core" / "janus" / "eval" / "packs" / "beliefbench_core.json"
REPORT = REPO_ROOT / "docs" / "TECHNICAL-REPORT.md"
BEGIN = "<!-- BEGIN GENERATED: report-numbers -->"
END = "<!-- END GENERATED: report-numbers -->"
AS_OF = datetime(2026, 1, 5, tzinfo=timezone.utc)
PLACES = 6
ENTITY = "ACME"
# Fixed, deliberately mixed set: three resolutions and three refusals, so the
# Brier score is neither 0 nor 1 and a wrong reading is visible.
PROBABILITIES = (0.65, 0.55, 0.80, 0.40, 0.70, 0.30)
OUTCOMES = (1.0, 1.0, 1.0, 0.0, 1.0, 0.0)


class ReportError(RuntimeError):
    """A malformed pack, report file or drift between the two."""


def _number(value: Any) -> float:
    return round(float(value), PLACES)


def build_settled_store() -> JanusStore:
    """A store holding the fixed settled set the calibration numbers come from."""

    store = JanusStore(":memory:")
    tracker = ThesisTracker(store)
    ledger = PredictionLedger(store)
    for index, (probability, outcome) in enumerate(zip(PROBABILITIES, OUTCOMES)):
        thesis = tracker.create(
            entity_id=ENTITY,
            statement=f"reproduction case {index}: direction over one month",
            horizon="1M",
            as_of=AS_OF,
            assumptions=["synthetic sample"],
            catalysts=["synthetic resolution"],
            risks=["not a real market observation"],
            falsifiers=["the synthetic outcome flips"],
        )
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=AS_OF,
            model_version="baseline-0.1",
            features_hash=f"reproduce-{index}",
            probability=probability,
        )
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up" if outcome else "down"},
            source="reproduce_report",
            realized_at=AS_OF + timedelta(days=30),
            score=outcome,
        )
    return store


def collect() -> dict[str, Any]:
    """The report's numbers: baselines, calibration and the rows behind them."""

    try:
        pack_bytes = PACK.read_bytes()
    except OSError as exc:
        raise ReportError(f"could not read the pack {PACK}: {exc}") from exc
    try:
        bench = load_pack(PACK)
    except Exception as exc:  # a bad pack is input, not a crash
        raise ReportError(f"could not load the pack {PACK}: {exc}") from exc

    reports = run_baselines(bench)
    baselines = {
        name: {"score": _number(report.brier), "n": int(report.n)}
        for name, report in sorted(reports.items())
    }

    store = build_settled_store()
    calibration = CalibrationService.from_store(store)
    if calibration.brier is None or calibration.ece is None:
        raise ReportError("the fixed settled set produced no calibration numbers")

    return {
        "as_of": AS_OF.isoformat(),
        "pack_sha256": hashlib.sha256(pack_bytes).hexdigest(),
        "rows": {
            "scenarios": len(bench.scenarios),
            "settled": int(calibration.n),
            "baselines": {name: entry["n"] for name, entry in baselines.items()},
        },
        "beliefbench": {"pack_id": bench.pack_id, "baselines": baselines},
        "calibration": {
            "brier": _number(calibration.brier),
            "ece": _number(calibration.ece),
        },
    }


def render(payload: dict[str, Any]) -> str:
    """The JSON the report carries: sorted keys, one trailing newline."""

    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def block() -> str:
    return f"{BEGIN}\n```json\n{render(collect())}```\n{END}"


def read_report() -> str:
    try:
        return REPORT.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReportError(f"could not read the report {REPORT}: {exc}") from exc


def find_block(text: str) -> str:
    start = text.find(BEGIN)
    stop = text.find(END)
    if start < 0 or stop < 0 or stop < start:
        raise ReportError(
            f"{REPORT} is missing the generated markers "
            f"{BEGIN!r} / {END!r}"
        )
    return text[start : stop + len(END)]


def write_report(text: str) -> str:
    return text.replace(find_block(text), block(), 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true", help="rewrite the generated block")
    group.add_argument(
        "--check", action="store_true", help="fail when the block differs from a fresh run"
    )
    args = parser.parse_args(argv)

    try:
        if args.write:
            text = read_report()
            updated = write_report(text)
            if updated == text:
                print(f"report numbers are current: {REPORT.relative_to(REPO_ROOT)}")
            else:
                REPORT.write_text(updated, encoding="utf-8")
                print(f"rewrote {REPORT.relative_to(REPO_ROOT)}")
            return 0
        if args.check:
            current = find_block(read_report())
            expected = block()
            if current != expected:
                print(
                    "report numbers drifted from scripts/reproduce_report.py; "
                    "run `uv run python scripts/reproduce_report.py --write`",
                    file=sys.stderr,
                )
                return 1
            print(f"report numbers match: {REPORT.relative_to(REPO_ROOT)}")
            return 0
        print(render(collect()), end="")
        return 0
    except ReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
