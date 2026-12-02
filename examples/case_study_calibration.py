#!/usr/bin/env python3
"""Case study 3: calibration over a settled ledger (#61).

Run with ``uv run python examples/case_study_calibration.py``. Offline and
deterministic: the six settled rows come from :mod:`examples._fixtures`, so the
Brier score and the coverage line are the same two numbers on every run.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _fixtures as fixtures  # noqa: E402
from janus.forecast.calibration_service import CalibrationService  # noqa: E402

#: One bucket: a prediction above 0.5 is an "up" call.
THRESHOLD = 0.5


def main() -> int:
    with tempfile.TemporaryDirectory() as workdir:
        store = fixtures.make_store(str(Path(workdir) / "case.db"))
        fixtures.seed_settled(store)
        report = CalibrationService.from_store(store)
        pairs = store.settled_predictions()

    if report.brier is None or report.ece is None:
        raise RuntimeError("the calibration report must carry a Brier score and ECE")
    up_calls = [1 for prediction, _ in pairs if (prediction.probability or 0.0) >= THRESHOLD]
    hits = [
        1
        for prediction, outcome in pairs
        if (prediction.probability or 0.0) >= THRESHOLD and outcome.score == 1.0
    ]
    coverage = len(hits) / len(up_calls) if up_calls else 0.0

    print("Janus case study: calibration")
    print(f"as_of={fixtures.AS_OF.isoformat()}")
    print(f"settled={report.n} up_calls={len(up_calls)}")
    print(f"brier={report.brier:.4f} ece={report.ece:.4f}")
    print(f"directional_coverage={coverage:.4f} (up calls that resolved up)")
    print("Synthetic sample, six rows: research tooling, not investment advice.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
