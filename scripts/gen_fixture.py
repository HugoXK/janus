#!/usr/bin/env python3
"""Generate a deterministic benchmark fixture store (JAN-091 / #56).

The 10M-row fixture never enters git: it is generated from a seed, and the
generator prints one checksum over the sorted primary keys so two runs with the
same seed can be compared without shipping the rows. `tests/benchmarks/` builds
its store through :func:`build_fixture` so the benchmark and this CLI cannot
describe two different fixtures.

Usage::

    python scripts/gen_fixture.py --out build/bench.db            # 10M rows
    python scripts/gen_fixture.py --rows 200000 --seed 7          # smoke size
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

from janus.memory.store import JanusStore  # noqa: E402

DEFAULT_ROWS = 10_000_000
DEFAULT_SEED = 20261206
DEFAULT_ENTITIES = 500
DEFAULT_AS_OF = "2026-12-06T12:00:00+00:00"
WINDOW_DAYS = 365
BATCH = 20_000


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _observation_rows(
    rows: int, seed: int, entities: int, as_of: datetime
) -> Iterator[tuple[Any, ...]]:
    """Observations spread over the year before ``as_of``, one per second-ish."""

    span = as_of - timedelta(days=WINDOW_DAYS)
    kinds = ("price", "filing", "news")
    for i in range(rows):
        published = span + timedelta(seconds=int(i * WINDOW_DAYS * 86400 / rows))
        observed = published + timedelta(minutes=7)
        entity = f"e-{i % entities:04d}"
        obs_id = f"obs-{i:09d}"
        yield (
            obs_id,
            entity,
            kinds[i % len(kinds)],
            f"src-{i % 7}",
            _iso(published),
            _iso(observed),
            None,
            None,
            json.dumps({"px": round(100 + (i % 1000) / 10, 2)}, separators=(",", ":")),
            "usd",
            round(0.5 + (i % 50) / 100, 2),
            hashlib.sha256(obs_id.encode("utf-8")).hexdigest(),
            None,
        )


def _feature_rows(
    rows: int, seed: int, entities: int, as_of: datetime
) -> Iterator[tuple[Any, ...]]:
    """Feature values, five names per entity per month, forced in PK order."""

    months = [as_of - timedelta(days=30 * k) for k in range(12, -1, -1)]
    names = ("momentum", "vol", "carry", "value", "quality")
    produced = 0
    for month in months:  # as_of ascending: the primary key's second column
        for entity_index in range(entities):  # entity_id ascending
            for name in names:
                for version in ("v1",):
                    if produced >= rows:
                        return
                    entity = f"e-{entity_index:04d}"
                    produced += 1
                    yield (
                        entity,
                        _iso(month),
                        name,
                        version,
                        json.dumps({"v": round((produced % 200) / 100, 3)}, separators=(",", ":")),
                        hashlib.sha256(f"{entity}|{name}|{version}".encode()).hexdigest(),
                        hashlib.sha256(str(produced).encode()).hexdigest(),
                        _iso(month + timedelta(hours=3)),
                    )


def _settled_rows(
    rows: int, seed: int, entities: int, as_of: datetime
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Predictions with a settled, scorable outcome at or before ``as_of``."""

    span = as_of - timedelta(days=WINDOW_DAYS)
    predictions: list[tuple[Any, ...]] = []
    outcomes: list[tuple[Any, ...]] = []
    for i in range(rows):
        created = span + timedelta(seconds=int(i * WINDOW_DAYS * 86400 / max(rows, 1)))
        realized = created + timedelta(days=30)
        pred_id = f"pred-{i:07d}"
        outcome_id = f"out-{i:07d}"
        predictions.append(
            (
                pred_id,
                f"thesis-{i % max(entities, 1):04d}",
                "up",
                "1m",
                round(0.5 + (i % 50) / 100, 2),
                "{}",
                "model-v1",
                hashlib.sha256(pred_id.encode()).hexdigest(),
                _iso(created),
                _iso(created),
                outcome_id,
            )
        )
        outcomes.append(
            (
                outcome_id,
                pred_id,
                json.dumps({"px": 1.0}, separators=(",", ":")),
                _iso(realized),
                f"src-{i % 7}",
                float(i % 2),
            )
        )
    return predictions, outcomes


def _checksum(store: JanusStore, sql: str) -> str:
    """Digest one table's primary keys; ``sql`` is spelled out, never interpolated."""

    digest = hashlib.sha256()
    for row in store.connection.execute(sql):
        digest.update("|".join(str(value) for value in row).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


# One literal statement per table: the columns are chosen in the SQL itself, so
# no table or column name is ever formatted into a query.
CHECKSUMS = {
    "observation": "SELECT id FROM observation ORDER BY id",
    "feature_value": (
        "SELECT entity_id, as_of, name, version FROM feature_value"
        " ORDER BY entity_id, as_of, name, version"
    ),
    "prediction": "SELECT id FROM prediction ORDER BY id",
    "outcome": "SELECT id FROM outcome ORDER BY id",
}


def build_fixture(
    path: str | Path,
    *,
    rows: int = DEFAULT_ROWS,
    seed: int = DEFAULT_SEED,
    entities: int = DEFAULT_ENTITIES,
    as_of: datetime | None = None,
) -> dict[str, int]:
    """Write the fixture to ``path`` (overwriting) and return row counts."""

    moment = as_of or datetime.fromisoformat(DEFAULT_AS_OF)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    store = JanusStore(str(target))
    store.connection.execute("PRAGMA synchronous = OFF")
    store.connection.execute("PRAGMA cache_size = -200000")

    observation_sql = (
        "INSERT INTO observation (id, entity_id, kind, source, published_at, observed_at,"
        " valid_from, valid_to, value, unit, confidence, raw_hash, raw_uri)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    feature_sql = (
        "INSERT INTO feature_value (entity_id, as_of, name, version, value, features_hash,"
        " source_hash, computed_at) VALUES (?,?,?,?,?,?,?,?)"
    )
    prediction_sql = (
        "INSERT INTO prediction (id, thesis_id, target, horizon, probability, quantiles,"
        " model_version, features_hash, created_at, as_of, outcome_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
    )
    outcome_sql = (
        "INSERT INTO outcome (id, prediction_id, realized_value, realized_at, source, score)"
        " VALUES (?,?,?,?,?,?)"
    )

    feature_rows = max(rows // 10, 1)
    settled_rows = max(rows // 100, 1)

    with store.connection:
        store.connection.executemany(observation_sql, _observation_rows(rows, seed, entities, moment))
        store.connection.executemany(feature_sql, _feature_rows(feature_rows, seed, entities, moment))
        predictions, outcomes = _settled_rows(settled_rows, seed, entities, moment)
        store.connection.executemany(prediction_sql, predictions)
        store.connection.executemany(outcome_sql, outcomes)

    store.connection.execute("PRAGMA synchronous = NORMAL")
    return {
        "observation": rows,
        "feature_value": feature_rows,
        "prediction": settled_rows,
        "outcome": settled_rows,
    }


def fixture_checksums(store: JanusStore) -> dict[str, str]:
    """One digest per table over the sorted primary keys (fixture identity)."""

    return {table: _checksum(store, sql) for table, sql in CHECKSUMS.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "build" / "bench-fixture.db"))
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--entities", type=int, default=DEFAULT_ENTITIES)
    parser.add_argument("--as-of", default=DEFAULT_AS_OF)
    parser.add_argument(
        "--checksums",
        action="store_true",
        help="print per-table digests over sorted primary keys (fixture identity)",
    )
    args = parser.parse_args(argv)

    as_of = datetime.fromisoformat(args.as_of)
    counts = build_fixture(
        args.out, rows=args.rows, seed=args.seed, entities=args.entities, as_of=as_of
    )
    store = JanusStore(args.out)
    summary = " ".join(f"{table}={count}" for table, count in counts.items())
    print(f"fixture {args.out} as_of={args.as_of} seed={args.seed} {summary}")
    if args.checksums:
        for table, digest in fixture_checksums(store).items():
            print(f"checksum {table} sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
