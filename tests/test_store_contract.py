"""The store contract, run once per backend (#873).

Every contract test below is parameterized by the ``backend`` fixture: one
fresh SQLite store and one fresh PostgreSQL store in an isolated schema. A
PostgreSQL DSN that is not configured skips the PostgreSQL half with a named
reason; the meta tests assert that the skip is visible and that both backends
collect the same number of contract cases.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import POSTGRES_SKIP_REASON
from janus.memory.models import (
    Observation,
    ObservationKind,
    Thesis,
    ThesisStatus,
    as_of_stamp,
)
from janus.memory.retention import RetentionPolicy, RetentionRule, apply_retention
from janus.memory.snapshot_archive import export_snapshot, verify_snapshot
from janus.memory.store import JanusStore

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

OBSERVATION_SQL = (
    "SELECT id, entity_id, kind, source, published_at, observed_at, valid_from, "
    "valid_to, value, unit, confidence, raw_hash, raw_uri, snapshot_id "
    "FROM observation WHERE entity_id = ? AND published_at <= ? "
    "AND (valid_from IS NULL OR valid_from <= ?) "
    "AND (valid_to IS NULL OR valid_to > ?) "
    "ORDER BY published_at ASC, id ASC"
)


def _observation(
    obs_id: str,
    *,
    entity_id: str = "ACME",
    kind: ObservationKind = ObservationKind.price,
    source: str = "fred",
    published_at: datetime = T0,
    observed_at: datetime | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    value: dict | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=kind,
        source=source,
        published_at=published_at,
        observed_at=observed_at or published_at,
        valid_from=valid_from,
        valid_to=valid_to,
        value=value if value is not None else {"close": 100.0},
        unit="USD",
        confidence=0.9,
        raw_hash=f"hash-{obs_id}",
        raw_uri=f"https://example.test/{obs_id}",
        snapshot_id="snap-a",
    )


def _as_of_fixture() -> list[Observation]:
    return [
        _observation(
            "obs-1",
            kind=ObservationKind.price,
            source="fred",
            published_at=T0,
            observed_at=T0 + timedelta(hours=2),
            valid_from=T0,
            valid_to=T0 + timedelta(days=10),
            value={"close": 101.25},
        ),
        _observation(
            "obs-2",
            kind=ObservationKind.news,
            source="gdelt",
            published_at=T0 + timedelta(days=1),
            observed_at=T0 + timedelta(days=1, hours=1),
            valid_to=T0 + timedelta(days=5),
            value={"headline": "acme; beats"},
        ),
        _observation(
            "obs-3",
            kind=ObservationKind.price,
            source="fred",
            published_at=T0 + timedelta(days=2),
            observed_at=T0 + timedelta(days=2),
            valid_from=T0 + timedelta(days=3),
            value={"close": 103.0},
        ),
        _observation(
            "obs-4",
            entity_id="BETA",
            kind=ObservationKind.price,
            source="fred",
            published_at=T0,
            observed_at=T0,
            value={"close": 7.5},
        ),
    ]


def test_observation_round_trip(backend: JanusStore) -> None:
    observation = _observation(
        "obs-roundtrip",
        kind=ObservationKind.fundamental,
        published_at=T0,
        observed_at=T0 + timedelta(minutes=5),
        valid_from=T0,
        valid_to=T0 + timedelta(days=30),
        value={"revenue": 1234.5, "tags": ["a", "b"]},
    )

    backend.insert_observation(observation)

    assert backend.get_observation(observation.id) == observation
    backend.insert_observations(
        [
            _observation("obs-batch-1", published_at=T0 + timedelta(days=1)),
            _observation("obs-batch-2", published_at=T0 + timedelta(days=2)),
        ]
    )
    assert backend.get_observation("obs-batch-1") is not None
    assert backend.get_observation("obs-batch-2") is not None


def test_thesis_and_lifecycle(backend: JanusStore) -> None:
    thesis = Thesis(
        id="thesis-1",
        entity_id="ACME",
        persona_id="persona-1",
        horizon="1y",
        statement="margins recover",
        assumptions=["costs flat"],
        catalysts=["new product"],
        risks=["demand weak"],
        falsifiers=["gross margin below 20%"],
        status=ThesisStatus.active,
        created_at=T0,
        as_of=T0,
    )
    backend.insert_thesis(thesis)

    assert backend.get_thesis(thesis.id) == thesis
    backend.update_thesis_status(thesis.id, ThesisStatus.weakened)
    updated = backend.get_thesis(thesis.id)
    assert updated is not None
    assert updated.status is ThesisStatus.weakened
    assert [item.id for item in backend.list_theses(status=ThesisStatus.weakened)] == [
        "thesis-1"
    ]
    assert [item.id for item in backend.list_theses(as_of=T0 + timedelta(days=1))] == [
        "thesis-1"
    ]


def test_as_of_query(backend: JanusStore) -> None:
    backend.insert_observations(_as_of_fixture())
    cut = T0 + timedelta(days=2, hours=12)

    rows = backend.query_observations_as_of("ACME", cut)
    assert [row.id for row in rows] == ["obs-1", "obs-2"]
    assert backend.count_observations_as_of("ACME", cut) == 2
    assert [row.id for row in backend.query_observations_as_of("ACME", cut, limit=1)] == [
        "obs-1"
    ]
    assert [
        row.id
        for row in backend.query_observations_as_of("ACME", cut, limit=1, offset=1)
    ] == ["obs-2"]
    assert [
        row.id for row in backend.query_observations_as_of("ACME", cut, offset=1)
    ] == ["obs-2"]
    assert backend.entities_with_observations_as_of(cut) == ["ACME", "BETA"]
    assert [
        row.id for row in backend.search_observations("ACME", "beats", cut)
    ] == ["obs-2"]
    later = backend.query_observations_as_of("ACME", T0 + timedelta(days=4))
    assert [row.id for row in later] == ["obs-1", "obs-2", "obs-3"]
    observed = backend.query_observations_as_of(
        "ACME", T0 + timedelta(hours=3), mode="observed"
    )
    assert [row.id for row in observed] == ["obs-1"]


def test_retention_and_backup_pass(backend: JanusStore, tmp_path: Path) -> None:
    backend.insert_observations(
        [
            _observation(
                "obs-expired",
                source="gdelt",
                published_at=T0 - timedelta(days=40),
            ),
            _observation("obs-kept", source="fred", published_at=T0),
        ]
    )

    result = apply_retention(
        backend,
        as_of=T0,
        policy=RetentionPolicy(
            rules=(RetentionRule(source="gdelt", max_age_days=30),)
        ),
    )

    assert result.deleted == 1
    assert result.deleted_ids == ("obs-expired",)
    assert backend.get_observation("obs-expired") is None
    assert backend.get_observation("obs-kept") is not None

    target = tmp_path / "backup-snapshot"
    manifest = export_snapshot(backend, target, as_of=T0, parquet=False)
    assert manifest["counts"] == {"observations": 1, "features": 0}
    verification = verify_snapshot(target)
    assert verification.ok is True
    assert verification.errors == ()
    assert verification.snapshot_hash == manifest["snapshot_hash"]


def test_as_of_rows_are_equal_across_backends(
    tmp_path: Path, postgres_dsn: str
) -> None:
    fixtures = _as_of_fixture()
    cut = T0 + timedelta(days=2, hours=12)
    stamp = as_of_stamp(cut)
    params = ["ACME", stamp, stamp, stamp]

    sqlite_store = JanusStore(str(tmp_path / "rows.db"))
    postgres_store = JanusStore(postgres_dsn)
    try:
        for store in (sqlite_store, postgres_store):
            store.insert_observations(fixtures)

        sqlite_rows = [
            tuple(row)
            for row in sqlite_store.connection.execute(
                OBSERVATION_SQL, params
            ).fetchall()
        ]
        postgres_rows = [
            tuple(row)
            for row in postgres_store.connection.execute(
                OBSERVATION_SQL, params
            ).fetchall()
        ]
        assert len(sqlite_rows) == len(postgres_rows) == 2
        for index, (sqlite_row, postgres_row) in enumerate(
            zip(sqlite_rows, postgres_rows)
        ):
            assert len(sqlite_row) == len(postgres_row) == 14, f"row {index}"
            assert sqlite_row == postgres_row, f"row {index} differs"

        sqlite_models = [
            item.model_dump(mode="json")
            for item in sqlite_store.query_observations_as_of("ACME", cut)
        ]
        postgres_models = [
            item.model_dump(mode="json")
            for item in postgres_store.query_observations_as_of("ACME", cut)
        ]
        assert len(sqlite_models) == len(postgres_models) == 2
        for index, (sqlite_item, postgres_item) in enumerate(
            zip(sqlite_models, postgres_models)
        ):
            assert sqlite_item == postgres_item, f"model row {index} differs"
    finally:
        sqlite_store.close()
        postgres_store.close()


def _run_pytest(args: list[str], *, dsn: str | None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if dsn is None:
        env.pop("JANUS_TEST_PG_DSN", None)
    else:
        env["JANUS_TEST_PG_DSN"] = dsn
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=-m 'not benchmark'",
            *args,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )


def test_unset_dsn_skips_with_a_named_reason() -> None:
    completed = _run_pytest(
        [
            "-q",
            "-rs",
            "tests/test_store_contract.py::test_observation_round_trip",
        ],
        dsn=None,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "skipped" in completed.stdout
    assert POSTGRES_SKIP_REASON in completed.stdout


def test_collected_cases_match_per_backend() -> None:
    completed = _run_pytest(
        ["--collect-only", "-q", "tests/test_store_contract.py"],
        dsn=None,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    ids = [
        line.strip()
        for line in completed.stdout.splitlines()
        if "tests/test_store_contract.py::" in line
    ]
    sqlite_ids = [item for item in ids if item.endswith("[sqlite]")]
    postgres_ids = [item for item in ids if item.endswith("[postgres]")]
    assert sqlite_ids, completed.stdout
    assert len(sqlite_ids) == len(postgres_ids), (
        f"sqlite collected {len(sqlite_ids)} cases, postgres {len(postgres_ids)}"
    )
    sqlite_names = {item[: -len("[sqlite]")] for item in sqlite_ids}
    postgres_names = {item[: -len("[postgres]")] for item in postgres_ids}
    assert sqlite_names == postgres_names
