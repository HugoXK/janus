from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.logging import redaction_rule_names
from janus.memory.dead_letter_scrub import (
    RotationRecord,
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

    assert applied.rows_to_rewrite == 1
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
    assert json.loads(applied.output)["rows_rewritten"] == 1
    assert backup_path.exists()
    with __import__("sqlite3").connect(db) as connection:
        error = connection.execute(
            "SELECT error FROM ingestion_dead_letter"
        ).fetchone()[0]
    assert _SECRET not in error
    assert "api_key=" in error


def test_write_report_is_stable_json(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _seed(store, [("leaky", "boom api_key=" + _SECRET)])
    report = dry_run(store, rotation=_ROTATION)
    first = write_report(report, tmp_path / "a.json").read_text()
    second = write_report(report, tmp_path / "b.json").read_text()
    assert first == second
    assert json.loads(first)["rotation"]["reference"] == _ROTATION.reference
    store.connection.close()
