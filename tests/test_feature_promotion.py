"""Store-level tests for the append-only feature promotion ledger (#929)."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.drift import DriftDataError, load_policy
from janus.analysis.feature_catalog import CatalogError, FeatureCatalog
from janus.analysis.feature_promotion import (
    FeaturePromotion,
    PromotionConflict,
    PromotionError,
    record_hash,
)
from janus.analysis.feature_store import FeatureStore
from janus.cli import app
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
runner = CliRunner()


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


def _promote(*args: str):
    return runner.invoke(app, ["features", "promote", *args])


def _promotions(*args: str):
    return runner.invoke(app, ["features", "promotions", *args])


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


def test_record_refuses_forged_verdict_fields(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    promo = FeaturePromotion(JanusStore(db))
    passed = _evaluate(promo)
    tampered = replace(passed, drift_hash="0" * 64)
    with pytest.raises(PromotionError):
        promo.record(tampered)
    assert _count(db) == 0

    breached_db = _seed(tmp_path / "breached", ("rsi_14",), source_feature="rsi_14")
    breached_promo = FeaturePromotion(JanusStore(breached_db))
    breached = _evaluate(breached_promo, "rsi_14")
    assert breached.report.breached is True
    forged = replace(breached, breached=False, decision="would_promote")
    with pytest.raises(PromotionError):
        breached_promo.record(forged)
    assert _count(breached_db) == 0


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


def test_breach_exits_3_and_apply_writes_nothing(tmp_path: Path) -> None:
    db = _seed(tmp_path / "breach", ("rsi_14",), source_feature="rsi_14")
    result = _promote(
        "--feature",
        "rsi_14",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert result.exit_code == 3, result.output
    assert "promotion blocked — rsi_14 v1" in result.output
    assert "decision: blocked" in result.output
    assert "breached: true" in result.output
    assert _count(db) == 0

    as_json = _promote(
        "--feature",
        "rsi_14",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
        "--json",
    )
    assert as_json.exit_code == 3, as_json.output
    payload = json.loads(as_json.output)
    assert payload["decision"] == "blocked"
    assert payload["breached"] is True
    assert payload["report"]["breached"] is True
    assert _count(db) == 0


def test_pass_dry_run_prints_would_promote_and_writes_nothing(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    result = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "decision: would_promote"
    assert _count(db) == 0

    as_json = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--json",
    )
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload["decision"] == "would_promote"
    assert payload["breached"] is False
    assert _count(db) == 0


def test_apply_writes_one_row_with_recomputable_record_hash(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    result = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload) == {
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
    }
    assert payload["feature"] == "atr_14_pct"
    assert payload["version"] == "v1"
    assert payload["decision"] == "promoted"
    assert payload["as_of"] == AS_OF_STORED
    assert payload["policy_path"] == str(POLICY)
    assert payload["policy_sha256"] == hashlib.sha256(POLICY.read_bytes()).hexdigest()
    assert len(payload["drift_hash"]) == 64
    recorded_at = datetime.fromisoformat(payload["recorded_at"])
    assert recorded_at.tzinfo is not None
    assert recorded_at.utcoffset() == timezone.utc.utcoffset(recorded_at)

    hashed = {key: payload[key] for key in payload if key != "record_hash"}
    expected = hashlib.sha256(
        json.dumps(hashed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert payload["record_hash"] == expected
    assert record_hash(payload) == expected
    assert _count(db) == 1


def test_apply_text_reports_id_and_fields(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    result = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert result.exit_code == 0, result.output
    assert "id: " in result.output
    assert "decision: promoted" in result.output
    assert "record_hash: " in result.output
    assert _count(db) == 1


def test_repeat_apply_is_idempotent(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    args = (
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
        "--json",
    )
    first = _promote(*args)
    second = _promote(*args)
    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert json.loads(first.output) == json.loads(second.output)
    assert _count(db) == 1


def test_cli_same_key_with_different_policy_or_drift_conflicts_without_writing(
    tmp_path: Path,
) -> None:
    db = _seed(tmp_path)
    args = (
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
        "--json",
    )
    first = _promote(*args)
    assert first.exit_code == 0, first.output
    stored = json.loads(first.output)

    changed_policy = json.loads(POLICY.read_text(encoding="utf-8"))
    changed_policy["psi_max"] = 0.25
    policy_path = tmp_path / "policy-changed.json"
    policy_path.write_text(json.dumps(changed_policy), encoding="utf-8")
    conflict = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(policy_path),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert conflict.exit_code == 3, conflict.output
    assert "conflict" in conflict.output
    assert _count(db) == 1

    store = JanusStore(db)
    FeatureStore(store).materialize(
        "E01",
        datetime(2026, 1, 10, tzinfo=timezone.utc),
        {"atr_14_pct": 999.0},
        version="v1",
        allow_revision=True,
    )
    drift_conflict = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert drift_conflict.exit_code == 3, drift_conflict.output
    assert "conflict" in drift_conflict.output
    assert _count(db) == 1
    rows = JanusStore(db).connection.execute(
        "SELECT * FROM feature_promotion"
    ).fetchall()
    assert rows[0]["record_hash"] == stored["record_hash"]
    assert rows[0]["policy_sha256"] == stored["policy_sha256"]
    assert rows[0]["drift_hash"] == stored["drift_hash"]



def test_schema_check_passes() -> None:
    checked = runner.invoke(app, ["schema", "check"])
    assert checked.exit_code == 0, checked.output


def test_unknown_version_deprecated_and_missing_rows_exit_3(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    unknown = _promote(
        "--feature",
        "ghost",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert unknown.exit_code == 3, unknown.output
    unknown_version = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v9",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert unknown_version.exit_code == 3, unknown_version.output
    assert _count(db) == 0

    deprecated_db = _seed(
        tmp_path / "deprecated",
        deprecated_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    deprecated = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        deprecated_db,
        "--apply",
    )
    assert deprecated.exit_code == 3, deprecated.output
    assert "deprecated" in deprecated.output
    assert _count(deprecated_db) == 0

    no_rows_db = _seed(tmp_path / "no-rows", materialize=False)
    no_rows = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        no_rows_db,
        "--apply",
    )
    assert no_rows.exit_code == 3, no_rows.output
    assert _count(no_rows_db) == 0


@pytest.mark.parametrize("bad_value", ['"oops"', "true", "null", '{"a": 1}'])
def test_non_numeric_value_exits_3_and_writes_nothing(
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
    result = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        db,
        "--apply",
    )
    assert result.exit_code == 3, result.output
    assert _count(db) == 0


def test_insufficient_samples_and_post_cut_rows_exit_3(tmp_path: Path) -> None:
    baseline_only = _seed(
        tmp_path / "baseline-only",
        row_filter=lambda row: row["as_of"] == "2026-01-10T00:00:00Z",
    )
    result = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF,
        "--db",
        baseline_only,
        "--apply",
    )
    assert result.exit_code == 3, result.output
    assert "insufficient data" in result.output
    assert _count(baseline_only) == 0

    full = _seed(tmp_path / "cut")
    early = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        AS_OF_EARLY,
        "--db",
        full,
        "--apply",
    )
    assert early.exit_code == 3, early.output
    assert "insufficient data" in early.output
    assert _count(full) == 0


def test_naive_as_of_and_bad_policy_exit_2(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    naive = _promote(
        "--feature",
        "atr_14_pct",
        "--version",
        "v1",
        "--policy",
        str(POLICY),
        "--as-of",
        "2026-02-10T00:00:00",
        "--db",
        db,
        "--apply",
    )
    assert naive.exit_code == 2, naive.output
    assert _count(db) == 0

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    missing_key = json.loads(POLICY.read_text(encoding="utf-8"))
    missing_key.pop("psi_max")
    missing_path = tmp_path / "missing-key.json"
    missing_path.write_text(json.dumps(missing_key), encoding="utf-8")
    for policy in (bad_json, missing_path, tmp_path / "absent.json"):
        result = _promote(
            "--feature",
            "atr_14_pct",
            "--version",
            "v1",
            "--policy",
            str(policy),
            "--as-of",
            AS_OF,
            "--db",
            db,
            "--apply",
        )
        assert result.exit_code == 2, (policy, result.output)
    assert _count(db) == 0


def test_promotions_lists_rows_sorted_and_filters(tmp_path: Path) -> None:
    db = _seed(tmp_path, ("atr_14_pct", "beta"))
    for feature, as_of in (
        ("beta", AS_OF),
        ("atr_14_pct", AS_OF_LATE),
        ("atr_14_pct", AS_OF),
    ):
        applied = _promote(
            "--feature",
            feature,
            "--version",
            "v1",
            "--policy",
            str(POLICY),
            "--as-of",
            as_of,
            "--db",
            db,
            "--apply",
        )
        assert applied.exit_code == 0, applied.output

    listed = _promotions("--db", db, "--json")
    assert listed.exit_code == 0, listed.output
    records = json.loads(listed.output)
    assert [(row["as_of"], row["feature"], row["version"]) for row in records] == [
        (AS_OF_STORED, "atr_14_pct", "v1"),
        (AS_OF_STORED, "beta", "v1"),
        (AS_OF_LATE_STORED, "atr_14_pct", "v1"),
    ]
    assert all(row["decision"] == "promoted" for row in records)

    filtered = _promotions("--feature", "beta", "--db", db, "--json")
    assert filtered.exit_code == 0, filtered.output
    filtered_rows = json.loads(filtered.output)
    assert [row["feature"] for row in filtered_rows] == ["beta"]

    text = _promotions("--db", db)
    assert text.exit_code == 0, text.output
    assert "decision=promoted" in text.output
    assert "atr_14_pct v1" in text.output
    assert "beta v1" in text.output
