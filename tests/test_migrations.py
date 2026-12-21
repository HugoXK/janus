from __future__ import annotations

import sqlite3

import pytest

from janus.memory.migrations import (
    LATEST_VERSION,
    MIGRATIONS,
    apply_migrations,
    current_version,
    ensure_migrations_table,
)
from janus.memory.store import JanusStore


def _tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def test_fresh_store_has_the_current_schema() -> None:
    store = JanusStore(":memory:")
    assert store.schema_version == LATEST_VERSION
    assert "schema_migrations" in _tables(store._conn)
    assert "observation" in _tables(store._conn)
    assert "entity" in _tables(store._conn)
    assert "entity_alias" in _tables(store._conn)
    assert "feature_value" in _tables(store._conn)
    assert "ingestion_run" in _tables(store._conn)
    assert "ingestion_dead_letter" in _tables(store._conn)
    assert "security" in _tables(store._conn)
    assert "universe_membership" in _tables(store._conn)
    assert "corporate_action" in _tables(store._conn)
    assert "source_span" in _tables(store._conn)
    assert "audit_entry" in _tables(store._conn)
    assert "audit_meta" in _tables(store._conn)
    assert "audit_event" in _tables(store._conn)
    assert "mcp_approval" in _tables(store._conn)
    assert "mcp_audit" in _tables(store._conn)
    assert "mcp_audit_meta" in _tables(store._conn)
    assert "mcp_audit_prune_guard" in _tables(store._conn)
    assert "encryption_key" in _tables(store._conn)
    assert "encryption_rotation" in _tables(store._conn)
    assert "key_id" in _columns(store._conn, "thesis")
    assert "key_id" in _columns(store._conn, "prediction")
    assert "key_id" in _columns(store._conn, "outcome")
    assert "share_request" in _tables(store._conn)
    assert "share_audit" in _tables(store._conn)
    assert "share_nonce" in _tables(store._conn)
    assert _columns(store._conn, "share_nonce") == {"nonce", "request_id", "accepted_at"}
    assert "transcript" in _tables(store._conn)
    assert "transcript_turn" in _tables(store._conn)
    assert "consensus_point" in _tables(store._conn)
    assert "portfolio_account" in _tables(store._conn)
    assert "portfolio_event" in _tables(store._conn)
    assert "watchlists" in _tables(store._conn)
    assert "alert_state" in _tables(store._conn)
    assert "threads" in _tables(store._conn)
    assert "comments" in _tables(store._conn)
    assert "feature_catalog" in _tables(store._conn)
    assert "fx_rate" in _tables(store._conn)
    assert "feature_promotion" in _tables(store._conn)
    assert "seq" in _columns(store._conn, "portfolio_event")
    assert "digest" in _columns(store._conn, "portfolio_event")
    assert "snapshot_id" in _columns(store._conn, "observation")


def test_migrations_are_idempotent() -> None:
    connection = sqlite3.connect(":memory:")
    assert apply_migrations(connection) == [
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25
    ]
    assert apply_migrations(connection) == []
    assert current_version(connection) == LATEST_VERSION


def test_dry_run_does_not_write() -> None:
    connection = sqlite3.connect(":memory:")
    assert apply_migrations(connection, dry_run=True) == [
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25
    ]
    assert current_version(connection) == 0
    assert "observation" not in _tables(connection)
    assert "schema_migrations" not in _tables(connection)
    assert "portfolio_event" not in _tables(connection)


def test_applied_versions_are_recorded() -> None:
    connection = sqlite3.connect(":memory:")
    apply_migrations(connection)
    rows = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [
        (1, "initial"),
        (2, "observation_snapshot"),
        (3, "entity_graph"),
        (4, "feature_store"),
        (5, "ingestion"),
        (6, "security_master"),
        (7, "corporate_actions"),
        (8, "source_spans"),
        (9, "audit_chain"),
        (10, "mcp_scoped_auth"),
        (11, "encryption_at_rest"),
        (12, "sharing"),
        (13, "transcripts"),
        (14, "consensus"),
        (15, "audit_chain_version"),
        (16, "audit_event_key"),
        (17, "portfolio"),
        (18, "watchlists_and_threads"),
        (19, "calibration_versions"),
        (20, "feature_catalog"),
        (21, "share_nonce"),
        (22, "mcp_audit_retention"),
        (23, "performance_indexes"),
        (24, "fx_rates"),
        (25, "feature_promotion"),
    ]


def test_version_16_upgrades_to_latest_without_touching_existing_rows() -> None:
    connection = sqlite3.connect(":memory:")
    ensure_migrations_table(connection)
    for migration in MIGRATIONS[:16]:
        connection.executescript(migration.sql)
        connection.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.name, "2026-01-01T00:00:00+00:00"),
        )
    connection.execute(
        "INSERT INTO prediction (id, thesis_id, target, horizon, model_version,"
        " features_hash, created_at, as_of) VALUES ('p1', 't1', 'T', '1d', 'v1',"
        " 'f1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    connection.commit()
    assert current_version(connection) == 16

    assert apply_migrations(connection) == [17, 18, 19, 20, 21, 22, 23, 24, 25]
    assert current_version(connection) == 25
    rows = connection.execute("SELECT id, target FROM prediction").fetchall()
    assert rows == [("p1", "T")]


def test_version_21_upgrades_to_latest_preserving_audit_rows_and_replacing_the_delete_trigger() -> None:
    connection = sqlite3.connect(":memory:")
    ensure_migrations_table(connection)
    for migration in MIGRATIONS[:21]:
        connection.executescript(migration.sql)
        connection.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.name, "2026-01-01T00:00:00+00:00"),
        )
    for seq in (1, 2, 3):
        connection.execute(
            "INSERT INTO mcp_audit (seq, recorded_at, caller_id, tool, decision)"
            " VALUES (?, '2026-01-01T00:00:00+00:00', 'reader', 'janus_thesis_list',"
            " 'allowed')",
            (seq,),
        )
    connection.commit()
    assert current_version(connection) == 21

    # The v10 trigger refuses a delete before the migration, too.
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        connection.execute("DELETE FROM mcp_audit")

    assert apply_migrations(connection) == [22, 23, 24, 25]
    assert current_version(connection) == 25
    assert connection.execute("SELECT COUNT(*) FROM mcp_audit").fetchone()[0] == 3
    assert connection.execute(
        "SELECT value FROM mcp_audit_meta WHERE key = 'pruned_total'"
    ).fetchone()[0] == "0"

    # Replaced trigger: a bare delete still raises; an update still raises.
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        connection.execute("DELETE FROM mcp_audit")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        connection.execute("UPDATE mcp_audit SET decision = 'allowed'")


def test_portfolio_event_is_append_only_and_indexed() -> None:
    connection = sqlite3.connect(":memory:")
    apply_migrations(connection)
    connection.execute(
        "INSERT INTO portfolio_event (event_id, account_id, seq, kind, as_of,"
        " payload, digest) VALUES ('e1', 'acct', 1, 'open',"
        " '2026-01-01T00:00:00+00:00', '{}', 'd1')"
    )
    connection.commit()

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE portfolio_event SET payload = '{}' WHERE event_id = 'e1'")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM portfolio_event WHERE event_id = 'e1'")

    indexes = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    assert "idx_portfolio_event_as_of" in indexes
