from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.logging import redaction_rule_names
from janus.memory import dead_letter_scrub
from janus.memory.dead_letter_scrub import (
    RotationRecord,
    ScrubReport,
    apply_scrub,
    dry_run,
    load_report,
    run_drill,
    write_report,
)
from janus.memory.store import JanusStore

runner = CliRunner()

# Runtime-built fixtures: the tree must not carry a literal credential.
_SECRET = "sk-" + "test" * 4
_TOKEN = "tok_" + "y" * 12
_ROTATION = RotationRecord("sec-bot", "2026-01-01T00:00:00Z", "SEC-42")

# One sample per rule exported by janus.logging. These are *inputs*, not
# patterns: no regex is copied here, and the scrub must not declare any.
_RULE_SAMPLES = {
    "pem_private_key": (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE"
        + _SECRET
        + "\n-----END RSA PRIVATE KEY-----"
    ),
    "url_userinfo": "GET https://user:" + _SECRET + "@provider.example/x failed",
    "bearer_token": "Authorization: Bearer " + _TOKEN,
    "quoted_secret_assignment": 'note {"api_key": "' + _SECRET + '"} rejected',
    "secret_assignment": "boom api_key=" + _SECRET,
    "secret_shape": "unexpected token " + _SECRET + " in response",
}


def _store(tmp_path: Path) -> JanusStore:
    return JanusStore(tmp_path / "store.db")


def _seed(store: JanusStore, rows: list[tuple[str, str]]) -> None:
    for source, error in rows:
        store.connection.execute(
            "INSERT INTO ingestion_dead_letter"
            " (run_id, source, entity_id, error, created_at)"
            " VALUES ('run-1', ?, 'ACME', ?, '2026-01-01T00:00:00Z')",
            (source, error),
        )
    store.connection.commit()


def _errors(store: JanusStore) -> list[tuple[int, str]]:
    return [
        (int(row["id"]), str(row["error"]))
        for row in store.connection.execute(
            "SELECT id, error FROM ingestion_dead_letter ORDER BY id"
        ).fetchall()
    ]


def test_dry_run_writes_nothing_and_is_deterministic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET), ("clean", "plain failure")])
    before_rows = _errors(store)
    before_files = sorted(path.name for path in tmp_path.iterdir())

    first = dry_run(store).to_dict()
    second = dry_run(store).to_dict()

    assert first == second
    assert first["rows_to_rewrite"] == 1
    assert _errors(store) == before_rows
    assert sorted(path.name for path in tmp_path.iterdir()) == before_files
    store.connection.close()


def test_reported_rule_set_equals_the_logging_module_set(tmp_path: Path) -> None:
    """Set equality, not a sentence: every rule is attributed by a real hit."""

    store = _store(tmp_path)
    _seed(store, [(name, text) for name, text in _RULE_SAMPLES.items()])
    report = dry_run(store, rotation=_ROTATION)

    attributed = {rule for hit in report.hits for rule in hit.rules}
    assert attributed == set(redaction_rule_names())
    assert set(report.rule_set) == set(redaction_rule_names())
    assert len(report.hits) == len(_RULE_SAMPLES)
    store.connection.close()


def test_apply_masks_secret_and_keeps_the_diagnostic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(
        store,
        [
            (
                "leaky",
                "RuntimeError: boom api_key=" + _SECRET + " at retry 2",
            )
        ],
    )
    report = dry_run(store, rotation=_ROTATION)
    backup_path = tmp_path / "pre-scrub.bak"

    applied = apply_scrub(
        store, report=report, rotation=_ROTATION, backup_path=backup_path
    )

    assert applied.rows_rewritten == 1
    assert backup_path.exists()
    (row_id, error), = _errors(store)
    assert row_id == 1
    assert _SECRET not in error
    assert "RuntimeError: boom" in error
    assert "api_key=" in error
    store.connection.close()


def test_apply_is_idempotent_and_second_run_is_zero(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    first = dry_run(store, rotation=_ROTATION)
    apply_scrub(
        store, report=first, rotation=_ROTATION, backup_path=tmp_path / "one.bak"
    )
    before = _errors(store)

    second = dry_run(store, rotation=_ROTATION)
    assert second.rows_to_rewrite == 0
    apply_scrub(
        store, report=second, rotation=_ROTATION, backup_path=tmp_path / "two.bak"
    )
    assert _errors(store) == before
    store.connection.close()


def test_apply_refuses_without_rotation_evidence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store)
    before = _errors(store)

    with pytest.raises(ValueError, match="rotation evidence is required"):
        apply_scrub(
            store,
            report=report,
            rotation=None,
            backup_path=tmp_path / "should-not-exist.bak",
        )

    assert _errors(store) == before
    assert not (tmp_path / "should-not-exist.bak").exists()
    store.connection.close()


def test_apply_refuses_when_the_store_moved_since_the_report(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    _seed(store, [("late", "second api_key=" + _SECRET)])
    before = _errors(store)

    with pytest.raises(ValueError, match="does not match the archived dry-run report"):
        apply_scrub(
            store,
            report=report,
            rotation=_ROTATION,
            backup_path=tmp_path / "should-not-exist.bak",
        )

    assert _errors(store) == before
    assert not (tmp_path / "should-not-exist.bak").exists()
    store.connection.close()


def test_restore_drill_restores_the_backup_byte_for_byte(tmp_path: Path) -> None:
    result = run_drill(tmp_path / "drill")

    assert result.ok, result.to_dict()
    assert result.row_count_match
    assert result.byte_identical
    assert result.secrets_removed
    assert result.rows_seeded == len(_RULE_SAMPLES)
    assert result.rows_rewritten == result.rows_seeded
    assert Path(result.backup).exists()
    assert Path(result.restored).exists()
    assert set(result.report["rule_set"]) == set(redaction_rule_names())


def test_cli_dry_run_emits_the_report_and_apply_needs_the_report(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db = str(tmp_path / "store.db")
    store.connection.close()

    dry = runner.invoke(app, ["dead-letter", "scrub", "--dry-run", "--db", db])
    assert dry.exit_code == 0, dry.output
    payload = json.loads(dry.output)
    assert payload["rows_to_rewrite"] == 1
    assert payload["rotation"] is None
    assert payload["locations"][0]["preview"].count(_SECRET) == 0

    refused = runner.invoke(app, ["dead-letter", "scrub", "--apply", "--db", db])
    assert refused.exit_code == 2
    assert "--report" in refused.output


def test_cli_writes_and_reloads_the_archived_report(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db = str(tmp_path / "store.db")
    store.connection.close()
    report_path = tmp_path / "dry-run.json"

    dry = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--dry-run",
            "--db",
            db,
            "--out",
            str(report_path),
            "--rotated-by",
            _ROTATION.rotated_by,
            "--rotated-at",
            _ROTATION.rotated_at,
            "--rotation-ref",
            _ROTATION.reference,
        ],
    )
    assert dry.exit_code == 0, dry.output
    archived = load_report(report_path)
    assert archived.rotation == _ROTATION
    assert archived.rows_to_rewrite == 1

    backup_path = tmp_path / "pre-scrub.bak"
    applied = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--apply",
            "--db",
            db,
            "--report",
            str(report_path),
            "--backup",
            str(backup_path),
        ],
    )
    assert applied.exit_code == 0, applied.output
    applied_payload = json.loads(applied.output)
    assert applied_payload["rows_rewritten"] == 1
    assert applied_payload["rows_inspected"] == 1
    assert backup_path.exists()
    with sqlite3.connect(db) as connection:
        error = connection.execute(
            "SELECT error FROM ingestion_dead_letter"
        ).fetchone()[0]
    assert _SECRET not in error
    assert "api_key=" in error


def test_rows_inspected_counts_scanned_rows_not_hits(tmp_path: Path) -> None:
    """A bare zero must not read as clean; `0 of N inspected` does."""

    store = _store(tmp_path)
    _seed(
        store,
        [
            ("leaky", "boom api_key=" + _SECRET),
            ("clean-one", "plain failure"),
            ("clean-two", "another plain failure"),
        ],
    )
    report = dry_run(store, rotation=_ROTATION)
    assert report.rows_inspected == 3
    assert report.rows_to_rewrite == 1
    assert report.to_dict()["rows_inspected"] == 3

    apply_scrub(
        store, report=report, rotation=_ROTATION, backup_path=tmp_path / "one.bak"
    )
    after = dry_run(store, rotation=_ROTATION)
    assert after.rows_inspected == 3
    assert after.rows_to_rewrite == 0
    assert after.to_dict()["rows_inspected"] == 3
    assert after.to_dict()["rows_to_rewrite"] == 0
    store.connection.close()


def test_archived_report_without_rows_inspected_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    payload = dry_run(store, rotation=_ROTATION).to_dict()
    payload.pop("rows_inspected")

    with pytest.raises(ValueError, match="no rows_inspected"):
        ScrubReport.from_dict(payload)
    store.connection.close()


def test_row_inserted_while_the_backup_is_written_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixture (a): a row that appears after the first check must not leak silently."""

    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    real_backup = dead_letter_scrub.backup

    def backup_then_insert(store_, target, *, force=False):
        store_.connection.execute(
            "INSERT INTO ingestion_dead_letter"
            " (run_id, source, entity_id, error, created_at)"
            " VALUES ('late', 'late', 'ACME', ?, '2026-01-01T00:00:00Z')",
            ("second api_key=" + _SECRET,),
        )
        store_.connection.commit()
        return real_backup(store_, target, force=force)

    monkeypatch.setattr(dead_letter_scrub, "backup", backup_then_insert)
    with pytest.raises(ValueError, match="changed while the backup was written"):
        apply_scrub(
            store,
            report=report,
            rotation=_ROTATION,
            backup_path=tmp_path / "pre.bak",
        )

    errors = [error for _id, error in _errors(store)]
    assert _SECRET in errors[0], "the reviewed row must not be rewritten on refusal"
    assert _SECRET in errors[1], "the late row stays visible in the next dry-run"
    store.connection.close()


class _DeletingConnection:
    """Deletes a row just before the first UPDATE, mimicking a race in the lock."""

    def __init__(self, real, victim_id: int) -> None:
        self._real = real
        self._victim_id = victim_id
        self._armed = True

    def execute(self, sql, params=()):
        if self._armed and sql.lstrip().upper().startswith("UPDATE INGESTION_DEAD_LETTER"):
            self._armed = False
            self._real.execute(
                "DELETE FROM ingestion_dead_letter WHERE id = ?", (self._victim_id,)
            )
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _DeletingStore:
    def __init__(self, store: JanusStore, victim_id: int) -> None:
        self._store = store
        self.connection = _DeletingConnection(store.connection, victim_id)

    def __getattr__(self, name):
        return getattr(self._store, name)


def test_row_deleted_before_the_update_rolls_back(tmp_path: Path) -> None:
    """Fixture (b): UPDATE matching zero rows must not be reported as rewritten."""

    store = _store(tmp_path)
    _seed(
        store,
        [
            ("leaky", "boom api_key=" + _SECRET),
            ("clean", "plain failure"),
        ],
    )
    report = dry_run(store, rotation=_ROTATION)
    before = _errors(store)
    racing = _DeletingStore(store, victim_id=report.hits[0].id)

    with pytest.raises(ValueError, match="planned 1 rewrites but 0 rows matched"):
        apply_scrub(
            racing,
            report=report,
            rotation=_ROTATION,
            backup_path=tmp_path / "pre.bak",
        )

    assert _errors(store) == before
    store.connection.close()


def test_unsound_backup_target_is_refused_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixture 2: an existing file is not a usable backup."""

    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    before = _errors(store)
    target = tmp_path / "truncated.bak"

    def fake_backup(store_, path, *, force=False):
        path = Path(path)
        path.write_bytes(b"not a sqlite database")
        return path

    monkeypatch.setattr(dead_letter_scrub, "backup", fake_backup)
    with pytest.raises(ValueError, match="failed integrity_check"):
        apply_scrub(
            store, report=report, rotation=_ROTATION, backup_path=target
        )

    assert not target.exists(), "an unsound backup must not be left as a rollback artefact"
    assert _errors(store) == before
    store.connection.close()


def test_apply_refuses_when_content_changed_under_the_same_id(tmp_path: Path) -> None:
    """A same-id row whose error text changed must not be rewritten silently."""

    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    store.connection.execute(
        "UPDATE ingestion_dead_letter SET error = ? WHERE id = ?",
        ("different failure token=" + _TOKEN, report.hits[0].id),
    )
    store.connection.commit()
    before = _errors(store)

    with pytest.raises(ValueError, match="content changed since the report"):
        apply_scrub(
            store,
            report=report,
            rotation=_ROTATION,
            backup_path=tmp_path / "should-not-exist.bak",
        )

    assert _errors(store) == before
    assert not (tmp_path / "should-not-exist.bak").exists()
    store.connection.close()


def test_cli_apply_rejects_rotation_flags_that_disagree(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db = str(tmp_path / "store.db")
    report_path = tmp_path / "dry-run.json"
    store.connection.close()

    dry = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--dry-run",
            "--db",
            db,
            "--out",
            str(report_path),
            "--rotated-by",
            _ROTATION.rotated_by,
            "--rotated-at",
            _ROTATION.rotated_at,
            "--rotation-ref",
            _ROTATION.reference,
        ],
    )
    assert dry.exit_code == 0, dry.output

    refused = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--apply",
            "--db",
            db,
            "--report",
            str(report_path),
            "--backup",
            str(tmp_path / "should-not-exist.bak"),
            "--rotated-by",
            _ROTATION.rotated_by,
            "--rotated-at",
            _ROTATION.rotated_at,
            "--rotation-ref",
            "SEC-999",
        ],
    )
    assert refused.exit_code == 2
    assert "do not match the archived report" in refused.output
    assert not (tmp_path / "should-not-exist.bak").exists()


def test_cli_apply_echoes_the_rotation_record_it_used(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db = str(tmp_path / "store.db")
    report_path = tmp_path / "dry-run.json"
    store.connection.close()

    dry = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--dry-run",
            "--db",
            db,
            "--out",
            str(report_path),
            "--rotated-by",
            _ROTATION.rotated_by,
            "--rotated-at",
            _ROTATION.rotated_at,
            "--rotation-ref",
            _ROTATION.reference,
        ],
    )
    assert dry.exit_code == 0, dry.output

    applied = runner.invoke(
        app,
        [
            "dead-letter",
            "scrub",
            "--apply",
            "--db",
            db,
            "--report",
            str(report_path),
            "--backup",
            str(tmp_path / "pre-scrub.bak"),
            "--rotated-by",
            _ROTATION.rotated_by,
            "--rotated-at",
            _ROTATION.rotated_at,
            "--rotation-ref",
            _ROTATION.reference,
        ],
    )
    assert applied.exit_code == 0, applied.output
    payload = json.loads(applied.output)
    assert payload["rotation"]["reference"] == _ROTATION.reference
    assert payload["rotation"]["rotated_by"] == _ROTATION.rotated_by
    assert payload["rows_rewritten"] == 1


def test_second_connection_cannot_write_inside_the_exclusive_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-lock window must fail an outside writer, not race it."""

    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db_path = tmp_path / "store.db"
    report = dead_letter_scrub.dry_run(store, rotation=_ROTATION)

    # The pre-backup check is call 1; the in-lock re-check is call 2. Probe on 2.
    real_dry_run = dead_letter_scrub.dry_run
    calls = {"n": 0}
    attempts: list[str] = []

    def dry_run_with_probe(store_, *, rotation=None):
        calls["n"] += 1
        result = real_dry_run(store_, rotation=rotation)
        if calls["n"] == 2:
            other = sqlite3.connect(db_path, timeout=0.05)
            try:
                other.execute(
                    "INSERT INTO ingestion_dead_letter"
                    " (run_id, source, entity_id, error, created_at)"
                    " VALUES ('intruder', 'intruder', 'ACME', 'outside write',"
                    " '2026-01-01T00:00:00Z')"
                )
                attempts.append("write succeeded")
            except sqlite3.OperationalError as exc:
                attempts.append(f"intruder write rejected: {exc}")
            finally:
                other.close()
        return result

    monkeypatch.setattr(dead_letter_scrub, "dry_run", dry_run_with_probe)
    applied = apply_scrub(
        store, report=report, rotation=_ROTATION, backup_path=tmp_path / "pre.bak"
    )

    assert len(attempts) == 1, "the probe ran exactly once, inside the lock"
    assert "database is locked" in attempts[0], attempts
    assert applied.rows_rewritten == 1
    rows = store.connection.execute(
        "SELECT source FROM ingestion_dead_letter ORDER BY id"
    ).fetchall()
    assert [row["source"] for row in rows] == ["leaky"], "the outside write left no row"
    store.connection.close()


def test_apply_refuses_when_another_connection_holds_the_store(tmp_path: Path) -> None:
    """A live service holds the store; apply must refuse, not degrade."""

    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    db_path = tmp_path / "store.db"
    report = dead_letter_scrub.dry_run(store, rotation=_ROTATION)
    store.connection.execute("PRAGMA busy_timeout = 50")
    before = _errors(store)

    holder = sqlite3.connect(db_path, timeout=0.05)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute(
            "INSERT INTO ingestion_dead_letter"
            " (run_id, source, entity_id, error, created_at)"
            " VALUES ('held', 'held', 'ACME', 'held write', '2026-01-01T00:00:00Z')"
        )
        with pytest.raises(
            ValueError, match="could not acquire the store for the scrub"
        ):
            apply_scrub(
                store,
                report=report,
                rotation=_ROTATION,
                backup_path=tmp_path / "pre.bak",
            )
    finally:
        holder.rollback()
        holder.close()

    assert _errors(store) == before, "a refused apply writes nothing"
    store.connection.close()


_OPEN_TXN_TIMEOUT = 20

# Runs the refusal scenario in its own process: on the pre-guard code
# (`ac7f7010`) `backup()` blocks on a connection with a pending write, and an
# in-process test would hang the suite instead of failing.
_OPEN_TXN_PROBE = r"""
import json
import sys
from pathlib import Path

from janus.memory import dead_letter_scrub
from janus.memory.dead_letter_scrub import RotationRecord, apply_scrub, dry_run
from janus.memory.store import JanusStore

db = Path(sys.argv[1])
backup = Path(sys.argv[2])
stages = Path(sys.argv[3])
secret = "sk-" + "test" * 4


def stage(name):
    with stages.open("a", encoding="utf-8") as handle:
        handle.write(name + "\n")


real_backup = dead_letter_scrub.backup


def marked_backup(store, target, *, force=False):
    stage("backup-start")
    return real_backup(store, target, force=force)


dead_letter_scrub.backup = marked_backup

stage("seeding")
store = JanusStore(db)
store.connection.execute(
    "INSERT INTO ingestion_dead_letter"
    " (run_id, source, entity_id, error, created_at)"
    " VALUES ('probe', 'probe', 'ACME', ?, '2026-01-01T00:00:00Z')",
    ("boom api_key=" + secret,),
)
store.connection.commit()

stage("report")
report = dry_run(store, rotation=RotationRecord("op", "2026-01-01T00:00:00Z", "ROT-1"))

stage("pending-insert")
store.connection.execute(
    "INSERT INTO ingestion_dead_letter"
    " (run_id, source, entity_id, error, created_at)"
    " VALUES ('probe', 'probe', 'ACME', 'pending', '2026-01-01T00:00:00Z')",
)

stage("apply")
try:
    apply_scrub(store, report=report, rotation=report.rotation, backup_path=backup)
except ValueError as exc:
    stage("refused")
    print(json.dumps({
        "refused": str(exc),
        "in_transaction": bool(store.connection.in_transaction),
        "backup_exists": backup.exists(),
        "backup_journal_exists": backup.with_name(backup.name + "-journal").exists(),
        "stages": [line for line in stages.read_text().splitlines() if line],
    }))
    raise SystemExit(0)

print(json.dumps({"refused": None}))
raise SystemExit(3)
"""


def _probe_markers(path: Path) -> list[str]:
    """Read the probe's append-only stage sequence, oldest first."""

    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines() if line]


def test_apply_refuses_open_transaction_before_any_backup(tmp_path: Path) -> None:
    """The guard must refuse before backup(); a timeout names the stage that hung."""

    db = tmp_path / "store.db"
    backup = tmp_path / "pre-scrub.bak"
    stages = tmp_path / "stage.txt"
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "core"),
    }
    command = [
        sys.executable,
        "-c",
        _OPEN_TXN_PROBE,
        str(db),
        str(backup),
        str(stages),
    ]

    try:
        probe = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_OPEN_TXN_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired:
        markers = _probe_markers(stages)
        last = markers[-1] if markers else "not started"
        pytest.fail(
            f"open-transaction probe timed out after {_OPEN_TXN_TIMEOUT}s at stage "
            f"'{last}' (sequence: {markers}): the guard did not refuse before "
            "backup(). A hang here is a failure, not a flake (#203)"
        )

    assert probe.returncode == 0, probe.stderr
    payload = json.loads(probe.stdout)
    markers = _probe_markers(stages)
    assert payload["stages"] == markers, "the probe and the file disagree on the sequence"
    # The point of the sequence: a refusal at the entry never enters backup().
    # Without this line the test only proves that something raised.
    assert "backup-start" not in markers, f"backup() was entered: {markers}"
    assert markers[-1] == "refused", markers
    assert "open transaction" in payload["refused"], payload
    assert payload["in_transaction"] is True, "the refusal must not commit the caller's write"
    assert payload["backup_exists"] is False
    assert payload["backup_journal_exists"] is False
    assert not backup.exists()
    assert not Path(str(backup) + "-journal").exists()


def test_write_report_is_stable_json(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    first = write_report(report, tmp_path / "a.json").read_text()
    second = write_report(report, tmp_path / "b.json").read_text()
    assert first == second
    assert json.loads(first)["rotation"]["reference"] == _ROTATION.reference
    store.connection.close()
