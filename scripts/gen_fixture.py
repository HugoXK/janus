#!/usr/bin/env python3
"""Generate a seeded, deterministic benchmark fixture (#56, JAN-091).

The fixture is never committed: callers pass ``--out`` and the file is written
there (``--out -`` would be meaningless for a SQLite database, so a path is
required). The same seed and row count produce the same checksum over the
sorted primary keys, so a benchmark run can name the exact data it measured.

Rows are generated arithmetically rather than with ``random``: the values are a
function of ``(seed, index)`` only, which makes the checksum reproducible across
Python versions and machines without pinning a PRNG stream.

Usage::

    uv run python scripts/gen_fixture.py --out /tmp/janus-bench.db --rows 10000000
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "core") not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(ROOT / "core"))

from janus.memory.store import JanusStore  # noqa: E402

DEFAULT_ROWS = 10_000_000
DEFAULT_SEED = 17
DEFAULT_ENTITIES = 64
BASE_AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)
BATCH = 50_000


def _observation_rows(rows: int, seed: int, entities: int) -> Iterator[tuple[object, ...]]:
    """One deterministic row per index; ids sort with their index."""

    base = BASE_AS_OF - timedelta(days=row_days(rows))
    for index in range(rows):
        entity = f"E{index % entities:03d}"
        published = base + timedelta(seconds=index + (seed % 1000))
        stamp = published.isoformat()
        value = json.dumps(
            {"price": round(10.0 + ((index + seed) % 10_000) / 100.0, 2)},
            sort_keys=True,
        )
        yield (
            f"obs-{index:010d}",
            entity,
            "price",
            f"fixture:{seed}",
            stamp,
            stamp,
            None,
            None,
            value,
            "USD",
            0.9,
            f"raw-{index:010d}",
            None,
        )


def row_days(rows: int) -> int:
    """Days covered by *rows* seconds, at least one."""

    return max(1, rows // 86400)


def _feature_rows(rows: int, seed: int, entities: int) -> Iterator[tuple[object, ...]]:
    """A features read every ~100 observations per entity."""

    days = row_days(rows)
    step_days = max(1, days // 100)
    for entity_index in range(entities):
        entity = f"E{entity_index:03d}"
        for day in range(0, days + 1, step_days):
            as_of = (BASE_AS_OF - timedelta(days=day)).isoformat()
            for name, value in (
                ("rsi_14", 50.0 + entity_index),
                ("trend", 0.1),
                ("breadth", 0.6),
            ):
                yield (
                    entity,
                    as_of,
                    name,
                    "v1",
                    json.dumps(value),
                    f"features-{entity}-{as_of}-{seed}",
                    "",
                    as_of,
                )


def _calibration_rows(rows: int, seed: int) -> Iterator[tuple[object, ...]]:
    """One appended calibration version per covered day."""

    days = row_days(rows)
    for day in range(days + 1):
        as_of = (BASE_AS_OF - timedelta(days=day)).isoformat()
        digest = hashlib.sha256(f"calibration-{seed}-{day}".encode()).hexdigest()
        yield (
            digest,
            as_of,
            (BASE_AS_OF - timedelta(days=day + 30)).isoformat(),
            30,
            30,
            "[]",
            30.0,
            10.0,
            10.0,
            1.0,
            0.1,
            as_of,
        )


def checksum(connection: sqlite3.Connection) -> str:
    """sha256 over the sorted primary keys of the three benchmarked tables."""

    digest = hashlib.sha256()
    queries = {
        "observation": "SELECT id FROM observation ORDER BY id",
        "feature_value": "SELECT entity_id || '|' || as_of || '|' || name || '|' || version "
        "FROM feature_value ORDER BY 1",
        "calibration_version": "SELECT digest FROM calibration_version ORDER BY digest",
    }
    for label, sql in queries.items():
        digest.update(label.encode())
        for (key,) in connection.execute(sql):
            digest.update(str(key).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def generate(
    out: Path | str,
    rows: int = DEFAULT_ROWS,
    seed: int = DEFAULT_SEED,
    entities: int = DEFAULT_ENTITIES,
) -> str:
    """Build the fixture at *out* and return its primary-key checksum."""

    if rows <= 0:
        raise ValueError("rows must be positive")
    if entities <= 0:
        raise ValueError("entities must be positive")
    path = Path(out)
    if path.exists():
        path.unlink()
    store = JanusStore(str(path))
    try:
        connection = store.connection
        _insert_batched(
            connection,
            "INSERT INTO observation (id, entity_id, kind, source, published_at,"
            " observed_at, valid_from, valid_to, value, unit, confidence, raw_hash,"
            " raw_uri) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _observation_rows(rows, seed, entities),
        )
        _insert_batched(
            connection,
            "INSERT INTO feature_value (entity_id, as_of, name, version, value,"
            " features_hash, source_hash, computed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            _feature_rows(rows, seed, entities),
        )
        _insert_batched(
            connection,
            "INSERT INTO calibration_version (digest, as_of, window_start,"
            " window_days, samples, prediction_ids, half_life_days, min_effective,"
            " effective_samples, a, b, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _calibration_rows(rows, seed),
        )
        connection.commit()
        return checksum(connection)
    finally:
        store.close()


def _insert_batched(
    connection: sqlite3.Connection,
    sql: str,
    rows: Iterable[tuple[object, ...]],
) -> None:
    batch: list[tuple[object, ...]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= BATCH:
            connection.executemany(sql, batch)
            batch.clear()
    if batch:
        connection.executemany(sql, batch)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="SQLite file to write (never committed)")
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--entities", type=int, default=DEFAULT_ENTITIES)
    args = parser.parse_args(argv)

    checksum_value = generate(args.out, args.rows, args.seed, args.entities)
    print(
        f"fixture={args.out} rows={args.rows} seed={args.seed} "
        f"entities={args.entities} as_of={BASE_AS_OF.isoformat()} "
        f"checksum={checksum_value}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
