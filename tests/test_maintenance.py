from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

from datetime import datetime, timezone

import pytest

from typer.testing import CliRunner

from janus.cli import app
from janus.memory import maintenance
from janus.memory.maintenance import (
    CONTROL_PLANE_TABLES,
    BackupError,
    ParkedSidecarError,
    RestoreError,
    _table_names,
    backup,
    integrity_check,
    restore,
    stats,
    vacuum,
    verify_backup,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

runner = CliRunner()


def _seed(path) -> JanusStore:
    store = JanusStore(path)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store.insert_observation(
        Observation(
            id="news",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=as_of,
            value={"title": "story"},
            raw_hash="hash",
        )
    )
    ThesisTracker(store).create(entity_id="ACME", statement="x", horizon="1M", as_of=as_of)
    return store


def test_integrity_and_stats(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    assert integrity_check(store).ok is True
    payload = stats(store)
    assert payload["rows"]["observation"] == 1
    assert payload["rows"]["thesis"] == 1
    assert payload["total_rows"] == 2
    assert payload["bytes"] > 0
    vacuum(store)


def test_backup_is_a_complete_store(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    restored = JanusStore(target)
    assert integrity_check(restored).ok is True
    assert stats(restored)["total_rows"] == 2
    assert restored.get_observation("news") is not None


def test_db_cli_check_stats_backup(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    checked = runner.invoke(app, ["db", "check", "--json"])
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.output)["ok"] is True

    counted = runner.invoke(app, ["db", "stats", "--json"])
    assert counted.exit_code == 0, counted.output
    assert json.loads(counted.output)["total_rows"] == 2

    target = tmp_path / "backup.db"
    saved = runner.invoke(app, ["db", "backup", str(target)])
    assert saved.exit_code == 0, saved.output
    assert target.exists()


def test_integrity_check_reports_a_corrupt_database(tmp_path) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    # truncate the file so SQLite cannot read the schema/pages back
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])

    report = integrity_check(str(path))
    assert report.ok is False
    assert report.integrity  # a reason is reported, not an exception

    checked = runner.invoke(app, ["db", "check", "--db", str(path), "--json"])
    assert checked.exit_code == 1
    payload = json.loads(checked.output)
    assert payload["ok"] is False
    assert payload["integrity"]


def test_backup_refuses_to_overwrite_without_force(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_text("not a database")

    try:
        backup(store, target)
    except FileExistsError as exc:
        assert "already exists" in str(exc)
    else:  # pragma: no cover - the assertion below is the contract
        raise AssertionError("backup overwrote an existing file without force")

    backup(store, target, force=True)
    restored = JanusStore(target)
    assert integrity_check(restored).ok is True


def test_stats_derives_tables_from_the_schema(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    payload = stats(store)
    assert "audit_entry" in payload["rows"]
    assert payload["rows"]["audit_entry"] == 0


def test_vacuum_rejects_an_open_transaction(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    store.connection.execute("BEGIN")
    try:
        with pytest.raises(RuntimeError, match="open transaction"):
            vacuum(store)
    finally:
        store.connection.rollback()


def test_db_cli_vacuum(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    monkeypatch.setenv("JANUS_DB", str(path))
    result = runner.invoke(app, ["db", "vacuum"])
    assert result.exit_code == 0, result.output
    assert "vacuum complete" in result.output


def test_db_commands_open_encrypted_stores_through_the_loader(tmp_path) -> None:
    import base64

    db = tmp_path / "encrypted.db"
    key = base64.b64encode(b"m" * 32).decode("ascii")
    env = {"JANUS_MASTER_KEY": key}

    initialized = runner.invoke(app, ["keys", "init", "--db", str(db)], env=env)
    assert initialized.exit_code == 0, initialized.output

    stats_result = runner.invoke(app, ["db", "stats", "--db", str(db), "--json"], env=env)
    assert stats_result.exit_code == 0, stats_result.output
    assert json.loads(stats_result.output)["exists"] is True

    vacuumed = runner.invoke(app, ["db", "vacuum", "--db", str(db)], env=env)
    assert vacuumed.exit_code == 0, vacuumed.output

    saved = runner.invoke(
        app, ["db", "backup", str(tmp_path / "encrypted-backup.db"), "--db", str(db)], env=env
    )
    assert saved.exit_code == 0, saved.output

    denied = runner.invoke(app, ["db", "stats", "--db", str(db)], env={"JANUS_MASTER_KEY": ""})
    assert denied.exit_code == 1
    combined = denied.output + getattr(denied, "stderr", "")
    assert "error [key_missing]" in combined
    assert "Traceback" not in combined


def test_control_plane_tables_is_the_single_source_of_the_exclusion(
    tmp_path, monkeypatch
) -> None:
    store = _seed(tmp_path / "janus.db")
    connection = store.connection
    connection.execute("CREATE TABLE zz_control_probe (k TEXT)")
    connection.execute("CREATE TABLE zz_research_probe (k TEXT)")
    connection.commit()

    # Without the constant, both new tables are ordinary tables.
    assert "zz_control_probe" in _table_names(connection)
    assert "zz_research_probe" in _table_names(connection)

    # Registering the control-plane table in the constant is enough: the SQL is
    # built from it, so the two cannot drift.
    monkeypatch.setattr(
        maintenance,
        "CONTROL_PLANE_TABLES",
        (*CONTROL_PLANE_TABLES, "zz_control_probe"),
    )
    names = _table_names(connection)
    assert "zz_control_probe" not in names
    assert "zz_research_probe" in names


def test_control_plane_tables_are_the_documented_set() -> None:
    assert CONTROL_PLANE_TABLES == (
        "schema_migrations",
        "audit_meta",
        "audit_event",
        # Migration 22 (#496): the durable prune counter and the prune guard.
        "mcp_audit_meta",
        "mcp_audit_prune_guard",
    )


def test_stats_does_not_count_control_plane_rows(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    before = stats(store)
    assert set(CONTROL_PLANE_TABLES).isdisjoint(before["rows"])

    store.connection.execute(
        "INSERT OR REPLACE INTO audit_meta(key, value) VALUES ('probe', '1')"
    )
    store.connection.execute(
        """
        INSERT INTO audit_event (event_key, seq, kind, ref_id)
        VALUES ('probe-key', 1, 'share', 'bundle-1')
        """
    )
    store.connection.commit()

    after = stats(store)
    assert after["total_rows"] == before["total_rows"] == 2
    assert "audit_meta" not in after["rows"]
    assert "audit_event" not in after["rows"]


def test_backup_never_opens_the_target_before_completion(tmp_path, monkeypatch) -> None:
    import sqlite3

    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    temporary = target.with_name(target.name + ".tmp")
    opened: list[str] = []
    real_connect = sqlite3.connect

    def tracking_connect(path, *args, **kwargs):
        opened.append(str(path))
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    backup(store, target)

    assert str(temporary) in opened
    assert str(target) not in opened
    assert not temporary.exists()
    assert integrity_check(target).ok is True


def test_interrupted_new_backup_leaves_no_target_or_temp(tmp_path, monkeypatch) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    temporary = target.with_name(target.name + ".tmp")

    def partial(destination, *args, **kwargs):
        destination.execute("CREATE TABLE fragment (x)")
        destination.commit()
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(store.connection, "backup", partial)
    with pytest.raises(RuntimeError, match="simulated crash"):
        backup(store, target)

    assert not target.exists()
    assert not temporary.exists()


def test_interrupted_forced_backup_keeps_the_previous_complete_file(tmp_path, monkeypatch) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    backup(store, target)
    before = target.read_bytes()

    def partial(destination, *args, **kwargs):
        destination.execute("CREATE TABLE fragment (x)")
        destination.commit()
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(store.connection, "backup", partial)
    with pytest.raises(RuntimeError, match="simulated crash"):
        backup(store, target, force=True)

    assert target.read_bytes() == before
    assert integrity_check(target).ok is True
    assert not target.with_name(target.name + ".tmp").exists()


def test_forced_backup_replaces_atomically(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_text("not a database")

    backup(store, target, force=True)

    restored = JanusStore(target)
    assert integrity_check(restored).ok is True
    assert stats(restored)["total_rows"] == 2
    assert not target.with_name(target.name + ".tmp").exists()


# --- #811: a backup is only a backup once it verifies and restores ---------


def test_verify_backup_reports_schema_and_integrity(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")

    report = verify_backup(target)

    assert report.ok is True
    assert report.integrity == ("ok",)
    assert report.foreign_key_errors == ()
    assert report.schema_version == store.schema_version
    assert report.code_schema_version >= report.schema_version
    assert report.future_schema is False
    assert report.bytes > 0
    assert report.path == str(target)


def test_verify_backup_is_read_only_and_deterministic(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    before = target.read_bytes()

    first = verify_backup(target).to_dict()
    second = verify_backup(target).to_dict()

    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert target.read_bytes() == before


def test_verify_backup_names_a_missing_file(tmp_path) -> None:
    report = verify_backup(tmp_path / "absent.db")

    assert report.ok is False
    assert report.integrity and "no such backup file" in report.integrity[0]
    assert report.bytes == 0


def test_verify_backup_names_a_truncated_file(tmp_path) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    data = path.read_bytes()
    broken = tmp_path / "broken.db"
    broken.write_bytes(data[: len(data) // 2])

    report = verify_backup(broken)

    assert report.ok is False
    assert report.integrity
    assert report.schema_version == 0
    assert report.bytes == broken.stat().st_size


def test_restore_writes_a_verified_copy(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    restored_path = tmp_path / "restored.db"

    payload = restore(target, restored_path)

    assert payload["ok"] is True
    assert payload["schema_version"] == store.schema_version
    assert payload["bytes"] == restored_path.stat().st_size
    restored = JanusStore(restored_path)
    assert stats(restored)["total_rows"] == 2
    assert restored.get_observation("news") is not None
    temporary = restored_path.with_name(restored_path.name + ".restore.tmp")
    assert not temporary.exists()
    # The copy's own sidecars belong to no database once it is renamed away.
    assert not temporary.with_name(temporary.name + "-wal").exists()
    assert not temporary.with_name(temporary.name + "-shm").exists()


def test_restore_refuses_a_corrupt_backup_and_leaves_the_target_untouched(
    tmp_path,
) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    data = target.read_bytes()
    target.write_bytes(data[: len(data) // 2])
    destination = tmp_path / "live.db"
    destination.write_bytes(b"keep me")
    before = destination.read_bytes()

    with pytest.raises(RestoreError, match="failed verification"):
        restore(target, destination, force=True)

    assert destination.read_bytes() == before
    assert not destination.with_name(destination.name + ".restore.tmp").exists()


def test_restore_refuses_an_existing_target_without_force(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"keep me")

    with pytest.raises(RestoreError, match="already exists"):
        restore(target, destination)

    assert destination.read_bytes() == b"keep me"


def test_restore_refuses_the_backup_as_its_own_target(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")

    with pytest.raises(RestoreError, match="same file"):
        restore(target, target, force=True)


def test_restore_refuses_a_directory_target(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    directory = tmp_path / "store-dir"
    directory.mkdir()

    with pytest.raises(RestoreError, match="is a directory"):
        restore(target, directory, force=True)


def test_db_cli_verify_and_restore(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    monkeypatch.setenv("JANUS_DB", str(path))
    target = tmp_path / "backup.db"
    saved = runner.invoke(app, ["db", "backup", str(target)])
    assert saved.exit_code == 0, saved.output

    verified = runner.invoke(app, ["db", "verify", str(target), "--json"])
    assert verified.exit_code == 0, verified.output
    payload = json.loads(verified.output)
    assert payload["ok"] is True
    assert payload["future_schema"] is False

    destination = tmp_path / "restored.db"
    restored = runner.invoke(
        app, ["db", "restore", str(target), "--to", str(destination), "--json"]
    )
    assert restored.exit_code == 0, restored.output
    assert json.loads(restored.output)["ok"] is True
    assert JanusStore(destination).get_observation("news") is not None


def test_db_cli_verify_exits_one_on_a_corrupt_backup(tmp_path) -> None:
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database at all")

    checked = runner.invoke(app, ["db", "verify", str(broken), "--json"])

    assert checked.exit_code == 1
    assert json.loads(checked.output)["ok"] is False


def test_db_cli_restore_refuses_a_corrupt_backup(tmp_path) -> None:
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database at all")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"keep me")

    restored = runner.invoke(
        app,
        ["db", "restore", str(broken), "--to", str(destination), "--force"],
    )

    assert restored.exit_code == 1
    assert destination.read_bytes() == b"keep me"


def test_restore_refuses_a_backup_from_a_newer_schema(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    raw = sqlite3.connect(target)
    raw.execute(
        "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
        (store.schema_version + 1, "future", "2026-01-01T00:00:00Z"),
    )
    raw.commit()
    raw.close()

    report = verify_backup(target)
    assert report.ok is True
    assert report.future_schema is True

    with pytest.raises(RestoreError, match="newer than this build"):
        restore(target, tmp_path / "live.db")


def test_forced_backup_removes_stale_wal_sidecars(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_bytes(b"old database")
    target.with_name(target.name + "-wal").write_bytes(b"stale wal")
    target.with_name(target.name + "-shm").write_bytes(b"stale shm")

    backup(store, target, force=True)

    assert not target.with_name(target.name + "-wal").exists()
    assert not target.with_name(target.name + "-shm").exists()
    restored = JanusStore(target)
    assert stats(restored)["total_rows"] == 2


def test_restore_removes_stale_wal_sidecars(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"old database")
    destination.with_name(destination.name + "-wal").write_bytes(b"stale wal")
    destination.with_name(destination.name + "-shm").write_bytes(b"stale shm")

    restore(target, destination, force=True)

    assert not destination.with_name(destination.name + "-wal").exists()
    assert not destination.with_name(destination.name + "-shm").exists()
    restored = JanusStore(destination)
    assert restored.get_observation("news") is not None


def test_a_failed_replace_keeps_the_destination_and_its_wal(
    tmp_path, monkeypatch
) -> None:
    """A reported failure must not eat the destination's committed WAL tail."""

    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"old database")
    wal = destination.with_name(destination.name + "-wal")
    wal.write_bytes(b"committed tail")

    real_replace = maintenance.os.replace

    def _refuse_the_main_file(src, dst, *args, **kwargs):
        if Path(dst) == destination:
            raise PermissionError("replace refused")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(maintenance.os, "replace", _refuse_the_main_file)
    with pytest.raises(PermissionError, match="replace refused"):
        restore(target, destination, force=True)

    assert destination.read_bytes() == b"old database"
    assert wal.read_bytes() == b"committed tail"
    assert not destination.with_name(destination.name + "-wal" + ".replace.held").exists()
    assert not destination.with_name(destination.name + "-shm" + ".replace.held").exists()
    assert not destination.with_name(destination.name + ".restore.tmp").exists()


def test_restore_keeps_the_backup_file_mode(tmp_path) -> None:
    """A private backup must not make the restored store readable by others."""

    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    destination = tmp_path / "live.db"
    restore(target, destination, force=True)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert JanusStore(destination).get_observation("news") is not None


def test_restore_floors_a_loose_backup_mode(tmp_path) -> None:
    """A 0o644 backup (an old dump, a loose umask, a copied file) restores 0o600."""

    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    os.chmod(target, 0o644)

    destination = tmp_path / "live.db"
    restore(target, destination, force=True)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert JanusStore(destination).get_observation("news") is not None


def test_backup_and_restore_create_private_directories(tmp_path) -> None:
    """A directory this code creates for a dump or a restore is not world-walkable."""

    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "dumps" / "backup.db")
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700

    destination = tmp_path / "live" / "janus.db"
    restore(target, destination, force=True)
    assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o700
    assert JanusStore(destination).get_observation("news") is not None


def test_backup_refuses_the_live_store_as_its_own_target(tmp_path) -> None:
    path = tmp_path / "janus.db"
    store = _seed(path)

    with pytest.raises(BackupError, match="live store"):
        backup(store, path)

    assert store.get_observation("news") is not None


def test_db_cli_backup_refuses_the_live_store_as_its_own_target(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    monkeypatch.setenv("JANUS_DB", str(path))

    saved = runner.invoke(app, ["db", "backup", str(path)])

    assert saved.exit_code == 1
    assert "live store" in saved.output
    assert JanusStore(path).get_observation("news") is not None


def test_verify_backup_refuses_an_empty_file(tmp_path) -> None:
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")

    report = verify_backup(empty)

    assert report.ok is False
    assert report.bytes == 0
    assert "empty" in " ".join(report.integrity)
    result = runner.invoke(app, ["db", "verify", str(empty), "--json"])
    assert result.exit_code == 1


def test_verify_backup_refuses_a_schema_less_database(tmp_path) -> None:
    path = tmp_path / "blank.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE loose (x)")
    connection.commit()
    connection.close()

    report = verify_backup(path)

    assert report.schema_version == 0
    assert report.ok is False
    assert "no Janus schema" in " ".join(report.integrity)


def test_restore_refuses_an_empty_backup_and_keeps_the_destination(tmp_path) -> None:
    live = tmp_path / "live.db"
    seeded = _seed(live)
    seeded.close()
    before = live.read_bytes()
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")

    with pytest.raises(RestoreError) as excinfo:
        restore(empty, live, force=True)

    assert "empty" in str(excinfo.value)
    assert live.read_bytes() == before
    assert JanusStore(live).get_observation("news") is not None


def test_foreign_key_violations_are_reported_not_a_traceback(tmp_path) -> None:
    path = tmp_path / "fk.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
        "CREATE TABLE child (id INTEGER PRIMARY KEY, p INTEGER REFERENCES parent(id));"
        "INSERT INTO child VALUES (1, 99);"
    )
    connection.commit()
    connection.close()

    report = integrity_check(path)

    assert report.ok is False
    assert len(report.foreign_key_errors) == 1
    assert report.foreign_key_errors[0]["table"] == "child"
    assert report.foreign_key_errors[0]["parent"] == "parent"


def test_a_failed_sidecar_park_restores_the_ones_already_held(
    tmp_path, monkeypatch
) -> None:
    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_bytes(b"old database")
    wal = target.with_name(target.name + "-wal")
    shm = target.with_name(target.name + "-shm")
    wal.write_bytes(b"committed tail")
    shm.write_bytes(b"stale shm")

    # Fail only the -shm rename, so the -wal has already been moved aside when
    # the second park fails and has to be put back.
    real_replace = maintenance.os.replace

    def _refuse_the_shm_park(source, destination):
        if Path(source) == shm:
            raise PermissionError("sidecar park refused")
        return real_replace(source, destination)

    monkeypatch.setattr(maintenance.os, "replace", _refuse_the_shm_park)

    with pytest.raises(PermissionError, match="sidecar park refused"):
        backup(store, target, force=True)

    assert target.read_bytes() == b"old database"
    assert wal.read_bytes() == b"committed tail"
    assert not target.with_name(target.name + "-wal" + ".replace.held").exists()
    assert shm.read_bytes() == b"stale shm"


def test_a_stale_held_sidecar_is_refused_not_overwritten(tmp_path) -> None:
    """The only copy of a destination WAL tail must not be renamed over."""

    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_bytes(b"old database")
    wal = target.with_name(target.name + "-wal")
    wal.write_bytes(b"fresh tail")
    held = target.with_name(target.name + "-wal" + ".replace.held")
    held.write_bytes(b"STALE-COMMITTED-TAIL-FROM-A-CRASHED-REPLACE")

    with pytest.raises(ParkedSidecarError, match="interrupted replace"):
        backup(store, target, force=True)

    assert held.read_bytes() == b"STALE-COMMITTED-TAIL-FROM-A-CRASHED-REPLACE"
    assert wal.read_bytes() == b"fresh tail"
    assert target.read_bytes() == b"old database"


def test_restore_refuses_a_stale_held_sidecar(tmp_path) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"old database")
    destination.with_name(destination.name + "-wal").write_bytes(b"fresh tail")
    held = destination.with_name(destination.name + "-wal" + ".replace.held")
    held.write_bytes(b"STALE-COMMITTED-TAIL-FROM-A-CRASHED-REPLACE")

    with pytest.raises(ParkedSidecarError, match="interrupted replace"):
        restore(target, destination, force=True)

    assert held.read_bytes() == b"STALE-COMMITTED-TAIL-FROM-A-CRASHED-REPLACE"
    assert destination.read_bytes() == b"old database"
    assert not destination.with_name(destination.name + ".restore.tmp").exists()


def test_a_refused_shm_park_puts_the_wal_back(tmp_path) -> None:
    """A stale held ``-shm`` must not strand the ``-wal`` it already parked.

    The ``-wal`` is the destination's committed tail, so a refusal discovered
    only after it moved aside has to leave both sidecars where the caller found
    them: no refusal may change the destination in any way.
    """

    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"old database")
    wal = destination.with_name(destination.name + "-wal")
    shm = destination.with_name(destination.name + "-shm")
    wal.write_bytes(b"fresh tail")
    shm.write_bytes(b"fresh shm")
    held = destination.with_name(destination.name + "-shm" + ".replace.held")
    held.write_bytes(b"STALE-SHM-FROM-A-CRASHED-REPLACE")

    with pytest.raises(ParkedSidecarError, match="interrupted replace"):
        restore(target, destination, force=True)

    # Both sidecars are back, and none of them is left in a held name.
    assert wal.read_bytes() == b"fresh tail"
    assert shm.read_bytes() == b"fresh shm"
    assert held.read_bytes() == b"STALE-SHM-FROM-A-CRASHED-REPLACE"
    assert not destination.with_name(destination.name + "-wal" + ".replace.held").exists()
    assert destination.read_bytes() == b"old database"
    assert not destination.with_name(destination.name + ".restore.tmp").exists()


def test_a_failed_backup_replace_leaves_no_readable_copy(tmp_path, monkeypatch) -> None:
    """A replace that fails leaves no full-store temp for anyone to read."""

    store = _seed(tmp_path / "janus.db")
    target = tmp_path / "backup.db"
    target.write_bytes(b"old database")
    temporary = target.with_name(target.name + ".tmp")
    seen: dict[str, int | bool] = {}

    def _refuse_the_replace(temp, path):
        seen["mode"] = stat.S_IMODE(temp.stat().st_mode)
        seen["exists_at_replace"] = temp.exists()
        raise PermissionError("replace refused")

    monkeypatch.setattr(maintenance, "_replace_main_file", _refuse_the_replace)

    with pytest.raises(PermissionError, match="replace refused"):
        backup(store, target, force=True)

    assert seen == {"mode": 0o600, "exists_at_replace": True}
    assert target.read_bytes() == b"old database"
    assert not temporary.exists()
    assert not temporary.with_name(temporary.name + "-wal").exists()
    assert not temporary.with_name(temporary.name + "-shm").exists()


def test_db_cli_backup_failure_is_a_message_not_a_traceback(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "janus.db"
    _seed(path).close()
    monkeypatch.setenv("JANUS_DB", str(path))
    directory = tmp_path / "adir"
    directory.mkdir()

    result = runner.invoke(app, ["db", "backup", str(directory), "--force"])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "backup failed" in result.output
    assert not directory.with_name(directory.name + ".tmp").exists()


def test_a_failed_unpark_does_not_mask_the_replace_error(tmp_path, monkeypatch) -> None:
    store = _seed(tmp_path / "janus.db")
    target = backup(store, tmp_path / "backup.db")
    destination = tmp_path / "live.db"
    destination.write_bytes(b"old database")
    wal = destination.with_name(destination.name + "-wal")
    wal.write_bytes(b"committed tail")

    real_replace = maintenance.os.replace

    def _refuse(src, dst):
        if Path(dst) == destination:
            raise PermissionError("replace refused")
        if Path(dst) == wal:
            raise PermissionError("unpark refused")
        return real_replace(src, dst)

    monkeypatch.setattr(maintenance.os, "replace", _refuse)

    with pytest.raises(PermissionError, match="replace refused"):
        restore(target, destination, force=True)

    assert destination.read_bytes() == b"old database"
    held = destination.with_name(destination.name + "-wal" + ".replace.held")
    # The payload is still the only copy of the tail, so it stays at the held
    # path rather than being dropped while the unpark is broken.
    assert held.read_bytes() == b"committed tail"
    assert not wal.exists()

