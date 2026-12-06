"""JAN-091 / #56: the as-of hot path on a 10M-row fixture.

Default `pytest` skips this suite (`addopts = -m "not benchmark"` in
`pyproject.toml`); `uv run pytest -m benchmark` runs it. Budgets live in
`docs/PERFORMANCE.md` and are parsed from the table there, so the doc and the
check cannot drift apart: edit one, you must edit the other.
"""

from __future__ import annotations

import os
import re
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.memory.asof import observations_as_of
from janus.memory.snapshot_archive import _feature_rows
from janus.memory.store import JanusStore
from scripts.gen_fixture import DEFAULT_AS_OF, DEFAULT_SEED, build_fixture, fixture_checksums

pytestmark = pytest.mark.benchmark

ROWS = int(os.environ.get("JANUS_BENCH_ROWS", "0")) or 10_000_000
REPEATS = 5
TOLERANCE = 1.5
DOC = Path(__file__).resolve().parents[2] / "docs" / "PERFORMANCE.md"


def _budgets() -> dict[str, float]:
    """The `| query | budget p50 (ms) |` table, as the test will assert it."""

    budgets: dict[str, float] = {}
    for line in DOC.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\|\s*([a-z][a-z -]+?)\s*\|\s*(\d+)\s*\|", line)
        if match:
            budgets[match.group(1).strip()] = float(match.group(2))
    assert budgets, f"no budget rows parsed from {DOC}"
    return budgets


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> JanusStore:
    path = tmp_path_factory.mktemp("bench") / "fixture.db"
    build_fixture(path, rows=ROWS, seed=DEFAULT_SEED)
    return JanusStore(str(path))


def _percentiles(samples: list[float]) -> tuple[float, float]:
    ordered = sorted(samples)
    p50 = statistics.median(ordered)
    p95_index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return p50, ordered[p95_index]


def _measure(store: JanusStore, name: str, call, budget: float, explain_sql: str) -> tuple[float, float]:
    call()  # warm the page cache: the budget is steady-state cost, not first touch
    samples: list[float] = []
    for _ in range(REPEATS):
        started = time.perf_counter()
        call()
        samples.append((time.perf_counter() - started) * 1000)
    p50, p95 = _percentiles(samples)
    print(f"{name}: rows={ROWS} p50={p50:.1f}ms p95={p95:.1f}ms budget={budget:.0f}ms")
    if p50 > budget * TOLERANCE:
        plan = store.connection.execute("EXPLAIN QUERY PLAN " + explain_sql).fetchall()
        raise AssertionError(
            f"{name} p50 {p50:.1f}ms exceeds budget {budget:.0f}ms x{TOLERANCE}"
            f" on a {ROWS}-row fixture; query plan: {[tuple(row) for row in plan]}"
        )
    return p50, p95


def test_the_as_of_query_is_within_budget(store: JanusStore) -> None:
    as_of = datetime.fromisoformat(DEFAULT_AS_OF).astimezone(timezone.utc)
    budget = _budgets()["as-of observations"]
    _measure(
        store,
        "as-of observations",
        lambda: observations_as_of(store, "e-0007", as_of),
        budget,
        "SELECT * FROM observation WHERE entity_id = 'e-0007' AND published_at <= 'x'",
    )


def test_the_feature_read_is_within_budget(store: JanusStore) -> None:
    as_of = datetime.fromisoformat(DEFAULT_AS_OF).astimezone(timezone.utc)
    budget = _budgets()["feature read"]
    _measure(
        store,
        "feature read",
        lambda: _feature_rows(store, as_of),
        budget,
        "SELECT * FROM feature_value WHERE as_of <= 'x' AND computed_at <= 'x'",
    )


def test_the_calibration_rollup_is_within_budget(store: JanusStore) -> None:
    budget = _budgets()["calibration rollup"]
    _measure(
        store,
        "calibration rollup",
        lambda: sum(1 for _ in store.settled_predictions()),
        budget,
        "SELECT * FROM prediction JOIN outcome ON outcome.prediction_id = prediction.id",
    )


def test_two_runs_with_the_same_seed_produce_the_same_checksum(tmp_path: Path) -> None:
    """AC1: the fixture is a function of its seed, not of the machine."""

    rows = min(ROWS, 20_000)
    first = tmp_path / "a.db"
    second = tmp_path / "b.db"
    build_fixture(first, rows=rows, seed=DEFAULT_SEED)
    build_fixture(second, rows=rows, seed=DEFAULT_SEED)
    first_sums = fixture_checksums(JanusStore(str(first)))
    second_sums = fixture_checksums(JanusStore(str(second)))
    assert first_sums == second_sums, f"same seed, different fixture: {first_sums} != {second_sums}"
    assert len(second_sums) == 4
