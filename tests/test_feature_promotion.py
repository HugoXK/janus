"""Store-level tests for the append-only feature promotion ledger (#929)."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.analysis.drift import DriftDataError, load_policy
from janus.analysis.feature_catalog import CatalogError, FeatureCatalog
from janus.analysis.feature_promotion import (
    FeaturePromotion,
    PromotionConflict,
    PromotionError,
    record_hash,
)
from janus.analysis.feature_store import FeatureStore
from janus.memory.migrations import LATEST_VERSION, MIGRATIONS
from janus.memory.store import JanusStore

FIXTURES = Path(__file__).parent / "fixtures" / "drift"
ROWS = FIXTURES / "rows.csv"
POLICY = FIXTURES / "policy.json"
POLICY_OBJ, POLICY_SHA = load_policy(POLICY)
AS_OF = "2026-02-10T00:00:00Z"
AS_OF_STORED = "2026-02-10T00:00:00+00:00"
AS_OF_LATE = "2026-02-10T01:00:00Z"
AS_OF_LATE_STORED = "2026-02-10T01:00:00+00:00"
AS_OF_EARLY = "2026-02-08T00:00:00Z"
CLOCK = datetime(2026, 2, 10, tzinfo=timezone.utc)
RECORDED = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _stamp(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _rows() -> list[dict[str, str]]:
    with ROWS.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _seed(
    tmp_path: Path,
    features: tuple[str, ...] = ("atr_14_pct",),
    *,
    deprecated_at: datetime | None = None,
    materialize: bool = True,
    row_filter=None,
    source_feature: str = "atr_14_pct",
) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = str(tmp_path / "janus.db")
    store = JanusStore(db)
    catalog = FeatureCatalog(store)
    rows = [
        row
        for row in _rows()
        if row["feature"] == source_feature
        and (row_filter is None or row_filter(row))
    ]
    for feature in features:
        catalog.record(
            feature,
            "v1",
            description="promotion test feature",
            owner="quant-research",
            lineage=[{"source": "fixture"}],
            freshness_slo_seconds=86400,
            recorded_at=RECORDED,
            deprecated_at=deprecated_at,
        )
    if not materialize:
        return db
    feature_store = FeatureStore(store)
    for row in rows:
        feature_store.materialize(
            row["entity_id"],
            _stamp(row["as_of"]),
            {feature: float(row["value"]) for feature in features},
            version="v1",
        )
    return db


def _count(db: str) -> int:
    store = JanusStore(db)
    with store.locked():
        return store.connection.execute(
            "SELECT COUNT(*) FROM feature_promotion"
        ).fetchone()[0]


def _evaluate(
    promo: FeaturePromotion,
    feature: str = "atr_14_pct",
    *,
    as_of: datetime = CLOCK,
    policy=POLICY_OBJ,
    policy_path: str = str(POLICY),
    policy_sha256: str = POLICY_SHA,
):
    return promo.evaluate(
        feature,
        "v1",
        policy,
        as_of=as_of,
        policy_path=policy_path,
        policy_sha256=policy_sha256,
    )


def test_migration_25_creates_feature_promotion_columns_and_records_it(
    tmp_path: Path,
) -> None:
    assert LATEST_VERSION >= 25
    assert any(
        migration.version == 25 and migration.name == "feature_promotion"
        for migration in MIGRATIONS
    )
    store = JanusStore(str(tmp_path / "janus.db"))
    assert store.schema_version == LATEST_VERSION
    columns = [
        row["name"]
        for row in store.connection.execute("PRAGMA table_info(feature_promotion)")
    ]
    assert columns == [
        "id",
        "feature",
        "version",
        "decision",
        "as_of",
        "policy_path",
        "policy_sha256",
        "drift_hash",
        "recorded_at",
        "record_hash",
    ]
    recorded = store.connection.execute(
        "SELECT version, name FROM schema_migrations WHERE version = 25"
    ).fetchall()
    assert [(row[0], row[1]) for row in recorded] == [(25, "feature_promotion")]


def test_feature_promotion_is_append_only_and_unique(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    store = JanusStore(db)
    connection = store.connection
    with store.locked():
        with connection:
            connection.execute(
                "INSERT INTO feature_promotion (feature, version, decision, as_of, "
                "policy_path, policy_sha256, drift_hash, recorded_at, record_hash) "
                "VALUES ('atr_14_pct', 'v1', 'promoted', ?, 'p', 'x', 'y', 'z', 'r')",
                (AS_OF,),
            )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        connection.execute("UPDATE feature_promotion SET decision = 'blocked'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        connection.execute("DELETE FROM feature_promotion")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO feature_promotion (feature, version, decision, as_of, "
            "policy_path, policy_sha256, drift_hash, recorded_at, record_hash) "
            "VALUES ('atr_14_pct', 'v1', 'promoted', ?, 'p', 'x', 'y', 'z', 'r')",
            (AS_OF,),
        )
    assert _count(db) == 1


def test_evaluate_passes_dry_run_over_cut_visible_rows(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    verdict = _evaluate(promo)
    assert verdict.decision == "would_promote"
    assert verdict.breached is False
    assert verdict.report.as_of == CLOCK
    assert len(verdict.drift_hash) == 64
    assert _count(db) == 0


def test_breach_blocks_and_record_refuses_the_verdict(tmp_path: Path) -> None:
    db = _seed(tmp_path, ("rsi_14",), source_feature="rsi_14")
    promo = FeaturePromotion(JanusStore(db))
    verdict = _evaluate(promo, "rsi_14")
    assert verdict.breached is True
    assert verdict.decision == "blocked"
    with pytest.raises(PromotionError):
        promo.record(verdict)
    assert _count(db) == 0


def test_record_writes_one_row_with_a_recomputable_canonical_hash(
    tmp_path: Path,
) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    record = promo.record(_evaluate(promo))
    assert isinstance(record["id"], int)
    assert record["decision"] == "promoted"
    assert record["as_of"] == AS_OF_STORED
    assert record["policy_sha256"] == POLICY_SHA
    assert record["recorded_at"].endswith("+00:00")
    hashed = {
        key: record[key] for key in record if key != "record_hash"
    }
    expected = hashlib.sha256(
        json.dumps(hashed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert record["record_hash"] == expected
    assert record_hash(record) == expected
    assert _count(db) == 1


def test_repeat_record_is_idempotent(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    verdict = _evaluate(promo)
    first = promo.record(verdict, recorded_at=RECORDED)
    second = promo.record(
        verdict, recorded_at=datetime(2026, 2, 10, tzinfo=timezone.utc)
    )
    assert second == first
    assert _count(db) == 1


def test_subsecond_as_of_is_stored_full_precision_and_distinct(
    tmp_path: Path,
) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    first_clock = CLOCK.replace(microsecond=100000)
    second_clock = CLOCK.replace(microsecond=900000)
    first_verdict = _evaluate(promo, as_of=first_clock)
    second_verdict = _evaluate(promo, as_of=second_clock)
    assert first_verdict.as_of == first_clock
    assert second_verdict.as_of == second_clock

    first = promo.record(first_verdict)
    second = promo.record(second_verdict)
    assert first["as_of"] == "2026-02-10T00:00:00.100000+00:00"
    assert second["as_of"] == "2026-02-10T00:00:00.900000+00:00"
    assert [row["as_of"] for row in promo.list_promotions()] == [
        first["as_of"],
        second["as_of"],
    ]
    for row in (first, second):
        hashed = {key: row[key] for key in row if key != "record_hash"}
        expected = hashlib.sha256(
            json.dumps(hashed, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        assert row["record_hash"] == expected


def test_record_joins_caller_held_transaction(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    store = JanusStore(db)
    promo = FeaturePromotion(store)
    verdict = _evaluate(promo)
    connection = store.connection
    with store.locked():
        connection.execute("BEGIN IMMEDIATE")
        recorded = promo.record(verdict, recorded_at=RECORDED)
        assert recorded["as_of"] == AS_OF_STORED
        assert connection.in_transaction is True
        connection.rollback()
    assert connection.in_transaction is False
    assert _count(db) == 0


def test_same_key_with_different_policy_or_drift_conflicts_without_writing(
    tmp_path: Path,
) -> None:
    db = _seed(tmp_path)
    store = JanusStore(db)
    promo = FeaturePromotion(store)
    stored = promo.record(_evaluate(promo))

    changed = json.loads(POLICY.read_text(encoding="utf-8"))
    changed["psi_max"] = 0.25
    policy_path = tmp_path / "policy-changed.json"
    policy_path.write_text(json.dumps(changed), encoding="utf-8")
    changed_policy, changed_sha = load_policy(policy_path)
    changed_verdict = _evaluate(
        promo,
        policy=changed_policy,
        policy_path=str(policy_path),
        policy_sha256=changed_sha,
    )
    with pytest.raises(PromotionConflict):
        promo.record(changed_verdict)
    assert _count(db) == 1

    FeatureStore(store).materialize(
        "E01",
        datetime(2026, 1, 10, tzinfo=timezone.utc),
        {"atr_14_pct": 999.0},
        version="v1",
        allow_revision=True,
    )
    drift_verdict = _evaluate(FeaturePromotion(store))
    with pytest.raises(PromotionConflict):
        FeaturePromotion(store).record(drift_verdict)
    rows = store.connection.execute("SELECT * FROM feature_promotion").fetchall()
    assert len(rows) == 1
    assert rows[0]["record_hash"] == stored["record_hash"]
    assert rows[0]["policy_sha256"] == stored["policy_sha256"]
    assert rows[0]["drift_hash"] == stored["drift_hash"]


def test_catalog_refusals_and_missing_rows_are_domain_errors(
    tmp_path: Path,
) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    for feature, version in (("ghost", "v1"), ("atr_14_pct", "v9")):
        with pytest.raises(CatalogError):
            promo.evaluate(feature, version, POLICY_OBJ, as_of=CLOCK)
    deprecated_db = _seed(
        tmp_path / "deprecated",
        deprecated_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    with pytest.raises(CatalogError, match="deprecated"):
        _evaluate(FeaturePromotion(JanusStore(deprecated_db)))
    no_rows_db = _seed(tmp_path / "no-rows", materialize=False)
    with pytest.raises(DriftDataError):
        _evaluate(FeaturePromotion(JanusStore(no_rows_db)))


def test_naive_as_of_is_refused(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    with pytest.raises(PromotionError):
        _evaluate(promo, as_of=datetime(2026, 2, 10))


@pytest.mark.parametrize(
    "bad_value",
    ['"oops"', "true", "null", '{"a": 1}', "NaN", "1e999", "1" + "0" * 400],
)
def test_non_numeric_or_non_finite_values_raise_drift_data_error(
    tmp_path: Path, bad_value: str
) -> None:
    db = _seed(tmp_path)
    store = JanusStore(db)
    with store.locked():
        with store.connection:
            store.connection.execute(
                "UPDATE feature_value SET value = ? WHERE name = 'atr_14_pct' "
                "AND entity_id = 'E01'",
                (bad_value,),
            )
    with pytest.raises(DriftDataError):
        _evaluate(FeaturePromotion(store))


def test_insufficient_samples_and_post_cut_rows_are_refused(
    tmp_path: Path,
) -> None:
    baseline_only = _seed(
        tmp_path / "baseline-only",
        row_filter=lambda row: row["as_of"] == "2026-01-10T00:00:00Z",
    )
    with pytest.raises(DriftDataError, match="insufficient"):
        _evaluate(FeaturePromotion(JanusStore(baseline_only)))
    full = _seed(tmp_path / "cut")
    with pytest.raises(DriftDataError, match="insufficient"):
        _evaluate(FeaturePromotion(JanusStore(full)), as_of=_stamp(AS_OF_EARLY))


def test_list_promotions_is_sorted_and_filterable(tmp_path: Path) -> None:
    db = _seed(tmp_path, ("atr_14_pct", "beta"))
    promo = FeaturePromotion(JanusStore(db))
    for feature, as_of in (
        ("beta", AS_OF),
        ("atr_14_pct", AS_OF_LATE),
        ("atr_14_pct", AS_OF),
    ):
        promo.record(_evaluate(promo, feature, as_of=_stamp(as_of)))
    rows = promo.list_promotions()
    assert [(row["as_of"], row["feature"], row["version"]) for row in rows] == [
        (AS_OF_STORED, "atr_14_pct", "v1"),
        (AS_OF_STORED, "beta", "v1"),
        (AS_OF_LATE_STORED, "atr_14_pct", "v1"),
    ]
    assert all(row["decision"] == "promoted" for row in rows)
    assert [row["feature"] for row in promo.list_promotions(feature="beta")] == [
        "beta"
    ]
