"""Backfill of pre-migration rows and idempotent audit appends (#170).

The chain covered rows written through the ledger after migration 9. Rows that
predate it stayed unaudited, and re-appending the same event could create a
second entry. These tests pin the backfill order, its resumability, the
duplicate guard, and the CLI surface.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.audit import (
    BACKFILL_COMPLETED_KEY,
    BACKFILL_STARTED_KEY,
    _recorded_at_text,
    canonical_json,
    AuditChain,
    DuplicateEntryError,
    UnchainedRowError,
    prediction_payload,
)
from janus.memory.maintenance import stats
from janus.memory.models import Outcome, Prediction
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _thesis(store: JanusStore):
    return ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME holds its trend.",
        horizon="1M",
        as_of=T0,
    )


def _legacy_prediction(
    store: JanusStore, thesis_id: str, index: int, *, minute: int
) -> Prediction:
    """Insert a prediction without going through the ledger.

    This is what a pre-migration store looks like: a live source row and no
    ``audit_entry``.
    """

    stamp = T0 + timedelta(minutes=minute)
    prediction = Prediction(
        id=f"pred-{index}",
        thesis_id=thesis_id,
        target="direction",
        horizon="1M",
        probability=0.5,
        model_version="baseline-0.1",
        features_hash=f"hash-{index}",
        created_at=stamp,
        as_of=stamp,
    )
    store.insert_prediction(prediction)
    return prediction


def _legacy_outcome(
    store: JanusStore, prediction_id: str, index: int, *, minute: int
) -> Outcome:
    stamp = T0 + timedelta(minutes=minute)
    outcome = Outcome(
        id=f"out-{index}",
        prediction_id=prediction_id,
        realized_value={"direction": "up"},
        realized_at=stamp,
        source="test",
    )
    store.insert_outcome(outcome)
    store.attach_outcome(prediction_id, outcome.id)
    return outcome


def _legacy_store() -> JanusStore:
    store = JanusStore(":memory:")
    thesis_id = "thesis-fixed"
    first = _legacy_prediction(store, thesis_id, 0, minute=0)
    second = _legacy_prediction(store, thesis_id, 1, minute=1)
    _legacy_outcome(store, first.id, 0, minute=10)
    _legacy_outcome(store, second.id, 1, minute=11)
    return store


def test_backfill_chains_pre_migration_rows_in_stable_order() -> None:
    store = _legacy_store()
    chain = AuditChain(store)

    with pytest.raises(UnchainedRowError):
        chain.verify(require_complete=True)

    report = chain.backfill()

    assert [row.ref_id for row in report.appended] == [
        "pred-0",
        "pred-1",
        "out-0",
        "out-1",
    ]
    assert [(row.kind, row.seq) for row in report.appended] == [
        ("prediction", 1),
        ("prediction", 2),
        ("outcome", 3),
        ("outcome", 4),
    ]
    assert report.skipped == ()
    assert report.started_at is not None
    assert chain.verify(require_complete=True).backfilled is True


def test_backfill_is_idempotent_and_reports_skipped_rows() -> None:
    store = _legacy_store()
    chain = AuditChain(store)
    first = chain.backfill()
    head = first.head_hash

    second = chain.backfill()

    assert second.appended == ()
    assert second.skipped == (
        ("outcome", "out-0"),
        ("outcome", "out-1"),
        ("prediction", "pred-0"),
        ("prediction", "pred-1"),
    )
    assert second.head_hash == head
    assert len(chain.entries()) == 4


def test_backfill_resumes_after_an_interrupted_run() -> None:
    store = _legacy_store()
    chain = AuditChain(store)

    # Simulate a run that chained the first prediction and then stopped.
    first = store.get_prediction("pred-0")
    assert first is not None
    chain.append(
        "prediction",
        first.id,
        prediction_payload(first),
        recorded_at=first.created_at,
    )
    store.connection.execute(
        "INSERT OR REPLACE INTO audit_meta(key, value) VALUES (?, ?)",
        (BACKFILL_STARTED_KEY, T0.isoformat()),
    )
    store.connection.commit()

    report = chain.backfill()

    assert [row.ref_id for row in report.appended] == ["pred-1", "out-0", "out-1"]
    assert ("prediction", "pred-0") in report.skipped
    assert len(chain.entries()) == 4
    assert chain.verify(require_complete=True).count == 4


def test_backfill_does_not_duplicate_a_dry_run_or_write_markers() -> None:
    store = _legacy_store()
    chain = AuditChain(store)

    plan = chain.backfill(dry_run=True)

    assert len(plan.appended) == 4
    assert chain.entries() == []
    assert chain.backfill_started_at() is None

    report = chain.backfill()
    assert [row.ref_id for row in report.appended] == [
        "pred-0",
        "pred-1",
        "out-0",
        "out-1",
    ]
    assert chain.backfill_started_at() is not None


def test_backfill_is_deterministic_across_stores() -> None:
    left = AuditChain(_legacy_store()).backfill()
    right = AuditChain(_legacy_store()).backfill()

    assert left.head_hash == right.head_hash
    assert [row.recorded_at for row in left.appended] == [
        row.recorded_at for row in right.appended
    ]


def test_duplicate_append_raises_a_typed_error() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    first = chain.append("share", "bundle-1", {"rows": 1}, recorded_at=T0)

    with pytest.raises(DuplicateEntryError) as caught:
        chain.append("share", "bundle-1", {"rows": 1}, recorded_at=T0 + timedelta(minutes=1))

    assert caught.value.kind == "share"
    assert caught.value.ref_id == "bundle-1"
    assert caught.value.seq == first.seq
    assert len(chain.entries()) == 1

    # A different payload for the same ref is a different event.
    second = chain.append("share", "bundle-1", {"rows": 2}, recorded_at=T0)
    assert second.seq == 2


def test_duplicate_guard_survives_a_process_restart() -> None:
    store = JanusStore(":memory:")
    AuditChain(store).append("override", "p-1", {"reason": "manual"}, recorded_at=T0)

    # A new chain object over the same store still sees the key.
    with pytest.raises(DuplicateEntryError):
        AuditChain(store).append("override", "p-1", {"reason": "manual"}, recorded_at=T0)


def test_duplicate_guard_sees_through_a_fresh_seal_nonce() -> None:
    """Sealing draws a new nonce, so the key must be over the plaintext."""

    store = JanusStore(":memory:", master_key=b"0123456789abcdef0123456789abcdef")
    chain = AuditChain(store)
    payload = {"target": "direction", "probability": 0.5, "horizon": "1M"}
    first = chain.append("prediction", "pred-sealed", payload, recorded_at=T0)

    with pytest.raises(DuplicateEntryError) as caught:
        chain.append(
            "prediction",
            "pred-sealed",
            dict(payload),
            recorded_at=T0 + timedelta(minutes=2),
        )

    assert caught.value.kind == "prediction"
    assert caught.value.seq == first.seq
    assert len(chain.entries()) == 1


def test_lazy_index_unseals_legacy_rows_when_building_keys() -> None:
    """A pre-index store sealed its payloads; the rebuild must unseal to key."""

    store = JanusStore(":memory:", master_key=b"0123456789abcdef0123456789abcdef")
    chain = AuditChain(store)
    sealer = store.sealer
    assert sealer is not None
    body = canonical_json(
        {
            "target": sealer.seal(
                b"direction", context="audit.prediction:pred-legacy"
            )
        }
    )
    stamp = _recorded_at_text(T0)
    entry_hash = chain._hash(1, "prediction", "pred-legacy", stamp, body, chain.GENESIS)
    store.connection.execute(
        """
        INSERT INTO audit_entry
        (seq, kind, ref_id, recorded_at, payload, prev_hash, entry_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (1, "prediction", "pred-legacy", stamp, body, chain.GENESIS, entry_hash),
    )

    with pytest.raises(DuplicateEntryError) as caught:
        chain.append(
            "prediction", "pred-legacy", {"target": "direction"}, recorded_at=T0
        )

    assert caught.value.seq == 1
    assert len(chain.entries()) == 1


def test_stats_excludes_the_event_index() -> None:
    store = JanusStore(":memory:")
    AuditChain(store).append("share", "bundle-1", {"rows": 1}, recorded_at=T0)

    rows = stats(store)["rows"]
    assert "audit_event" not in rows
    assert "audit_meta" not in rows


def test_backfill_marker_is_committed_before_the_first_append() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    thesis = _thesis(store)
    _legacy_prediction(store, thesis.id, 0, minute=0)

    # A marker written by an earlier interrupted run is preserved.
    started = (T0 - timedelta(days=1)).isoformat()
    store.connection.execute(
        "INSERT OR REPLACE INTO audit_meta(key, value) VALUES (?, ?)",
        (BACKFILL_STARTED_KEY, started),
    )
    store.connection.commit()

    report = chain.backfill()

    assert report.started_at == started
    row = store.connection.execute(
        "SELECT value FROM audit_meta WHERE key = ?", (BACKFILL_COMPLETED_KEY,)
    ).fetchone()
    assert row is not None


def test_cli_backfill_json_dry_run_and_real_run(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    thesis = _thesis(store)
    _legacy_prediction(store, thesis.id, 0, minute=0)
    _legacy_outcome(store, "pred-0", 0, minute=1)
    store.close()

    dry = runner.invoke(app, ["audit", "backfill", "--db", str(db), "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    dry_payload = json.loads(dry.stdout)
    assert dry_payload["dry_run"] is True
    assert dry_payload["count"] == 2
    assert dry_payload["appended"][0]["ref_id"] == "pred-0"

    verify = runner.invoke(app, ["audit", "verify", "--db", str(db), "--json"])
    assert verify.exit_code == 0, verify.output
    assert json.loads(verify.stdout)["count"] == 0

    real = runner.invoke(app, ["audit", "backfill", "--db", str(db), "--json"])
    assert real.exit_code == 0, real.output
    payload = json.loads(real.stdout)
    assert payload["dry_run"] is False
    assert payload["count"] == 2

    complete = runner.invoke(
        app, ["audit", "verify", "--db", str(db), "--require-complete", "--json"]
    )
    assert complete.exit_code == 0, complete.output
    verified = json.loads(complete.stdout)
    assert verified["count"] == 2
    assert verified["backfilled"] is True

    again = runner.invoke(app, ["audit", "backfill", "--db", str(db), "--json"])
    assert again.exit_code == 0, again.output
    repeated = json.loads(again.stdout)
    assert repeated["count"] == 0
    assert repeated["skipped_count"] == 2


def test_cli_backfill_text_names_the_change(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    thesis = _thesis(store)
    _legacy_prediction(store, thesis.id, 0, minute=0)
    store.close()

    result = runner.invoke(app, ["audit", "backfill", "--db", str(db)])

    assert result.exit_code == 0, result.output
    assert "appended 1 entries" in result.output
    assert "skipped 0 already chained" in result.output
