#!/usr/bin/env python3
"""Case study 2: record a prediction, settle it, read it back (#61).

Run with ``uv run python examples/case_study_forecast.py``. Offline and
deterministic: one fixed ``as_of``, one record, one settlement thirty days
later, then the settled row as the ledger returns it. Nothing prints a
timestamp from the wall clock, so two runs are byte-identical.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _fixtures as fixtures  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as workdir:
        store = fixtures.make_store(str(Path(workdir) / "case.db"))
        fixtures.seed_observations(store)
        prediction_id = fixtures.seed_thesis(store)
        fixtures.settle(store, prediction_id, score=1.0)

        pairs = [pair for pair in store.settled_predictions() if pair[0].id == prediction_id]
        all_rows = len(store.settled_predictions())

    if len(pairs) != 1:
        raise RuntimeError(
            "the settled prediction must be readable from the ledger exactly once, "
            f"got {len(pairs)} rows"
        )
    prediction, outcome = pairs[0]
    print("Janus case study: forecast and settlement")
    print(f"as_of={fixtures.AS_OF.isoformat()}")
    print(
        f"recorded target={prediction.target} horizon={prediction.horizon} "
        f"probability={prediction.probability:.2f}"
    )
    print(f"settled=true score={outcome.score:.1f} settled_rows={all_rows}")
    print(
        "The score is the realized outcome recorded at settlement, not a promise: "
        "research tooling, not investment advice."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
