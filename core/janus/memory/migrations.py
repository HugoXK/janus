from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

INITIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS observation (
    id            TEXT PRIMARY KEY,
    entity_id     TEXT NOT NULL,
    kind          TEXT NOT NULL,
    source        TEXT NOT NULL,
    published_at  TEXT NOT NULL,
    observed_at   TEXT NOT NULL,
    valid_from    TEXT,
    valid_to      TEXT,
    value         TEXT NOT NULL,
    unit          TEXT,
    confidence    REAL NOT NULL,
    raw_hash      TEXT NOT NULL,
    raw_uri       TEXT
);
CREATE INDEX IF NOT EXISTS idx_observation_entity_published
    ON observation(entity_id, published_at);
CREATE INDEX IF NOT EXISTS idx_observation_kind
    ON observation(kind);

CREATE TABLE IF NOT EXISTS thesis (
    id            TEXT PRIMARY KEY,
    entity_id     TEXT NOT NULL,
    persona_id    TEXT,
    horizon       TEXT NOT NULL,
    statement     TEXT NOT NULL,
    assumptions   TEXT NOT NULL DEFAULT '[]',
    catalysts     TEXT NOT NULL DEFAULT '[]',
    risks         TEXT NOT NULL DEFAULT '[]',
    falsifiers    TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    as_of         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thesis_entity ON thesis(entity_id);
CREATE INDEX IF NOT EXISTS idx_thesis_status ON thesis(status);

CREATE TABLE IF NOT EXISTS prediction (
    id             TEXT PRIMARY KEY,
    thesis_id      TEXT NOT NULL,
    target         TEXT NOT NULL,
    horizon        TEXT NOT NULL,
    probability    REAL,
    quantiles      TEXT NOT NULL DEFAULT '{}',
    model_version  TEXT NOT NULL,
    features_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    as_of          TEXT NOT NULL,
    outcome_id     TEXT
);
CREATE INDEX IF NOT EXISTS idx_prediction_thesis ON prediction(thesis_id);
CREATE INDEX IF NOT EXISTS idx_prediction_open ON prediction(outcome_id);

CREATE TABLE IF NOT EXISTS outcome (
    id              TEXT PRIMARY KEY,
    prediction_id   TEXT NOT NULL,
    realized_value  TEXT NOT NULL,
    realized_at     TEXT NOT NULL,
    source          TEXT NOT NULL,
    score           REAL
);
CREATE INDEX IF NOT EXISTS idx_outcome_prediction ON outcome(prediction_id);

CREATE TABLE IF NOT EXISTS persona (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    profile       TEXT NOT NULL,
    weights       TEXT NOT NULL,
    rules         TEXT NOT NULL DEFAULT '{}',
    version       TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review (
    id             TEXT PRIMARY KEY,
    prediction_id  TEXT NOT NULL,
    attribution    TEXT NOT NULL,
    calibration    REAL,
    lessons        TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_prediction ON review(prediction_id);
"""

MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


MIGRATIONS: list[Migration] = [
    Migration(version=1, name="initial", sql=INITIAL_SCHEMA),
    Migration(
        version=2,
        name="observation_snapshot",
        sql="""
        ALTER TABLE observation ADD COLUMN snapshot_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_observation_entity_observed
            ON observation(entity_id, observed_at);
        CREATE INDEX IF NOT EXISTS idx_observation_snapshot
            ON observation(snapshot_id);
        """,
    ),
    Migration(
        version=3,
        name="entity_graph",
        sql="""
        CREATE TABLE IF NOT EXISTS entity (
            id        TEXT PRIMARY KEY,
            name      TEXT NOT NULL,
            ticker    TEXT,
            cik       TEXT,
            sector    TEXT,
            industry  TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_ticker
            ON entity(ticker) WHERE ticker IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_cik
            ON entity(cik) WHERE cik IS NOT NULL;

        CREATE TABLE IF NOT EXISTS entity_alias (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            alias       TEXT NOT NULL,
            normalized  TEXT NOT NULL UNIQUE,
            entity_id   TEXT NOT NULL,
            source      TEXT NOT NULL,
            FOREIGN KEY(entity_id) REFERENCES entity(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_entity_alias_entity
            ON entity_alias(entity_id);
        """,
    ),
    Migration(
        version=4,
        name="feature_store",
        sql="""
        CREATE TABLE IF NOT EXISTS feature_value (
            entity_id      TEXT NOT NULL,
            as_of          TEXT NOT NULL,
            name           TEXT NOT NULL,
            version        TEXT NOT NULL,
            value          TEXT NOT NULL,
            features_hash  TEXT NOT NULL,
            source_hash    TEXT NOT NULL DEFAULT '',
            computed_at    TEXT NOT NULL,
            PRIMARY KEY (entity_id, as_of, name, version)
        );
        CREATE INDEX IF NOT EXISTS idx_feature_entity_asof
            ON feature_value(entity_id, as_of);
        """,
    ),
    Migration(
        version=5,
        name="ingestion",
        sql="""
        CREATE TABLE IF NOT EXISTS ingestion_run (
            id          TEXT PRIMARY KEY,
            source      TEXT NOT NULL,
            started_at  TEXT NOT NULL,
            finished_at TEXT,
            status      TEXT NOT NULL,
            counts      TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_ingestion_run_source
            ON ingestion_run(source, started_at);

        CREATE TABLE IF NOT EXISTS ingestion_dead_letter (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id      TEXT NOT NULL,
            source      TEXT NOT NULL,
            entity_id   TEXT NOT NULL,
            error       TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            replayed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_dead_letter_source
            ON ingestion_dead_letter(source, replayed_at);
        """,
    ),
    Migration(
        version=6,
        name="security_master",
        sql="""
        CREATE TABLE IF NOT EXISTS security (
            id           TEXT PRIMARY KEY,
            entity_id    TEXT NOT NULL,
            symbol       TEXT NOT NULL,
            exchange     TEXT NOT NULL DEFAULT '',
            currency     TEXT NOT NULL DEFAULT '',
            share_class  TEXT NOT NULL DEFAULT '',
            valid_from   TEXT NOT NULL,
            valid_to     TEXT,
            source       TEXT NOT NULL DEFAULT 'manual'
        );
        CREATE INDEX IF NOT EXISTS idx_security_symbol
            ON security(symbol, valid_from, valid_to);
        CREATE INDEX IF NOT EXISTS idx_security_entity
            ON security(entity_id);

        CREATE TABLE IF NOT EXISTS universe_membership (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            universe     TEXT NOT NULL,
            security_id  TEXT NOT NULL,
            valid_from   TEXT NOT NULL,
            valid_to     TEXT,
            source       TEXT NOT NULL DEFAULT 'manual',
            FOREIGN KEY(security_id) REFERENCES security(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_universe_membership
            ON universe_membership(universe, valid_from, valid_to);
        CREATE INDEX IF NOT EXISTS idx_universe_security
            ON universe_membership(security_id);
        """,
    ),
    Migration(
        version=7,
        name="corporate_actions",
        sql="""
        CREATE TABLE IF NOT EXISTS corporate_action (
            id                   TEXT PRIMARY KEY,
            security_id          TEXT NOT NULL,
            action_type          TEXT NOT NULL,
            effective_at         TEXT NOT NULL,
            ratio                REAL,
            cash_amount          REAL,
            currency             TEXT NOT NULL DEFAULT '',
            related_security_id  TEXT,
            source               TEXT NOT NULL DEFAULT 'manual',
            raw_hash             TEXT NOT NULL DEFAULT '',
            payload              TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_corporate_action_security
            ON corporate_action(security_id, effective_at);
        """,
    ),
    Migration(
        version=8,
        name="source_spans",
        sql="""
        CREATE TABLE IF NOT EXISTS source_span (
            id             TEXT PRIMARY KEY,
            observation_id TEXT NOT NULL,
            blob_hash      TEXT NOT NULL,
            locator        TEXT NOT NULL,
            excerpt        TEXT NOT NULL,
            start_offset   INTEGER,
            end_offset     INTEGER,
            source         TEXT NOT NULL DEFAULT 'manual',
            created_at     TEXT NOT NULL,
            FOREIGN KEY(observation_id) REFERENCES observation(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_source_span_observation
            ON source_span(observation_id, locator);
        """,
    ),
    Migration(
        version=9,
        name="audit_chain",
        sql="""
        CREATE TABLE IF NOT EXISTS audit_entry (
            seq          INTEGER PRIMARY KEY,
            kind         TEXT NOT NULL,
            ref_id       TEXT NOT NULL,
            recorded_at  TEXT NOT NULL,
            payload      TEXT NOT NULL,
            prev_hash    TEXT NOT NULL,
            entry_hash   TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_entry_kind
            ON audit_entry(kind, seq);
        CREATE TRIGGER IF NOT EXISTS audit_entry_no_update
        BEFORE UPDATE ON audit_entry
        BEGIN
            SELECT RAISE(ABORT, 'audit_entry is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS audit_entry_no_delete
        BEFORE DELETE ON audit_entry
        BEGIN
            SELECT RAISE(ABORT, 'audit_entry is append-only');
        END;
        """,
    ),
    Migration(
        version=10,
        name="mcp_scoped_auth",
        sql="""
        CREATE TABLE IF NOT EXISTS mcp_approval (
            id            TEXT PRIMARY KEY,
            caller_id     TEXT NOT NULL,
            tool          TEXT NOT NULL,
            argument_hash TEXT NOT NULL,
            created_at    TEXT NOT NULL,
            expires_at    TEXT NOT NULL,
            decision      TEXT NOT NULL DEFAULT 'pending',
            decided_by    TEXT,
            decided_at    TEXT,
            executed_at   TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_mcp_approval_lookup
            ON mcp_approval(caller_id, tool, argument_hash, created_at);

        CREATE TABLE IF NOT EXISTS mcp_audit (
            seq           INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at   TEXT NOT NULL,
            caller_id     TEXT NOT NULL,
            tool          TEXT NOT NULL,
            decision      TEXT NOT NULL,
            code          TEXT,
            argument_hash TEXT,
            approval_id   TEXT,
            detail        TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_mcp_audit_recorded
            ON mcp_audit(recorded_at, seq);

        CREATE TRIGGER IF NOT EXISTS trg_mcp_audit_no_update
        BEFORE UPDATE ON mcp_audit
        BEGIN
            SELECT RAISE(ABORT, 'mcp_audit is append-only');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_mcp_audit_no_delete
        BEFORE DELETE ON mcp_audit
        BEGIN
            SELECT RAISE(ABORT, 'mcp_audit is append-only');
        END;
        """,
    ),
    Migration(
        version=11,
        name="encryption_at_rest",
        sql="""
        ALTER TABLE thesis ADD COLUMN key_id TEXT;
        ALTER TABLE prediction ADD COLUMN key_id TEXT;
        ALTER TABLE outcome ADD COLUMN key_id TEXT;

        CREATE TABLE IF NOT EXISTS encryption_key (
            key_id       TEXT PRIMARY KEY,
            wrapped_dek  TEXT NOT NULL,
            state        TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            retired_at   TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_encryption_key_active
            ON encryption_key(state) WHERE state = 'active';

        CREATE TABLE IF NOT EXISTS encryption_rotation (
            target      TEXT PRIMARY KEY,
            last_rowid  INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        version=12,
        name="sharing",
        sql="""
        CREATE TABLE IF NOT EXISTS share_request (
            id             TEXT PRIMARY KEY,
            kind           TEXT NOT NULL,
            created_at     TEXT NOT NULL,
            as_of          TEXT NOT NULL,
            snapshot_hash  TEXT NOT NULL,
            payload        TEXT NOT NULL,
            status         TEXT NOT NULL,
            requested_by   TEXT NOT NULL,
            approved_by    TEXT,
            approved_at    TEXT,
            envelope       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_share_request_status
            ON share_request(status, created_at);

        CREATE TABLE IF NOT EXISTS share_audit (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id  TEXT NOT NULL,
            action      TEXT NOT NULL,
            actor       TEXT NOT NULL,
            at          TEXT NOT NULL,
            detail      TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY(request_id) REFERENCES share_request(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_share_audit_request
            ON share_audit(request_id, id);

        CREATE TRIGGER IF NOT EXISTS trg_share_audit_no_update
        BEFORE UPDATE ON share_audit
        BEGIN
            SELECT RAISE(ABORT, 'share_audit is append-only');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_share_audit_no_delete
        BEFORE DELETE ON share_audit
        BEGIN
            SELECT RAISE(ABORT, 'share_audit is append-only');
        END;
        """,
    ),
    Migration(
        version=13,
        name="transcripts",
        sql="""
        CREATE TABLE IF NOT EXISTS transcript (
            id            TEXT PRIMARY KEY,
            entity_id     TEXT NOT NULL,
            source        TEXT NOT NULL,
            published_at  TEXT NOT NULL,
            observed_at   TEXT NOT NULL,
            blob_hash     TEXT NOT NULL,
            payload_hash  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_transcript_entity_published
            ON transcript(entity_id, published_at);
        CREATE INDEX IF NOT EXISTS idx_transcript_entity_observed
            ON transcript(entity_id, observed_at);

        CREATE TABLE IF NOT EXISTS transcript_turn (
            transcript_id TEXT NOT NULL,
            ordinal       INTEGER NOT NULL,
            section       TEXT NOT NULL,
            speaker       TEXT NOT NULL,
            role          TEXT NOT NULL DEFAULT '',
            text          TEXT NOT NULL,
            locator       TEXT NOT NULL,
            excerpt_hash  TEXT NOT NULL,
            PRIMARY KEY (transcript_id, ordinal),
            FOREIGN KEY(transcript_id) REFERENCES transcript(id) ON DELETE CASCADE
        );
        -- The filters are LOWER(speaker) / LOWER(section), so the indexes have
        -- to be on the expression; an index on the raw column cannot serve a
        -- predicate that wraps it in a function.
        CREATE INDEX IF NOT EXISTS idx_transcript_turn_speaker
            ON transcript_turn(LOWER(speaker));
        CREATE INDEX IF NOT EXISTS idx_transcript_turn_section
            ON transcript_turn(LOWER(section));
        """,
    ),
    Migration(
        version=14,
        name="consensus",
        sql="""
        CREATE TABLE IF NOT EXISTS consensus_point (
            id            TEXT PRIMARY KEY,
            entity_id     TEXT NOT NULL,
            kind          TEXT NOT NULL,
            metric        TEXT NOT NULL,
            period        TEXT NOT NULL,
            value         REAL,
            low           REAL,
            high          REAL,
            published_at  TEXT NOT NULL,
            observed_at   TEXT NOT NULL,
            source        TEXT NOT NULL,
            blob_hash     TEXT NOT NULL,
            payload_hash  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_consensus_lookup
            ON consensus_point(entity_id, metric, period, published_at);
        CREATE INDEX IF NOT EXISTS idx_consensus_published
            ON consensus_point(entity_id, published_at);
        CREATE INDEX IF NOT EXISTS idx_consensus_observed
            ON consensus_point(entity_id, observed_at);
        """,
    ),
    Migration(
        version=15,
        name="audit_chain_version",
        sql="""
        CREATE TABLE IF NOT EXISTS audit_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT OR IGNORE INTO audit_meta(key, value)
            VALUES ('chain_format_version', '1');
        """,
    ),

    Migration(
        version=16,
        name="audit_event_key",
        sql="""
        CREATE TABLE IF NOT EXISTS audit_event (
            event_key  TEXT PRIMARY KEY,
            seq        INTEGER NOT NULL,
            kind       TEXT NOT NULL,
            ref_id     TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_event_ref
            ON audit_event(kind, ref_id);
        CREATE TRIGGER IF NOT EXISTS audit_event_no_update
        BEFORE UPDATE ON audit_event
        BEGIN
            SELECT RAISE(ABORT, 'audit_event is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS audit_event_no_delete
        BEFORE DELETE ON audit_event
        BEGIN
            SELECT RAISE(ABORT, 'audit_event is append-only');
        END;
        """,
    ),

    Migration(
        version=17,
        name="portfolio",
        sql="""
        CREATE TABLE IF NOT EXISTS portfolio_account (
            id                 TEXT PRIMARY KEY,
            currency           TEXT NOT NULL,
            opened_as_of       TEXT NOT NULL,
            opening_cash_cents INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS portfolio_event (
            event_id    TEXT PRIMARY KEY,
            account_id  TEXT NOT NULL,
            seq         INTEGER NOT NULL,
            kind        TEXT NOT NULL,
            as_of       TEXT NOT NULL,
            payload     TEXT NOT NULL,
            digest      TEXT NOT NULL,
            UNIQUE(account_id, seq)
        );
        CREATE INDEX IF NOT EXISTS idx_portfolio_event_as_of
            ON portfolio_event(account_id, as_of);
        CREATE TRIGGER IF NOT EXISTS portfolio_event_no_update
        BEFORE UPDATE ON portfolio_event
        BEGIN
            SELECT RAISE(ABORT, 'portfolio_event is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS portfolio_event_no_delete
        BEFORE DELETE ON portfolio_event
        BEGIN
            SELECT RAISE(ABORT, 'portfolio_event is append-only');
        END;
        """,
    ),
    Migration(
        version=18,
        name="watchlists_and_threads",
        sql="""
        CREATE TABLE IF NOT EXISTS watchlists (
            name        TEXT PRIMARY KEY,
            entity_ids  TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alert_state (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,
            kind         TEXT NOT NULL,
            entity_id    TEXT NOT NULL,
            fired_at     TEXT NOT NULL,
            citations    TEXT NOT NULL,
            explain      TEXT NOT NULL,
            recorded_at  TEXT NOT NULL,
            UNIQUE(kind, entity_id, fired_at)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_state_cooldown
            ON alert_state(kind, entity_id, fired_at);
        CREATE TRIGGER IF NOT EXISTS alert_state_no_update
        BEFORE UPDATE ON alert_state
        BEGIN
            SELECT RAISE(ABORT, 'alert_state is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS alert_state_no_delete
        BEFORE DELETE ON alert_state
        BEGIN
            SELECT RAISE(ABORT, 'alert_state is append-only');
        END;

        CREATE TABLE IF NOT EXISTS threads (
            thread_id    TEXT PRIMARY KEY,
            ref_kind     TEXT NOT NULL,
            ref_id       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            resolved_at  TEXT,
            resolved_by  TEXT,
            decision     TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_threads_ref
            ON threads(ref_kind, ref_id, created_at);

        CREATE TABLE IF NOT EXISTS comments (
            id          TEXT PRIMARY KEY,
            thread_id   TEXT NOT NULL,
            author      TEXT NOT NULL,
            body        TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            ref_kind    TEXT NOT NULL,
            ref_id      TEXT NOT NULL,
            FOREIGN KEY(thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_comments_thread
            ON comments(thread_id, created_at, id);
        CREATE TRIGGER IF NOT EXISTS comments_no_update
        BEFORE UPDATE ON comments
        BEGIN
            SELECT RAISE(ABORT, 'comments are append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS comments_no_delete
        BEFORE DELETE ON comments
        BEGIN
            SELECT RAISE(ABORT, 'comments are append-only');
        END;
        """,
    ),
    Migration(
        version=19,
        name="calibration_versions",
        sql="""
        CREATE TABLE IF NOT EXISTS calibration_version (
            digest            TEXT PRIMARY KEY,
            as_of             TEXT NOT NULL,
            window_start      TEXT NOT NULL,
            window_days       INTEGER NOT NULL,
            samples           INTEGER NOT NULL,
            prediction_ids    TEXT NOT NULL,
            half_life_days    REAL NOT NULL,
            min_effective     REAL NOT NULL,
            effective_samples REAL NOT NULL,
            a                 REAL NOT NULL,
            b                 REAL NOT NULL,
            created_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_calibration_version_as_of
            ON calibration_version(as_of, digest);
        CREATE TRIGGER IF NOT EXISTS calibration_version_no_update
        BEFORE UPDATE ON calibration_version
        BEGIN
            SELECT RAISE(ABORT, 'calibration versions are append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS calibration_version_no_delete
        BEFORE DELETE ON calibration_version
        BEGIN
            SELECT RAISE(ABORT, 'calibration versions are append-only');
        END;
        """,
    ),
    Migration(
        version=20,
        name="feature_catalog",
        sql="""
        CREATE TABLE IF NOT EXISTS feature_catalog (
            name            TEXT NOT NULL,
            version         TEXT NOT NULL,
            description     TEXT NOT NULL,
            owner           TEXT NOT NULL,
            lineage         TEXT NOT NULL,
            freshness_slo_s INTEGER NOT NULL CHECK (freshness_slo_s > 0),
            deprecated_at   TEXT,
            recorded_at     TEXT NOT NULL,
            record_digest   TEXT NOT NULL,
            PRIMARY KEY (name, version)
        );
        CREATE INDEX IF NOT EXISTS idx_feature_catalog_recorded
            ON feature_catalog(recorded_at);
        CREATE INDEX IF NOT EXISTS idx_feature_value_lookup
            ON feature_value(name, version, computed_at);
        """,
    ),
    Migration(
        version=21,
        name="share_nonce",
        sql="""
        CREATE TABLE IF NOT EXISTS share_nonce (
            nonce       TEXT PRIMARY KEY,
            request_id  TEXT NOT NULL,
            accepted_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_share_nonce_request
            ON share_nonce(request_id);

        CREATE TRIGGER IF NOT EXISTS trg_share_nonce_no_update
        BEFORE UPDATE ON share_nonce
        BEGIN
            SELECT RAISE(ABORT, 'share_nonce is append-only');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_share_nonce_no_delete
        BEFORE DELETE ON share_nonce
        BEGIN
            SELECT RAISE(ABORT, 'share_nonce is append-only');
        END;
        """,
    ),
    Migration(
        version=22,
        name="mcp_audit_retention",
        sql="""
        CREATE TABLE IF NOT EXISTS mcp_audit_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT OR IGNORE INTO mcp_audit_meta(key, value)
            VALUES ('pruned_total', '0');

        -- A row exists here only inside the prune transaction. The delete
        -- trigger below refuses every other DELETE, so no other code path can
        -- remove an audit row (#496 AC4).
        CREATE TABLE IF NOT EXISTS mcp_audit_prune_guard (
            id INTEGER PRIMARY KEY CHECK (id = 1)
        );

        DROP TRIGGER IF EXISTS trg_mcp_audit_no_delete;
        CREATE TRIGGER trg_mcp_audit_no_delete
        BEFORE DELETE ON mcp_audit
        WHEN NOT EXISTS (SELECT 1 FROM mcp_audit_prune_guard)
        BEGIN
            SELECT RAISE(ABORT, 'mcp_audit is append-only');
        END;
        """,
    ),
    Migration(
        version=23,
        name="performance_indexes",
        sql="""
        -- The as-of feature read filters (entity_id, version) and orders by
        -- as_of; the existing (entity_id, as_of) index cannot seek the version
        -- without a scan of every entity row. Measured by #56's benchmark.
        CREATE INDEX IF NOT EXISTS idx_feature_entity_version_asof
            ON feature_value(entity_id, version, as_of);

        -- The as-of observation read orders by (published_at, id). The
        -- two-column index leaves the id tie-break to a temp B-tree over the
        -- whole entity window; carrying id in the index makes the LIMIT a
        -- straight index walk. The wider index supersedes the narrower one for
        -- every (entity_id, published_at) prefix query, so the redundant index
        -- is dropped rather than maintained on every append.
        CREATE INDEX IF NOT EXISTS idx_observation_entity_published_id
            ON observation(entity_id, published_at, id);
        -- The drop is intentional and one-way: the wider index above covers
        -- every (entity_id, published_at) prefix, so the narrow one would only
        -- be maintained on each append for nothing. Rolling the application
        -- back to schema 22 loses this index for reads (correct, slower) and
        -- rebuilds it only through a forward re-run of this migration, so a
        -- rollback must accept the slower plan rather than expect the index.
        DROP INDEX IF EXISTS idx_observation_entity_published;
        """,
    ),
    Migration(
        version=24,
        name="fx_rates",
        sql="""
        -- A published FX rate is a stored fact with an instant, not a
        -- forecast. The primary key makes re-importing the same publication
        -- idempotent and refuses two different rates for one pair and instant
        -- at the table level; the service turns that refusal into a typed
        -- error naming the pair instead of letting SQLite raise.
        CREATE TABLE IF NOT EXISTS fx_rate (
            base        TEXT NOT NULL,
            quote       TEXT NOT NULL,
            as_of       TEXT NOT NULL,
            rate        REAL NOT NULL,
            source      TEXT NOT NULL,
            raw_hash    TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (base, quote, as_of)
        );

        CREATE INDEX IF NOT EXISTS idx_fx_rate_pair_asof
            ON fx_rate(base, quote, as_of);
        """,
    ),
    Migration(
        version=25,
        name="feature_promotion",
        sql="""
        -- Promotion is an append-only decision ledger, not a live pointer to a
        -- "current" feature version: the same (feature, version, as_of) can be
        -- recorded once, a replay with the same policy and drift hashes is
        -- idempotent, and a different verdict at that key is a conflict rather
        -- than an overwrite (#929).
        CREATE TABLE IF NOT EXISTS feature_promotion (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            feature       TEXT NOT NULL,
            version       TEXT NOT NULL,
            decision      TEXT NOT NULL,
            as_of         TEXT NOT NULL,
            policy_path   TEXT NOT NULL,
            policy_sha256 TEXT NOT NULL,
            drift_hash    TEXT NOT NULL,
            recorded_at   TEXT NOT NULL,
            record_hash   TEXT NOT NULL,
            UNIQUE (feature, version, as_of)
        );

        CREATE INDEX IF NOT EXISTS idx_feature_promotion_asof
            ON feature_promotion(as_of, feature, version);

        CREATE TRIGGER IF NOT EXISTS trg_feature_promotion_no_update
        BEFORE UPDATE ON feature_promotion
        BEGIN
            SELECT RAISE(ABORT, 'feature_promotion is append-only');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_feature_promotion_no_delete
        BEFORE DELETE ON feature_promotion
        BEGIN
            SELECT RAISE(ABORT, 'feature_promotion is append-only');
        END;
        """,
    ),
]

LATEST_VERSION = max(migration.version for migration in MIGRATIONS)


def _uses_format(connection: Any) -> bool:
    return getattr(connection, "paramstyle", "qmark") == "format"


def _table_exists(connection: Any, table: str) -> bool:
    if _uses_format(connection):
        row = connection.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        ).fetchone()
        return row is not None
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def ensure_migrations_table(connection: Any) -> None:
    if _uses_format(connection):
        connection.execute(MIGRATIONS_TABLE.strip())
    else:
        connection.executescript(MIGRATIONS_TABLE)
    connection.commit()


def applied_versions(connection: Any) -> list[int]:
    if not _table_exists(connection, "schema_migrations"):
        return []
    rows = connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()
    return [int(row[0]) for row in rows]


def current_version(connection: Any) -> int:
    versions = applied_versions(connection)
    return max(versions) if versions else 0


def apply_migrations(
    connection: Any, dry_run: bool = False
) -> list[int]:
    """Apply pending migrations and return the versions that were applied.

    In dry-run mode nothing is written; the return value is the list of versions
    that would be applied. A database that is already current issues no DDL.
    """

    applied = set(applied_versions(connection))
    pending = [migration for migration in MIGRATIONS if migration.version not in applied]
    if dry_run:
        return [migration.version for migration in pending]

    if not pending:
        return []

    ensure_migrations_table(connection)
    format_sql = _uses_format(connection)
    if format_sql:
        from janus.memory.postgres_ddl import translate

    applied_now: list[int] = []
    for migration in pending:
        if format_sql:
            for statement in translate(migration.sql):
                connection.execute(statement)
        else:
            connection.executescript(migration.sql)
        connection.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.name, datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()
        applied_now.append(migration.version)
    return applied_now


def migrate(
    path: Union[str, Path], dry_run: bool = False
) -> tuple[list[int], int]:
    """Apply migrations to a database path and return (applied, version)."""

    connection = sqlite3.connect(str(path))
    try:
        applied = apply_migrations(connection, dry_run=dry_run)
        return applied, current_version(connection)
    finally:
        connection.close()


def migration_status(connection: sqlite3.Connection) -> dict[str, Optional[object]]:
    return {
        "current": current_version(connection),
        "latest": LATEST_VERSION,
    }
