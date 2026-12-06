"""Reproducible performance budgets for the three as-of reads (#56, JAN-091).

The budgets live in ``docs/PERFORMANCE.md`` and this module parses that table,
so the check and the page cannot drift. The fixture is generated from a seed at
run time and never committed; the same seed yields the same checksum over the
sorted primary keys, which every result line prints.

Run it with ``uv run pytest -m benchmark -q``. Set ``JANUS_BENCH_ROWS`` to a
smaller row count for a quick local run, or ``JANUS_BENCH_FIXTURE`` to reuse an
already generated SQLite file (the usual way to keep a 10M fixture between runs).
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import statistics
import time
from pathlib import Path

import pytest

from janus.analysis.feature_store import FeatureStore
from janus.memory.asof import observations_as_of
from janus.memory.store import JanusStore
from scripts.gen_fixture import BASE_AS_OF, DEFAULT_ENTITIES, DEFAULT_SEED, checksum, generate

pytestmark = pytest.mark.benchmark

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "PERFORMANCE.md"

ROWS = int(os.environ.get("JANUS_BENCH_ROWS", "10000000"))
SEED = int(os.environ.get("JANUS_BENCH_SEED", str(DEFAULT_SEED)))
ENTITIES = int(os.environ.get("JANUS_BENCH_ENTITIES", str(DEFAULT_ENTITIES)))
AS_OF = BASE_AS_OF  # the one instant every read is pinned to
ENTITY = "E031"  # a deterministic slice of the fixture
SAMPLE_ROUNDS = 9
WARMUP_ROUNDS = 2

BUDGET_ROW = re.compile(
    r"^\| `(?P<read>as_of|feature|calibration)` "
    r"\| (?P<p50>\d+) ms "
    r"\| (?P<p95>\d+) ms "
    r"\| `(?P<index>[^`]+)` "
    r"\| `(?P<plan>[^`]+)` \|$",
    re.MULTILINE,
)


def documented_budgets() -> dict[str, dict[str, object]]:
    """Parse the budget table out of ``docs/PERFORMANCE.md``."""

    rows = {}
    for match in BUDGET_ROW.finditer(DOC.read_text(encoding="utf-8")):
        rows[match["read"]] = {
            "p50": int(match["p50"]),
            "p95": int(match["p95"]),
            "index": match["index"],
            "plan": match["plan"],
        }
    return rows


def percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def timed(operation) -> list[float]:
    """Milliseconds per execution: two warm-ups, then nine timed runs."""

    for _ in range(WARMUP_ROUNDS):
        operation()
    samples = []
    for _ in range(SAMPLE_ROUNDS):
        started = time.perf_counter()
        operation()
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples


def query_plan(
    connection: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()
) -> list[str]:
    return [
        row[-1]
        for row in connection.execute("EXPLAIN QUERY PLAN " + sql, params)
    ]


def statements_run(connection: sqlite3.Connection, operation) -> list[str]:
    """The SQL the code actually executed, with literals bound in."""

    seen: list[str] = []
    connection.set_trace_callback(seen.append)
    try:
        operation()
    finally:
        connection.set_trace_callback(None)
    return seen


def assert_within(
    read: str,
    samples: list[float],
    plan: list[str],
    budgets: dict[str, dict[str, object]],
) -> None:
    budget = budgets[read]
    p50_budget = int(budget["p50"])
    p95_budget = int(budget["p95"])
    p50 = statistics.median(samples)
    p95 = percentile(samples, 0.95)
    rendered_plan = "\n    ".join(plan) if plan else "<no plan returned>"

    print(
        f"benchmark read={read} rows={ROWS} seed={SEED} "
        f"as_of={AS_OF.isoformat()} p50={p50:.2f}ms p95={p95:.2f}ms "
        f"budget={p50_budget}ms/{p95_budget}ms"
    )
    print(f"    plan: {rendered_plan}")

    problems: list[str] = []
    if p50 > p50_budget:
        problems.append(f"{read}: p50 {p50:.2f} ms exceeds the documented {p50_budget} ms")
    if p95 > p95_budget:
        problems.append(f"{read}: p95 {p95:.2f} ms exceeds the documented {p95_budget} ms")
    expected = str(budget["plan"])
    if not any(expected in line for line in plan):
        problems.append(
            f"{read}: query plan does not use the documented index "
            f"{budget['index']} (missing index or wrong query shape); "
            f"expected plan line containing {expected!r}"
        )
    if problems:
        pytest.fail(
            "\n".join(problems)
            + f"\n  rows={ROWS} seed={SEED} as_of={AS_OF.isoformat()}\n"
            + f"  EXPLAIN QUERY PLAN:\n    {rendered_plan}"
        )


@pytest.fixture(scope="module")
def fixture(tmp_path_factory) -> dict[str, object]:
    """Generate (or reuse) the seeded fixture once for every benchmark."""

    reused = os.environ.get("JANUS_BENCH_FIXTURE")
    if reused:
        path = Path(reused)
        if not path.is_file():
            pytest.fail(f"JANUS_BENCH_FIXTURE is not a file: {path}")
    else:
        path = tmp_path_factory.mktemp("bench") / "janus-bench-fixture.db"
        generate(path, rows=ROWS, seed=SEED, entities=ENTITIES)

    store = JanusStore(str(path))
    try:
        actual_rows = store.connection.execute(
            "SELECT COUNT(*) FROM observation"
        ).fetchone()[0]
        if actual_rows != ROWS:
            pytest.fail(
                f"fixture at {path} holds {actual_rows} observations, "
                f"not JANUS_BENCH_ROWS={ROWS}; generate it or drop the override"
            )
        digest = checksum(store.connection)
        print(
            f"benchmark fixture={path} rows={actual_rows} seed={SEED} "
            f"as_of={AS_OF.isoformat()} checksum={digest}"
        )
        yield {"store": store, "path": path, "checksum": digest}
    finally:
        store.close()


def test_the_benchmark_asserts_the_documented_budgets() -> None:
    budgets = documented_budgets()

    assert set(budgets) == {"as_of", "feature", "calibration"}, (
        "docs/PERFORMANCE.md must document exactly the benchmarked reads"
    )
    for read, budget in budgets.items():
        assert int(budget["p95"]) == int(int(budget["p50"]) * 1.5), (
            f"{read}: the p95 budget must be 1.5x the p50 budget, as the page says"
        )
        assert str(budget["index"]) in str(budget["plan"]), read


def test_the_same_seed_produces_the_same_fixture(tmp_path) -> None:
    rows = min(5_000, ROWS)
    first = generate(tmp_path / "first.db", rows=rows, seed=SEED, entities=ENTITIES)
    second = generate(tmp_path / "second.db", rows=rows, seed=SEED, entities=ENTITIES)

    assert first == second


def test_as_of_read_is_within_budget(fixture) -> None:
    store: JanusStore = fixture["store"]
    connection = store.connection
    read = lambda: observations_as_of(store, ENTITY, AS_OF, limit=500)  # noqa: E731

    sql = next(
        statement
        for statement in statements_run(connection, read)
        if "FROM observation" in statement
    )
    samples = timed(read)
    assert_within("as_of", samples, query_plan(connection, sql), documented_budgets())


def test_feature_snapshot_is_within_budget(fixture) -> None:
    store: JanusStore = fixture["store"]
    connection = store.connection
    features = FeatureStore(store)
    read = lambda: features.snapshot(ENTITY, AS_OF)  # noqa: E731

    sql = next(
        statement
        for statement in statements_run(connection, read)
        if "FROM feature_value" in statement
    )
    assert features.snapshot(ENTITY, AS_OF) is not None
    samples = timed(read)
    assert_within("feature", samples, query_plan(connection, sql), documented_budgets())


def test_calibration_pin_is_within_budget(fixture) -> None:
    store: JanusStore = fixture["store"]
    connection = store.connection
    sql = (
        "SELECT digest, as_of FROM calibration_version "
        "WHERE as_of <= ? ORDER BY as_of DESC, digest DESC LIMIT 1"
    )
    stamp = AS_OF.isoformat()
    read = lambda: connection.execute(sql, (stamp,)).fetchone()  # noqa: E731

    assert read() is not None, "the fixture must contain a calibration version at as_of"
    samples = timed(read)
    assert_within(
        "calibration", samples, query_plan(connection, sql, (stamp,)), documented_budgets()
    )
