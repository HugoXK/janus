"""Per-caller store isolation for the MCP surface (#574, #575).

The stdio transport is a trust boundary, but until now every caller opened the
same database: ``build_server`` resolved ``settings.database`` once and handed
it to every session. This module owns the two halves of closing that gap.

* The pure rule (#574): a caller id maps to ``<home>/callers/<id>/janus.db``,
  next to a ``caller.json`` that records the id as the operator wrote it. An id
  that would leave the callers directory, or that collides with an existing
  caller after slugging, is refused with a typed :class:`TenancyError` — never
  rewritten into a different directory.
* The wiring (#575): :func:`resolve_caller` turns the configured token into a
  ``Caller`` through the existing :class:`~janus.mcp.auth.TokenRegistry`, and
  :func:`record_server_start` appends the one audit row that says which store a
  server opened — by digest, so the location is auditable without the absolute
  path reaching the ledger.

Nothing here opens or migrates a store: :func:`caller_store_path` only creates
the caller directory, and a test asserts that no database file appears. The
caller's id is matched exactly against the recorded one, so ``Foo`` and ``foo``
are a collision rather than a silent share of the same database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union

from ..memory.audit import CHAIN_FORMAT_KEY
from ..memory.migrations import current_version
from .auth import AuditLedger, Caller, TokenRegistry, load_audit_max_rows

#: Per-caller stores are the default (#421). ``shared`` is the explicit escape
#: hatch for an install that wants one database; ``0``/``false``/``no``/``off``
#: are accepted aliases. An unset value means ``per-caller``.
ENV_ISOLATION = "JANUS_MCP_ISOLATION"
#: The token the caller presents; it is resolved once, at server construction.
ENV_CALLER_TOKEN = "JANUS_MCP_TOKEN"  # noqa: S105  # the variable name, not a secret

CALLER_ID_RULE = "^[a-z0-9][a-z0-9-]{0,63}$"
_CALLER_ID = re.compile(CALLER_ID_RULE)

CALLERS_DIRNAME = "callers"
METADATA_NAME = "caller.json"
STORE_NAME = "janus.db"

_TRUTHY = frozenset({"1", "true", "yes", "on", "per-caller"})
_FALSY = frozenset({"0", "false", "no", "off", "shared"})


class TenancyError(Exception):
    """A caller id, or the isolation switch, that cannot be honoured.

    Carries a stable ``code`` so a refusal is testable and an operator can act
    on it, and names the offending id: a caller that mistypes its id must be
    told which id was refused, not handed somebody else's store.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def isolation_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Read the isolation switch, defaulting to per-caller stores (#421).

    An unset variable means per-caller, because an opt-in isolation switch
    protects nobody who never sets it. ``shared`` (or ``0``/``false``/``no``/
    ``off``) is the explicit escape hatch; a typo must not silently pick a side
    and raises rather than defaulting to the weaker shared store.
    """

    source = os.environ if env is None else env
    raw = str(source.get(ENV_ISOLATION, "") or "").strip().lower()
    if raw == "":
        return True
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    raise TenancyError(
        "isolation_value_invalid",
        f"{ENV_ISOLATION}={raw!r} is not a boolean; use one of "
        f"{sorted(_TRUTHY)} or {sorted(_FALSY)}",
    )


def _validate_caller_id(caller_id: Any) -> str:
    """Return the slug for ``caller_id`` or raise ``caller_id_invalid``.

    The rule is applied to the lowercased id, and the slug used on disk is that
    lowercased id: the rule admits nothing but ``[a-z0-9-]``, so slugging cannot
    invent a different name. Casing is kept in ``caller.json`` instead, where it
    is compared exactly (see :func:`caller_store_path`).
    """

    if not isinstance(caller_id, str) or not caller_id:
        raise TenancyError(
            "caller_id_invalid",
            f"caller id {caller_id!r} must match {CALLER_ID_RULE}",
        )
    slug = caller_id.lower()
    if not _CALLER_ID.fullmatch(slug):
        raise TenancyError(
            "caller_id_invalid",
            f"caller id {caller_id!r} must match {CALLER_ID_RULE}",
        )
    return slug


def _read_recorded_id(metadata: Path, caller_id: str) -> str:
    try:
        payload = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: cannot read {metadata.name}: {exc}",
        ) from None
    recorded = payload.get("caller_id") if isinstance(payload, Mapping) else None
    if not isinstance(recorded, str) or not recorded:
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: {metadata.name} has no caller_id",
        )
    return recorded


def caller_store_target(home: Union[str, Path], caller_id: str) -> Path:
    """Resolve one caller to its store path **without creating anything**.

    The dry-run path of adoption (#421) must report where a store would land
    without leaving a directory behind, so this shares the validation and
    collision rules with :func:`caller_store_path` but never writes.
    """

    directory = Path(home) / CALLERS_DIRNAME / _validate_caller_id(caller_id)
    metadata = directory / METADATA_NAME
    if metadata.exists():
        recorded = _read_recorded_id(metadata, caller_id)
        if recorded != caller_id:
            raise TenancyError(
                "caller_id_collision",
                f"caller id {caller_id!r} collides with existing caller "
                f"{recorded!r}: both map to {directory.name!r}",
            )
    elif directory.exists():
        raise TenancyError(
            "caller_metadata_invalid",
            f"caller {caller_id!r}: {directory.name!r} exists without {METADATA_NAME}",
        )
    return directory / STORE_NAME


def caller_store_path(home: Union[str, Path], caller_id: str) -> Path:
    """Resolve one caller to its store path, creating the caller directory.

    Idempotent for the same id: a second call with the same spelling returns the
    same path. A different spelling that slugs to the same directory — ``Foo``
    after ``foo`` — is refused as ``caller_id_collision`` naming both ids,
    because two ids must never share one store. No database file is created
    here; opening the store is the wiring's job.
    """

    target = caller_store_target(home, caller_id)
    directory = target.parent
    metadata = directory / METADATA_NAME
    if not metadata.exists():
        directory.mkdir(parents=True, exist_ok=True)
        metadata.write_text(
            json.dumps({"caller_id": caller_id}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return target


def resolve_caller(
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Caller:
    """Authenticate the configured token once, or fail closed.

    A missing, unknown or expired token raises :class:`AuthorizationError` from
    the registry; there is no fallback to an anonymous identity and therefore no
    fallback to the shared store.
    """

    source = os.environ if env is None else env
    tokens = TokenRegistry.from_env(source)
    now = clock() if clock is not None else datetime.now(timezone.utc)
    return tokens.authenticate(source.get(ENV_CALLER_TOKEN), now)


def store_digest(store_path: Union[str, Path]) -> str:
    """First 12 hex of ``sha256`` over the resolved absolute store path.

    ``realpath`` rather than ``abspath``: the same store reached through a
    symlink must produce one digest, or the ``server.start`` row stops being a
    join key (#608 review F3).
    """

    absolute = os.path.realpath(str(store_path))
    return hashlib.sha256(absolute.encode("utf-8")).hexdigest()[:12]


def record_server_start(
    store: Any,
    caller_id: str,
    store_path: Union[str, Path],
    env: Optional[Mapping[str, str]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> str:
    """Append the single ``server.start`` row for one constructed server.

    The row carries the caller id and the store digest, never the token and
    never the absolute path: an operator can tell two servers apart and match a
    session to a store without the ledger becoming a map of the filesystem.
    """

    digest = store_digest(store_path)
    ledger = AuditLedger(store, max_rows=load_audit_max_rows(os.environ if env is None else env))
    ledger.append(
        recorded_at=clock() if clock is not None else datetime.now(timezone.utc),
        caller_id=caller_id,
        tool="server.start",
        decision="store_opened",
        detail=f"sha256:{digest}",
    )
    return digest


# ----------------------------------------------------------------------
# Adoption of the legacy single store (#421)
# ----------------------------------------------------------------------

ADOPT_TOOL = "tenant.adopt"
ADOPT_DECISION = "adopted"

#: A table name is the stable part of a copy-mismatch refusal, so it is named.
_AUDIT_GENESIS = "0" * 64


@dataclass(frozen=True)
class AdoptionPlan:
    """What adoption would do (``dry_run``) or did do.

    Counts are carried so the operator can see *what* was proven, not just that
    a copy exists; ``audit_head``/``chain_version`` are the two audit facts the
    proof compares.
    """

    caller_id: str
    source: str
    target: str
    dry_run: bool
    adopted: bool
    schema_version: int
    tables: dict[str, int]
    audit_head: str
    chain_version: int
    digest: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "caller_id": self.caller_id,
            "source": self.source,
            "target": self.target,
            "dry_run": self.dry_run,
            "adopted": self.adopted,
            "schema_version": self.schema_version,
            "tables": dict(self.tables),
            "rows": sum(self.tables.values()),
            "audit_head": self.audit_head,
            "chain_version": self.chain_version,
            "store_digest": self.digest,
        }


def _connect_readonly(path: Union[str, Path]) -> sqlite3.Connection:
    """Open *path* without the ability to create, migrate or write it."""

    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    names = [
        str(row["name"])
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    counts: dict[str, int] = {}
    for name in names:
        quoted = name.replace('"', '""')
        row = connection.execute(
            f'SELECT COUNT(*) FROM "{quoted}"'  # noqa: S608  # name comes from sqlite_master and is double-quote escaped; no caller text
        ).fetchone()
        counts[name] = int(row[0])
    return counts


def _audit_state(connection: sqlite3.Connection) -> tuple[str, int]:
    """``(head entry_hash, chain framing version)`` as the audit module defines it."""

    try:
        row = connection.execute(
            "SELECT entry_hash FROM audit_entry ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        row = None
    head = _AUDIT_GENESIS if row is None else str(row["entry_hash"])
    try:
        meta = connection.execute(
            "SELECT value FROM audit_meta WHERE key = ?", (CHAIN_FORMAT_KEY,)
        ).fetchone()
        version = 1 if meta is None else int(str(meta["value"]))
    except (sqlite3.Error, TypeError, ValueError):
        version = 1
    return head, version


def _copy_store(source: Union[str, Path], destination: Union[str, Path]) -> None:
    """Copy the SQLite database with the backup API, never by moving the file."""

    origin = _connect_readonly(source)
    target = sqlite3.connect(str(destination))
    try:
        origin.backup(target)
    finally:
        target.close()
        origin.close()


def _prove_copy(
    copy: Union[str, Path],
    expected_counts: Mapping[str, int],
    expected_schema: int,
    expected_head: str,
    expected_chain: int,
) -> None:
    """Raise ``tenant_copy_mismatch`` unless *copy* proves it equals the source.

    The first table whose count differs is named, including a table that is
    present on one side and absent on the other; a copy that dropped a table
    after the snapshot is exactly the corruption this catches.
    """

    try:
        connection = _connect_readonly(copy)
        try:
            counts = _table_counts(connection)
            schema = current_version(connection)
            head, chain = _audit_state(connection)
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise TenancyError(
            "tenant_copy_mismatch",
            f"the copy cannot be read as SQLite: {exc}",
        ) from None

    for name in sorted(set(expected_counts) | set(counts)):
        want = expected_counts.get(name)
        got = counts.get(name)
        if want != got:
            raise TenancyError(
                "tenant_copy_mismatch",
                f"table {name!r}: source has "
                f"{'no table' if want is None else want} row(s), copy has "
                f"{'no table' if got is None else got} row(s)",
            )
    if schema != expected_schema:
        raise TenancyError(
            "tenant_copy_mismatch",
            f"schema version: source has {expected_schema}, copy has {schema}",
        )
    if (head, chain) != (expected_head, expected_chain):
        raise TenancyError(
            "tenant_copy_mismatch",
            f"audit chain: source head {expected_head[:12]} v{expected_chain}, "
            f"copy head {head[:12]} v{chain}",
        )


def _discard_staged(path: Union[str, Path]) -> None:
    """Remove a staged copy and every SQLite sidecar it may have produced."""

    base = Path(path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{base}{suffix}").unlink(missing_ok=True)


def _finalize_copy(path: Union[str, Path]) -> None:
    """Fold a WAL copy into its main file so ``os.replace`` moves all of it."""

    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()
    base = Path(path)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{base}{suffix}").unlink(missing_ok=True)


def adopt_caller_store(
    home: Union[str, Path],
    caller_id: str,
    source: Union[str, Path],
    *,
    dry_run: bool = False,
    clock: Optional[Callable[[], datetime]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> AdoptionPlan:
    """Copy *source* into ``callers/<caller>/janus.db`` and prove the copy.

    Refusals are typed and happen before anything is written: an unknown caller
    id, a missing source, or a target that already carries a store. The copy is
    made under a temporary name, compared against the source table by table and
    audit-head by audit-head, and only then moved into place — so a failed proof
    leaves no caller store behind. The source is never moved or deleted.
    """

    target = caller_store_target(home, caller_id)
    if isinstance(source, str) and "://" in source:
        # A configured JANUS_DSN reaches adoption as its default source (#892).
        # Adoption copies an existing SQLite file, so a URL can never be one;
        # refuse it before Path() and keep the credential out of the detail.
        from ..config import _redacted_dsn

        raise TenancyError(
            "tenant_source_missing",
            f"no store at {_redacted_dsn(source)}: adoption copies an existing database",
        )
    source_path = Path(source).expanduser()
    if not source_path.is_file():
        raise TenancyError(
            "tenant_source_missing",
            f"no store at {source_path}: adoption copies an existing database",
        )
    if target.exists() and target.stat().st_size > 0:
        raise TenancyError(
            "tenant_target_exists",
            f"caller {caller_id!r} already has a store at {target}; "
            "adoption never overwrites",
        )

    try:
        origin = _connect_readonly(source_path)
        try:
            counts = _table_counts(origin)
            if "schema_migrations" not in counts:
                raise TenancyError(
                    "tenant_source_invalid",
                    f"{source_path} is a SQLite database but not a Janus store "
                    "(no schema_migrations table)",
                )
            schema = current_version(origin)
            head, chain = _audit_state(origin)
        finally:
            origin.close()
    except sqlite3.Error as exc:
        raise TenancyError(
            "tenant_source_invalid",
            f"{source_path} cannot be read as a SQLite store: {exc}",
        ) from None

    plan = AdoptionPlan(
        caller_id=caller_id,
        source=str(source_path),
        target=str(target),
        dry_run=dry_run,
        adopted=False,
        schema_version=schema,
        tables=counts,
        audit_head=head,
        chain_version=chain,
        digest=store_digest(target),
    )
    if dry_run:
        return plan

    home_path = Path(home)
    home_path.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        prefix=".tenant-adopt-", suffix=".db", dir=home_path
    )
    os.close(handle)
    staged = Path(temporary)
    try:
        _copy_store(source_path, staged)
        _prove_copy(staged, counts, schema, head, chain)
        _finalize_copy(staged)
        # Only after the proof: create the namespace metadata, then move the
        # verified bytes into the one path the server will open.
        caller_store_path(home, caller_id)
        if target.exists():
            target.unlink()
        os.replace(staged, target)
    except BaseException:
        _discard_staged(staged)
        raise

    from ..memory.store import open_store  # local: keep the MCP path import-light

    store = open_store(target)
    try:
        AuditLedger(
            store, max_rows=load_audit_max_rows(os.environ if env is None else env)
        ).append(
            recorded_at=clock() if clock is not None else datetime.now(timezone.utc),
            caller_id=caller_id,
            tool=ADOPT_TOOL,
            decision=ADOPT_DECISION,
            detail=f"sha256:{plan.digest}",
        )
    finally:
        store.close()

    return replace(plan, adopted=True)


def _describe_namespace(
    home: Union[str, Path], caller_id: str, active_caller: Optional[str]
) -> dict[str, Any]:
    try:
        target = caller_store_target(home, caller_id)
    except TenancyError as exc:
        return {
            "caller_id": caller_id,
            "path": None,
            "exists": False,
            "store_digest": None,
            "schema_version": None,
            "audit_head": None,
            "chain_version": None,
            "active": active_caller == caller_id,
            "error": exc.to_dict(),
        }

    exists = target.is_file() and target.stat().st_size > 0
    row: dict[str, Any] = {
        "caller_id": caller_id,
        "path": str(target),
        "exists": exists,
        "store_digest": store_digest(target),
        "schema_version": None,
        "audit_head": None,
        "chain_version": None,
        "active": active_caller == caller_id,
    }
    if not exists:
        return row
    try:
        connection = _connect_readonly(target)
        try:
            row["schema_version"] = current_version(connection)
            head, chain = _audit_state(connection)
            row["audit_head"] = head
            row["chain_version"] = chain
        finally:
            connection.close()
    except sqlite3.Error as exc:
        row["error"] = {"code": "tenant_store_unreadable", "detail": str(exc)}
    return row


def tenant_namespaces(
    home: Union[str, Path], active_caller: Optional[str] = None
) -> list[dict[str, Any]]:
    """Every caller namespace on disk, sorted by id.

    A directory without ``caller.json`` is reported with an error rather than
    skipped: a store an operator cannot attribute is a finding, not noise.
    """

    root = Path(home) / CALLERS_DIRNAME
    if not root.is_dir():
        return []
    rows = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        metadata = entry / METADATA_NAME
        caller_id = entry.name
        if metadata.is_file():
            try:
                caller_id = _read_recorded_id(metadata, caller_id)
            except TenancyError:
                pass
        rows.append(_describe_namespace(home, caller_id, active_caller))
    return rows


def tenant_status(
    home: Union[str, Path], caller_id: str, active_caller: Optional[str] = None
) -> dict[str, Any]:
    """One namespace, including the documented first-run "no store yet" state."""

    _validate_caller_id(caller_id)
    return _describe_namespace(home, caller_id, active_caller)
