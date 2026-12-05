"""Bounded audit retention for ``mcp_audit`` (#496).

The audit table is append-only *and* bounded: the prune runs inside the append
transaction, touches only ``allowed`` rows, and the delete trigger refuses every
other ``DELETE``. The tests below pin the matrix from the card — including the
two properties that make the control safe: a denial is never pruned, and a
hand-issued ``DELETE`` still raises after a prune has run.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.auth import (
    DEFAULT_AUDIT_MAX_ROWS,
    ENV_AUDIT_MAX_ROWS,
    HARD_MAX_AUDIT_ROWS,
    AuditConfigError,
    AuditLedger,
    authorizer_from_env,
    load_audit_max_rows,
)
from janus.memory.migrations import LATEST_VERSION
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
runner = CliRunner()


def _append_allowed(ledger: AuditLedger, count: int, *, start: int = 0) -> None:
    for index in range(start, start + count):
        ledger.append(
            recorded_at=T0 + timedelta(seconds=index),
            caller_id="reader",
            tool="janus_thesis_list",
            decision="allowed",
        )


def _insert_raw(
    store: JanusStore,
    *,
    decision: str,
    recorded_at: datetime,
    tool: str = "janus_thesis_create",
) -> int:
    """Pre-fill a row without going through the pruning append path."""

    cursor = store.connection.execute(
        "INSERT INTO mcp_audit (recorded_at, caller_id, tool, decision) "
        "VALUES (?, 'reader', ?, ?)",
        (recorded_at.isoformat(), tool, decision),
    )
    store.connection.commit()
    return int(cursor.lastrowid)


def _seqs(store: JanusStore) -> list[int]:
    return [
        int(row[0])
        for row in store.connection.execute("SELECT seq FROM mcp_audit ORDER BY seq")
    ]


# -- the cap ------------------------------------------------------------


def test_the_oldest_allowed_rows_are_pruned_to_the_cap_and_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = JanusStore(":memory:")
    ledger = AuditLedger(store, max_rows=10)
    with caplog.at_level(logging.INFO, logger="janus.mcp.auth"):
        _append_allowed(ledger, 15)

    doomed = _seqs(store)
    assert len(doomed) == 10
    assert doomed == list(range(6, 16))  # seq 1..5 were the oldest allowed

    stats = ledger.stats()
    assert stats == {
        "rows": 10,
        "allowed": 10,
        "other": 0,
        "max_rows": 10,
        "pruned_total": 5,
    }
    lines = [record.getMessage() for record in caplog.records]
    assert lines
    assert all(line.startswith("mcp_audit prune: deleted=") for line in lines)
    assert lines[-1] == "mcp_audit prune: deleted=1 remaining=10 max=10"


def test_a_denial_is_never_pruned_even_when_the_table_stays_above_the_cap() -> None:
    store = JanusStore(":memory:")
    ledger = AuditLedger(store, max_rows=3)
    for index in range(5):
        ledger.append(
            recorded_at=T0 + timedelta(seconds=index),
            caller_id="reader",
            tool="janus_thesis_create",
            decision="denied",
            code="scope_denied",
        )

    stats = ledger.stats()
    assert (stats["rows"], stats["allowed"], stats["other"]) == (5, 0, 5)
    assert stats["pruned_total"] == 0
    denied = _seqs(store)
    assert len(denied) == 5

    # The next allowed read cannot fit, so it is pruned itself rather than
    # displacing a denial.
    _append_allowed(ledger, 2)
    assert _seqs(store) == denied
    assert ledger.stats()["pruned_total"] == 2
    assert ledger.stats()["other"] == 5
    assert ledger.stats()["allowed"] == 0


def test_the_cap_cannot_be_met_so_the_table_says_it_is_above_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    ledger = AuditLedger(store, max_rows=10)
    for index in range(12):
        ledger.append(
            recorded_at=T0 + timedelta(seconds=index),
            caller_id="reader",
            tool="janus_thesis_create",
            decision="denied",
            code="scope_denied",
        )
    store.close()

    monkeypatch.setenv("JANUS_DB", str(path))
    monkeypatch.setenv(ENV_AUDIT_MAX_ROWS, "10")
    result = runner.invoke(app, ["mcp", "audit", "stats"])
    assert result.exit_code == 0, result.output
    assert "rows=12" in result.output
    assert "max_rows=10" in result.output
    assert "above max: remaining=12 > max=10" in result.output

    as_json = runner.invoke(app, ["mcp", "audit", "stats", "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload == {
        "rows": 12,
        "allowed": 0,
        "other": 12,
        "max_rows": 10,
        "pruned_total": 0,
    }


def test_same_rows_in_the_same_order_prune_the_same_rows() -> None:
    def remaining() -> list[int]:
        store = JanusStore(":memory:")
        ledger = AuditLedger(store, max_rows=5)
        for index in range(8):
            ledger.append(
                recorded_at=T0 + timedelta(seconds=index),
                caller_id="reader",
                tool="janus_thesis_list",
                decision="allowed",
            )
        return _seqs(store)

    assert remaining() == remaining() == [4, 5, 6, 7, 8]


# -- the append-only property ------------------------------------------


def test_a_hand_issued_delete_still_raises_after_a_prune() -> None:
    store = JanusStore(":memory:")
    ledger = AuditLedger(store, max_rows=2)
    _append_allowed(ledger, 4)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.connection.execute("DELETE FROM mcp_audit")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.connection.execute("UPDATE mcp_audit SET decision = 'allowed'")


def test_the_guard_row_does_not_survive_the_prune_transaction() -> None:
    store = JanusStore(":memory:")
    ledger = AuditLedger(store, max_rows=2)
    _append_allowed(ledger, 4)

    guard = store.connection.execute(
        "SELECT COUNT(*) FROM mcp_audit_prune_guard"
    ).fetchone()[0]
    assert guard == 0


# -- durability ---------------------------------------------------------


def test_pruned_total_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    ledger = AuditLedger(store, max_rows=10)
    _append_allowed(ledger, 15)
    assert ledger.stats()["pruned_total"] == 5
    store.close()

    reopened = JanusStore(path)
    try:
        assert reopened.schema_version == LATEST_VERSION
        assert AuditLedger(reopened, max_rows=10).stats() == {
            "rows": 10,
            "allowed": 10,
            "other": 0,
            "max_rows": 10,
            "pruned_total": 5,
        }
    finally:
        reopened.close()


def test_janus_audit_verify_passes_after_a_prune(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    ledger = AuditLedger(store, max_rows=3)
    _append_allowed(ledger, 6)
    store.close()

    result = runner.invoke(app, ["audit", "verify", "--db", str(path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "ok"


# -- configuration ------------------------------------------------------


def test_the_default_bound_is_fifty_thousand_rows() -> None:
    assert load_audit_max_rows({}) == DEFAULT_AUDIT_MAX_ROWS == 50_000


def test_the_bound_is_read_and_validated_by_name() -> None:
    assert load_audit_max_rows({ENV_AUDIT_MAX_ROWS: "1234"}) == 1234

    for raw in ("0", "-1", "abc", "off", "1000001"):
        with pytest.raises(AuditConfigError) as excinfo:
            load_audit_max_rows({ENV_AUDIT_MAX_ROWS: raw})
        message = str(excinfo.value)
        assert ENV_AUDIT_MAX_ROWS in message
        # The accepted range is named, so a typo is a startup failure.
        assert str(HARD_MAX_AUDIT_ROWS) in message

    assert load_audit_max_rows({ENV_AUDIT_MAX_ROWS: str(HARD_MAX_AUDIT_ROWS)}) == (
        HARD_MAX_AUDIT_ROWS
    )


def test_authorizer_from_env_passes_the_validated_bound_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_AUDIT_MAX_ROWS, "7")
    store = JanusStore(":memory:")
    authorizer = authorizer_from_env(store, {})
    assert authorizer.audit_max_rows == DEFAULT_AUDIT_MAX_ROWS

    authorizer = authorizer_from_env(store, {ENV_AUDIT_MAX_ROWS: "7"})
    assert authorizer.audit_max_rows == 7

    with pytest.raises(AuditConfigError):
        authorizer_from_env(store, {ENV_AUDIT_MAX_ROWS: "off"})


def test_a_store_full_of_denials_reports_no_prune_even_above_the_cap() -> None:
    store = JanusStore(":memory:")
    _insert_raw(
        store,
        decision="denied",
        recorded_at=T0,
    )
    ledger = AuditLedger(store, max_rows=1)
    stats = ledger.stats()
    assert stats["rows"] == 1
    assert stats["pruned_total"] == 0
    assert _seqs(store) == [1]
