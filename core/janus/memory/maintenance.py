from __future__ import annotations

import os
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Union

from .migrations import LATEST_VERSION, current_version
from .store import JanusStore

StoreOrPath = Union[JanusStore, str, Path]


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    integrity: tuple[str, ...]
    foreign_key_errors: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BackupReport:
    """What a backup file is, checked read-only and without migrating it."""

    path: str
    bytes: int
    schema_version: int
    code_schema_version: int
    future_schema: bool
    integrity: tuple[str, ...]
    foreign_key_errors: tuple[dict[str, Any], ...]
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BackupError(RuntimeError):
    """A backup target would destroy the store it is copying from."""


class RestoreError(RuntimeError):
    """A backup cannot be verified, or the destination cannot be replaced."""


class ParkedSidecarError(RestoreError):
    """A replace would overwrite a sidecar an interrupted replace left parked."""


def _store_path(target: StoreOrPath) -> str:
    if isinstance(target, JanusStore):
        return target.path
    return str(target)


def _read_only_connection(path: str) -> sqlite3.Connection:
    """Open an existing database read-only, without applying migrations."""

    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def integrity_check(target: StoreOrPath) -> IntegrityReport:
    """Run SQLite integrity and foreign-key checks without mutating anything.

    A corrupt file must produce ``ok=False``, not an exception: the check opens
    a read-only raw connection and never applies migrations, because migrating a
    damaged database is exactly the state this command exists to diagnose.
    """

    path = _store_path(target)
    if path == ":memory:":
        if not isinstance(target, JanusStore):
            return IntegrityReport(
                ok=False,
                integrity=("in-memory database requires a JanusStore",),
                foreign_key_errors=(),
            )
        with target.locked():
            return _run_pragmas(target.connection)

    try:
        connection = _read_only_connection(path)
    except sqlite3.Error as exc:
        return IntegrityReport(
            ok=False,
            integrity=(f"cannot open database: {exc}",),
            foreign_key_errors=(),
        )
    try:
        return _run_pragmas(connection)
    except sqlite3.DatabaseError as exc:
        return IntegrityReport(
            ok=False,
            integrity=(str(exc),),
            foreign_key_errors=(),
        )
    finally:
        connection.close()


def _run_pragmas(connection: Any) -> IntegrityReport:
    integrity = [str(row[0]) for row in connection.execute("PRAGMA integrity_check").fetchall()]
    # A raw connection yields tuples, so the column names come from the cursor;
    # `dict(row)` raised TypeError and made foreign_key_errors unreachable.
    cursor = connection.execute("PRAGMA foreign_key_check")
    columns = [column[0] for column in cursor.description or ()]
    foreign_key_errors = [
        dict(zip(columns, row)) for row in cursor.fetchall()
    ]
    return IntegrityReport(
        ok=integrity == ["ok"] and not foreign_key_errors,
        integrity=tuple(integrity),
        foreign_key_errors=tuple(foreign_key_errors),
    )


SIDECAR_SUFFIXES = ("-wal", "-shm")
PARKED_SUFFIX = ".replace.held"


def _park_sidecars(path: Path) -> list[tuple[Path, Path]]:
    """Rename the ``-wal``/``-shm`` siblings aside, returning what moved.

    A WAL is replayed by page number, not by database identity, so an old
    sidecar must not survive next to a new main file. It is also the
    destination's committed tail, so it is only *held*, never deleted: a rename
    that fails has to put it back, and a rename that succeeds drops it.

    A held name that already exists is refused rather than overwritten: it is
    the only copy of a tail left by an interrupted replace, and ``os.replace``
    would destroy it without ever reading it back. A refusal after an earlier
    sidecar moved puts that one back, so a caller that reports a failed replace
    leaves the destination exactly as it found it — sidecars included.
    """

    parked: list[tuple[Path, Path]] = []
    try:
        for suffix in SIDECAR_SUFFIXES:
            sidecar = path.with_name(path.name + suffix)
            if not sidecar.exists():
                continue
            held = path.with_name(path.name + suffix + PARKED_SUFFIX)
            if held.exists():
                raise ParkedSidecarError(
                    f"a sidecar from an interrupted replace is still parked at "
                    f"{held}; move it aside (restore it by hand, or delete it "
                    f"once the destination is known good) before replacing {path}"
                )
            os.replace(sidecar, held)
            parked.append((sidecar, held))
    except BaseException:
        # A later sidecar was refused or failed to move: the earlier ones are
        # already held, so put them back before reporting the failed replace.
        # The refusal is the error the caller acts on, so it is what propagates.
        try:
            _unpark_sidecars(parked)
        except OSError:
            pass
        raise
    return parked


def _unpark_sidecars(parked: list[tuple[Path, Path]]) -> None:
    """Put held sidecars back after a replace that did not happen."""

    # Undo the parks in reverse, like a stack: the last sidecar moved is the
    # first one put back.
    for sidecar, held in reversed(parked):
        os.replace(held, sidecar)


def _drop_parked_sidecars(parked: list[tuple[Path, Path]]) -> None:
    """Discard held sidecars once the new main file is in place."""

    for _, held in parked:
        held.unlink(missing_ok=True)


def _drop_sidecars(path: Path) -> None:
    """Remove the ``-wal``/``-shm`` siblings of a scratch copy that is gone."""

    for suffix in SIDECAR_SUFFIXES:
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _replace_main_file(temporary: Path, path: Path) -> None:
    """Replace ``path`` with ``temporary`` without losing its sidecars.

    The order is: hold the sidecars, rename, then drop them. Any failure
    between the first and the last step restores the sidecars, so a caller that
    reports a failed replace leaves the destination exactly as it found it.
    """

    parked = _park_sidecars(path)
    try:
        os.replace(temporary, path)
    except BaseException:
        try:
            _unpark_sidecars(parked)
        except OSError:
            # Putting the payload back failed too. The rename error is what the
            # caller acts on, so it is the one that propagates; the held copy
            # stays where a later run refuses to overwrite it.
            pass
        raise
    _drop_parked_sidecars(parked)


def backup(store: JanusStore, target: Path, *, force: bool = False) -> Path:
    """Write a consistent SQLite backup, refusing to overwrite by default.

    The SQLite backup runs into a sibling ``.tmp`` file, and only a completed,
    closed copy is renamed onto ``target``. A crash mid-backup therefore leaves
    the target absent (or a previous complete file intact), never a readable
    partial database at the restore path.
    """

    path = Path(target)
    if store.path != ":memory:" and path.resolve() == Path(store.path).resolve():
        raise BackupError(f"backup target is the live store: {path}")
    if path.exists() and path.stat().st_size > 0 and not force:
        raise FileExistsError(
            f"backup target already exists: {path} (pass force=True to overwrite)"
        )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp")
    if temporary.exists():
        temporary.unlink()
    destination = sqlite3.connect(temporary)
    try:
        with store.locked():
            store.connection.backup(destination)
            destination.commit()
    except BaseException:
        destination.close()
        temporary.unlink(missing_ok=True)
        _drop_sidecars(temporary)
        raise
    destination.close()
    # The dump holds the whole store and sqlite3 creates it with 0o666, so a
    # temp that survives a failed replace must already be private: the rename
    # is not allowed to be the only step that floors the mode.
    os.chmod(temporary, 0o600)
    try:
        _replace_main_file(temporary, path)
    except BaseException:
        # A replace that failed leaves the full copy at <target>.tmp; keeping a
        # complete store there after telling the caller the backup failed is a
        # leak, not a retry aid, so it goes with the error.
        temporary.unlink(missing_ok=True)
        _drop_sidecars(temporary)
        raise
    return path


def _schema_version(path: Path) -> int:
    """The highest applied migration in a file, without running any of them."""

    try:
        connection = _read_only_connection(str(path))
    except sqlite3.Error:
        return 0
    try:
        return current_version(connection)
    except sqlite3.DatabaseError:
        return 0
    finally:
        connection.close()


def verify_backup(target: StoreOrPath) -> BackupReport:
    """Report whether *target* is a complete, openable Janus database.

    The check is read-only and never applies a migration: a backup from an
    older schema is still a valid backup (opening it later migrates), while a
    damaged page is exactly what this command exists to find. ``future_schema``
    marks a backup newer than this build can migrate, which is a refusal to
    restore rather than a corruption.
    """

    path = Path(_store_path(target))
    if not path.is_file():
        return BackupReport(
            path=str(path),
            bytes=0,
            schema_version=0,
            code_schema_version=LATEST_VERSION,
            future_schema=False,
            integrity=(f"no such backup file: {path}",),
            foreign_key_errors=(),
            ok=False,
        )
    report = integrity_check(path)
    schema_version = _schema_version(path)
    size = path.stat().st_size
    integrity = list(report.integrity)
    if size == 0:
        integrity.append("backup file is empty")
    elif schema_version == 0:
        integrity.append("backup has no Janus schema: no migration recorded")
    # SQLite treats a 0-byte file as a valid empty database, and a schema-less
    # file has nothing to restore, so integrity alone is not "complete".
    complete = size > 0 and schema_version > 0
    return BackupReport(
        path=str(path),
        bytes=size,
        schema_version=schema_version,
        code_schema_version=LATEST_VERSION,
        future_schema=schema_version > LATEST_VERSION,
        integrity=tuple(integrity),
        foreign_key_errors=report.foreign_key_errors,
        ok=report.ok and complete,
    )


def restore(
    target: StoreOrPath, destination: StoreOrPath, *, force: bool = False
) -> dict[str, Any]:
    """Replace *destination* with a verified copy of *target*.

    The backup is verified before the destination is touched, the copy is built
    in a sibling ``.restore.tmp`` and only renamed onto the destination after it
    verifies again, so a corrupt source or an interrupted copy leaves an existing
    destination byte-identical. The caller owns the live-store hazard: a store
    another process has open must be closed before its file is replaced.
    """

    source = Path(_store_path(target))
    dest = Path(_store_path(destination))
    if source.resolve() == dest.resolve():
        raise RestoreError(f"backup and restore target are the same file: {source}")
    if dest.exists() and dest.is_dir():
        raise RestoreError(f"restore target is a directory: {dest}")

    report = verify_backup(source)
    if not report.ok:
        why = "; ".join(report.integrity) or "integrity check failed"
        raise RestoreError(f"backup failed verification: {source} — {why}")
    if report.future_schema:
        raise RestoreError(
            f"backup schema {report.schema_version} is newer than this build's "
            f"{report.code_schema_version}: {source}; upgrade the code before "
            "restoring it"
        )

    if dest.exists() and dest.stat().st_size > 0 and not force:
        raise RestoreError(
            f"restore target already exists: {dest} (pass force=True to overwrite)"
        )

    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = dest.with_name(dest.name + ".restore.tmp")
    if temporary.exists():
        temporary.unlink()
    try:
        source_connection = _read_only_connection(str(source))
        try:
            copy_connection = sqlite3.connect(str(temporary))
            try:
                source_connection.backup(copy_connection)
                copy_connection.commit()
            finally:
                copy_connection.close()
        finally:
            source_connection.close()

        check = integrity_check(temporary)
        if not check.ok:
            why = "; ".join(check.integrity) or "integrity check failed"
            raise RestoreError(f"restored copy failed verification: {temporary} — {why}")
        # Floor the mode rather than copying the backup's bits: a backup written
        # under a loose umask, or copied around by hand, must not make the live
        # store group- or world-readable.
        os.chmod(temporary, 0o600)
        _replace_main_file(temporary, dest)
        # Opening the copy as a database lets SQLite leave its own -wal/-shm
        # beside the temporary path. They belong to no database once the main
        # file has moved, and a 0o644 sidecar next to a 0o600 store is a leak.
        _drop_sidecars(temporary)
    except BaseException:
        temporary.unlink(missing_ok=True)
        _drop_sidecars(temporary)
        raise

    return {
        "backup": str(source),
        "restored": str(dest),
        "bytes": dest.stat().st_size,
        "schema_version": report.schema_version,
        "integrity": list(report.integrity),
        "ok": True,
    }


def vacuum(store: JanusStore) -> None:
    """Reclaim space. VACUUM cannot run inside an open transaction."""

    with store.locked():
        if store.connection.in_transaction:
            raise RuntimeError("VACUUM requires no open transaction")
        store.connection.execute("VACUUM")
        store.connection.commit()


#: Tables that hold bookkeeping rows rather than research data.
#:
#: ``stats()`` reports research rows only, so counting these would inflate
#: ``total_rows`` without telling an operator anything about the corpus. The
#: set lives here, once: ``_table_names()`` builds its exclusion list from it,
#: and a test pins the two together, so a new control-plane table is added in
#: one place and cannot silently be counted as research data.
CONTROL_PLANE_TABLES: tuple[str, ...] = (
    "schema_migrations",
    "audit_meta",
    "audit_event",
    # Migration 22 keeps the durable prune counter and the prune guard here:
    # neither row is research data (#496).
    "mcp_audit_meta",
    "mcp_audit_prune_guard",
)


def _table_names(connection: Any) -> tuple[str, ...]:
    placeholders = ", ".join("?" for _ in CONTROL_PLANE_TABLES)
    rows = connection.execute(
        f"""
        SELECT name FROM sqlite_master
        WHERE type = 'table'
          AND name NOT LIKE 'sqlite_%'
          AND name NOT IN ({placeholders})
        ORDER BY name
        """,  # noqa: S608  # placeholders are ? markers; CONTROL_PLANE_TABLES is a constant
        CONTROL_PLANE_TABLES,
    ).fetchall()
    return tuple(str(row[0]) for row in rows)


def _quoted(name: str) -> str:
    """A SQLite identifier in double quotes, with embedded quotes doubled."""

    return '"' + name.replace('"', '""') + '"'


def stats(store: JanusStore) -> dict[str, Any]:
    with store.locked():
        counts = {
            table: int(
                store.connection.execute(
                    f"SELECT COUNT(*) FROM {_quoted(table)}"  # noqa: S608  # the name is double-quoted and comes from this store's sqlite_master
                ).fetchone()[0]
            )
            for table in _table_names(store.connection)
        }
    path = Path(store.path)
    return {
        "path": store.path,
        "exists": path.exists(),
        "bytes": path.stat().st_size if path.exists() else 0,
        "schema_version": store.schema_version,
        "rows": counts,
        "total_rows": sum(counts.values()),
    }
