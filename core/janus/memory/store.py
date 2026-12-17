from __future__ import annotations

import functools
import json
from contextlib import contextmanager
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from .backends import Row, resolve_backend, upsert_clause
from .encryption import KeyManager, KeyMissingError, Sealer, field_context, load_master_key
from .migrations import apply_migrations, current_version
from .models import (
    Observation,
    ObservationKind,
    Outcome,
    Persona,
    Prediction,
    Review,
    Thesis,
    ThesisStatus,
    as_of_stamp,
)


_MISSING = object()

_OBSERVATION_COLUMNS = (
    "id",
    "entity_id",
    "kind",
    "source",
    "published_at",
    "observed_at",
    "valid_from",
    "valid_to",
    "value",
    "unit",
    "confidence",
    "raw_hash",
    "raw_uri",
    "snapshot_id",
)


class SqlTranslationError(ValueError):
    """A statement the qmark-to-format translator refuses to guess at (#872)."""

    code = "sql_translate_failed"

    def __init__(self, sql: str, detail: str) -> None:
        self.statement = sql[:80]
        super().__init__(
            f"sql_translate_failed: cannot translate {detail}: {self.statement!r}"
        )


def _translate_qmark(sql: str) -> str:
    """Rewrite ``?`` placeholders to ``%s``, skipping literals and comments."""

    if "?" not in sql:
        return sql
    out: list[str] = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char in ("'", '"'):
            end = index + 1
            while end < len(sql):
                if sql[end] == char:
                    if end + 1 < len(sql) and sql[end + 1] == char:
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            else:
                raise SqlTranslationError(sql, "unterminated quoted text")
            out.append(sql[index:end])
            index = end
        elif sql.startswith("--", index):
            end = sql.find("\n", index)
            end = len(sql) if end == -1 else end
            out.append(sql[index:end])
            index = end
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end == -1:
                raise SqlTranslationError(sql, "unterminated comment")
            out.append(sql[index : end + 2])
            index = end + 2
        elif char == "?":
            out.append("%s")
            index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


class _RowCursor:
    """Cursor proxy that turns plain tuple rows into name+position rows."""

    def __init__(self, cursor: Any, row_factory) -> None:
        self._cursor = cursor
        self._row_factory = row_factory
        self._description = getattr(cursor, "description", None)

    def _wrap(self, row: Any) -> Any:
        if isinstance(row, tuple):
            return self._row_factory(self._description, row)
        return row

    def fetchone(self):
        row = self._cursor.fetchone()
        return None if row is None else self._wrap(row)

    def fetchmany(self, size: int | None = None):
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        return [self._wrap(row) for row in rows]

    def fetchall(self):
        return [self._wrap(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        return (self._wrap(row) for row in self._cursor)

    def __enter__(self):
        self._cursor.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._cursor.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._cursor, name)


class _LockedConnection:
    """Serialize one connection and translate its SQL to the backend dialect."""

    def __init__(
        self,
        connection: Any,
        lock: threading.RLock,
        *,
        paramstyle: str = "qmark",
        row_factory=Row,
    ) -> None:
        if paramstyle not in {"qmark", "format"}:
            raise ValueError(
                f"unsupported paramstyle {paramstyle!r}; expected qmark or format"
            )
        self._connection = connection
        self._lock = lock
        self.paramstyle = paramstyle
        self._row_factory = row_factory

    def _prepare(self, sql: str) -> str:
        return _translate_qmark(sql) if self.paramstyle == "format" else sql

    def execute(self, sql: str, params: Any = _MISSING, **kwargs):
        statement = self._prepare(sql)
        with self._lock:
            args = (statement,) if params is _MISSING else (statement, params)
            cursor = self._connection.execute(*args, **kwargs)
            return _RowCursor(cursor, self._row_factory)

    def executemany(self, sql: str, seq_of_params: Any, **kwargs):
        statement = self._prepare(sql)
        with self._lock:
            run_many = getattr(self._connection, "executemany", None)
            if callable(run_many):
                cursor = run_many(statement, seq_of_params, **kwargs)
            else:
                # psycopg connection objects have no executemany; cursor-style
                # drivers do. Run inside the same lock and transaction.
                rows = list(seq_of_params)
                if not rows:
                    cursor = self._connection.cursor()
                else:
                    cursor = self._connection.execute(statement, rows[0], **kwargs)
                    for params in rows[1:]:
                        cursor = self._connection.execute(statement, params, **kwargs)
            return _RowCursor(cursor, self._row_factory)

    def executescript(self, *args, **kwargs):
        with self._lock:
            return self._connection.executescript(*args, **kwargs)

    def commit(self) -> None:
        with self._lock:
            self._connection.commit()

    def rollback(self) -> None:
        with self._lock:
            self._connection.rollback()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self):
        # A transaction block commits/rolls back, but must not close the
        # connection: psycopg's ``with connection:`` closes it on exit.
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._connection.commit()
            else:
                self._connection.rollback()
        finally:
            self._lock.release()
        return False

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


def _synchronized(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def open_store(
    path: Union[str, Path] = ":memory:",
    *,
    master_key: Optional[bytes] = None,
    environ: Optional[dict[str, str]] = None,
    read_only: bool = False,
) -> "JanusStore":
    """Open a store, using the environment master key only when it is encrypted.

    A plaintext store stays plaintext even when ``JANUS_MASTER_KEY`` is set: the
    key is loaded lazily after the store reports that it needs one.
    ``read_only`` opens an existing store without migrating it and without the
    engine's write setup, for commands that promise not to write (#798).
    """

    if master_key is not None:
        return JanusStore(path, master_key=master_key, read_only=read_only)
    try:
        return JanusStore(path, read_only=read_only)
    except KeyMissingError:
        return JanusStore(
            path, master_key=load_master_key(environ), read_only=read_only
        )


class JanusStore:
    """SQLite-backed point-in-time store.

    The store is intentionally small and local-first. The same interfaces can be
    backed by Postgres later without changing the domain models.
    """

    def __init__(
        self,
        path: Union[str, Path] = ":memory:",
        *,
        master_key: Optional[bytes] = None,
        read_only: bool = False,
    ) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._read_only = read_only
        # #577: the engine is chosen here, not by a bare sqlite3.connect, so a
        # later backend only appends to the registry in ``memory.backends``.
        backend = resolve_backend(self.path)
        self.backend = backend.name
        self.path = backend.normalize(self.path)
        hook = getattr(backend, "upsert_clause", None)
        clause = (hook if callable(hook) else upsert_clause)("id", _OBSERVATION_COLUMNS)
        placeholders = ", ".join("?" for _ in _OBSERVATION_COLUMNS)
        self._observation_upsert = (
            f"INSERT INTO observation ({', '.join(_OBSERVATION_COLUMNS)}) "  # noqa: S608  # columns are the fixed _OBSERVATION_COLUMNS constant and the backend's upsert clause; no user text is interpolated
            f"VALUES ({placeholders}) {clause}"
        )
        raw = backend.connect(self.path, read_only=read_only)
        self._conn = _LockedConnection(
            raw, self._lock, paramstyle=getattr(backend, "paramstyle", "qmark")
        )
        if not read_only:
            # A read-only open must never migrate: on a store built by an older
            # binary that is the write a replay-style command promises not to
            # make (#798).
            self.init_schema()
        self._master_key = master_key
        self._key_manager: Optional[KeyManager] = None
        self._sealer: Optional[Sealer] = None
        self._bootstrap_encryption()

    def _bootstrap_encryption(self) -> None:
        """Open an encrypted store only when its master key is available."""

        if self._read_only:
            # A read-only connection cannot create keys, and a file without the
            # table is not a migrated store: the caller refuses it rather than
            # having this constructor write the schema into place (#798).
            present = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'encryption_key'"
            ).fetchone()
            if present is None:
                return
        row = self._conn.execute("SELECT 1 FROM encryption_key LIMIT 1").fetchone()
        if row is not None:
            if self._master_key is None:
                raise KeyMissingError(
                    "this store is encrypted; set JANUS_MASTER_KEY or "
                    "JANUS_MASTER_KEY_FILE before opening it"
                )
            manager = KeyManager(self._conn, self._master_key)
            active = manager.active_key_id
            if active is None:
                raise KeyMissingError("encrypted store has no active data key")
            manager.dek(active)  # fail closed on a wrong master key
            self._key_manager = manager
            self._sealer = Sealer(manager)
        elif self._master_key is not None and not self._read_only:
            self.enable_encryption()

    @property
    def encryption_enabled(self) -> bool:
        return self._sealer is not None

    @property
    def key_manager(self) -> Optional[KeyManager]:
        return self._key_manager

    @property
    def sealer(self) -> Optional[Sealer]:
        return self._sealer

    def enable_encryption(self) -> str:
        """Create the first data key for a store that has none yet."""

        if self._sealer is not None:
            return self._sealer.active_key_id
        if self._master_key is None:
            raise KeyMissingError(
                "no master key supplied; set JANUS_MASTER_KEY or JANUS_MASTER_KEY_FILE"
            )
        self._key_manager = KeyManager(self._conn, self._master_key)
        key_id = self._key_manager.ensure_key()
        self._sealer = Sealer(self._key_manager)
        return key_id

    def _seal_field(self, table: str, row_id: str, column: str, value: str) -> str:
        if self._sealer is None:
            return value
        return self._sealer.seal(
            value.encode("utf-8"), context=field_context(table, row_id, column)
        )

    def _unseal_field(
        self, key_id: Optional[str], table: str, row_id: str, column: str, value: str
    ) -> str:
        if key_id is None:
            return value
        if self._sealer is None:
            raise KeyMissingError("record is encrypted but the store has no master key")
        return self._sealer.unseal(
            value, context=field_context(table, row_id, column)
        ).decode("utf-8")

    @property
    def connection(self) -> _LockedConnection:
        return self._conn

    @property
    def _raw_connection(self) -> Any:
        """Private escape hatch for driver APIs that reject the proxy object."""

        return self._conn._connection

    def init_schema(self) -> None:
        apply_migrations(self._conn)

    @contextmanager
    def locked(self):
        """Hold the store lock for a multi-statement read or transaction."""

        with self._lock:
            yield self

    @property
    def schema_version(self) -> int:
        with self._lock:
            return current_version(self._conn)

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # Observations
    # ------------------------------------------------------------------
    def insert_observation(self, observation: Observation) -> None:
        self.insert_observations([observation])

    def insert_observations(self, observations: Iterable[Observation]) -> None:
        """Write a batch as one transaction.

        A source returns one entity's history as a list. Writing it row by row
        commits after every bar, so a failure halfway leaves a truncated
        history that later reads cannot distinguish from a complete one. This
        path keeps the whole batch or none of it: the scheduler can then report
        a store failure without leaving rows behind (#837).
        """

        rows = [
            (
                observation.id,
                observation.entity_id,
                observation.kind.value,
                observation.source,
                observation.published_at.isoformat(),
                observation.observed_at.isoformat(),
                observation.valid_from.isoformat() if observation.valid_from else None,
                observation.valid_to.isoformat() if observation.valid_to else None,
                json.dumps(observation.value, sort_keys=True),
                observation.unit,
                observation.confidence,
                observation.raw_hash,
                observation.raw_uri,
                observation.snapshot_id,
            )
            for observation in observations
        ]
        if not rows:
            return
        try:
            self._conn.executemany(self._observation_upsert, rows)
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _observation_window(
        self,
        entity_id: str,
        as_of: datetime,
        *,
        mode: str,
        kind: Optional[ObservationKind],
        snapshot_id: Optional[str],
    ) -> tuple[str, str, list[object]]:
        """The ``FROM/WHERE`` predicate all three observation reads share.

        ``query_observations_as_of()``, ``count_observations_as_of()`` and
        ``search_observations()`` must not drift: the list, its total and the
        text search have to describe the same window, filters and validity cut.
        Callers append their own narrowing clause after the returned ``where``;
        ``kind`` and ``snapshot_id`` are added here so they keep the same
        parameter order as the shared cut.
        """

        if mode not in {"published", "observed"}:
            raise ValueError("mode must be 'published' or 'observed'")
        time_column = "published_at" if mode == "published" else "observed_at"
        where = f"""
            FROM observation
            WHERE entity_id = ?
              AND {time_column} <= ?
              AND (valid_from IS NULL OR valid_from <= ?)
              AND (valid_to IS NULL OR valid_to > ?)
        """  # noqa: S608  # time_column is published_at or observed_at, chosen by mode
        stamp = as_of_stamp(as_of)
        params: list[object] = [entity_id, stamp, stamp, stamp]
        if kind is not None:
            where += " AND kind = ?"
            params.append(kind.value)
        if snapshot_id is not None:
            where += " AND snapshot_id = ?"
            params.append(snapshot_id)
        return time_column, where, params

    def query_observations_as_of(
        self,
        entity_id: str,
        as_of: datetime,
        kind: Optional[ObservationKind] = None,
        *,
        mode: str = "published",
        snapshot_id: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[Observation]:
        """Return observations published at or before ``as_of``.

        ``newest_first`` flips the sort so ``limit`` selects the newest rows in
        the window rather than the oldest: a caller that needs "the last N
        observations" then reads N rows instead of paging the whole history.
        The caller owns re-ordering when it needs ascending output.

        ``mode="published"`` keeps rows with ``published_at <= as_of``: what the
        world could have known. ``mode="observed"`` keeps rows with
        ``observed_at <= as_of``: what this system had actually ingested. The
        validity window is respected in both modes.
        """

        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")
        if offset < 0:
            raise ValueError("offset must be >= 0")

        time_column, where, params = self._observation_window(
            entity_id,
            as_of,
            mode=mode,
            kind=kind,
            snapshot_id=snapshot_id,
        )
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT * {where} ORDER BY {time_column} {order}, id {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif self._conn.paramstyle == "format":
            # PostgreSQL rejects a negative LIMIT; SQLite needs one before OFFSET.
            sql += " OFFSET ?"
            params.append(offset)
        else:
            sql += " LIMIT ? OFFSET ?"
            params.extend([-1, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_observation(row) for row in rows]

    def count_observations_as_of(
        self,
        entity_id: str,
        as_of: datetime,
        kind: Optional[ObservationKind] = None,
        *,
        mode: str = "published",
        snapshot_id: Optional[str] = None,
    ) -> int:
        """How many rows :meth:`query_observations_as_of` would return in total.

        The same predicate, as one ``COUNT(*)``: a caller that reports a page has
        to be able to say how much it did not show without materialising the
        rest, and a hash-addressed snapshot may not imply its page is the record
        (#510). The two queries must not drift: the inclusive ``valid_from`` and
        exclusive ``valid_to`` edges are pinned on the list and the count by
        ``tests/test_asof.py::test_count_and_list_share_the_validity_window``.
        ``kind`` and ``snapshot_id`` narrow the total exactly as they narrow the
        page.
        """

        _, where, params = self._observation_window(
            entity_id,
            as_of,
            mode=mode,
            kind=kind,
            snapshot_id=snapshot_id,
        )
        row = self._conn.execute(f"SELECT COUNT(*) {where}", params).fetchone()
        return int(row[0])

    def get_observation(self, observation_id: str) -> Optional[Observation]:
        row = self._conn.execute(
            "SELECT * FROM observation WHERE id = ?", (observation_id,)
        ).fetchone()
        return self._row_to_observation(row) if row else None

    def entities_with_observations_as_of(self, as_of: datetime) -> list[str]:
        """The entities with at least one row published at or before ``as_of``.

        This is the single entity-list query for the as-of cut; callers use it
        instead of writing the comparison again and drifting out of step with
        :meth:`query_observations_as_of`.
        """

        rows = self._conn.execute(
            "SELECT DISTINCT entity_id FROM observation WHERE published_at <= ? "
            "ORDER BY entity_id",
            (as_of_stamp(as_of),),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def search_observations(
        self,
        entity_id: str,
        text: str,
        as_of: datetime,
        limit: int = 20,
    ) -> list[Observation]:
        """Rows whose serialised ``value`` contains ``text``, as of the cut.

        The as-of window, including the validity edges, comes from the shared
        window helper below — this method only appends its own text filter — so
        the text search cannot drift from the list and count paths.
        """

        if limit < 0:
            raise ValueError("limit must be >= 0")
        _, where, params = self._observation_window(
            entity_id,
            as_of,
            mode="published",
            kind=None,
            snapshot_id=None,
        )
        rows = self._conn.execute(
            f"SELECT * {where} AND value LIKE ? "  # noqa: S608  # where is built from fixed clauses above; no user text is interpolated
            "ORDER BY published_at DESC, id ASC LIMIT ?",
            [*params, f"%{text}%", limit],
        ).fetchall()
        return [self._row_to_observation(row) for row in rows]

    @staticmethod
    def _row_to_observation(row: Any) -> Observation:
        return Observation(
            id=row["id"],
            entity_id=row["entity_id"],
            kind=ObservationKind(row["kind"]),
            source=row["source"],
            published_at=datetime.fromisoformat(row["published_at"]),
            observed_at=datetime.fromisoformat(row["observed_at"]),
            valid_from=datetime.fromisoformat(row["valid_from"]) if row["valid_from"] else None,
            valid_to=datetime.fromisoformat(row["valid_to"]) if row["valid_to"] else None,
            value=json.loads(row["value"]),
            unit=row["unit"],
            confidence=row["confidence"],
            raw_hash=row["raw_hash"],
            raw_uri=row["raw_uri"],
            snapshot_id=row["snapshot_id"],
        )

    # ------------------------------------------------------------------
    # Theses
    # ------------------------------------------------------------------
    def insert_thesis(self, thesis: Thesis) -> None:
        key_id = self._sealer.active_key_id if self._sealer is not None else None
        self._conn.execute(
            """
            INSERT INTO thesis
            (id, entity_id, persona_id, horizon, statement, assumptions, catalysts,
             risks, falsifiers, status, created_at, as_of, key_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thesis.id,
                thesis.entity_id,
                thesis.persona_id,
                thesis.horizon,
                self._seal_field("thesis", thesis.id, "statement", thesis.statement),
                self._seal_field(
                    "thesis", thesis.id, "assumptions", json.dumps(thesis.assumptions)
                ),
                self._seal_field(
                    "thesis", thesis.id, "catalysts", json.dumps(thesis.catalysts)
                ),
                self._seal_field("thesis", thesis.id, "risks", json.dumps(thesis.risks)),
                self._seal_field(
                    "thesis", thesis.id, "falsifiers", json.dumps(thesis.falsifiers)
                ),
                thesis.status.value,
                thesis.created_at.isoformat(),
                thesis.as_of.isoformat(),
                key_id,
            ),
        )
        self._conn.commit()

    def get_thesis(self, thesis_id: str) -> Optional[Thesis]:
        row = self._conn.execute("SELECT * FROM thesis WHERE id = ?", (thesis_id,)).fetchone()
        return self._row_to_thesis(row) if row else None

    def update_thesis_status(self, thesis_id: str, status: ThesisStatus) -> None:
        self._conn.execute(
            "UPDATE thesis SET status = ? WHERE id = ?", (status.value, thesis_id)
        )
        self._conn.commit()

    def list_theses(
        self,
        status: Optional[ThesisStatus] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: Optional[datetime] = None,
    ) -> list[Thesis]:
        """Read theses newest first, optionally as of a cut.

        ``limit``/``offset`` are applied by SQLite, not by slicing a fully read
        table (#492): the MCP boundary pages a 5,000-row store, and a page must
        not cost the whole table. The ``, id`` tiebreaker makes the order total,
        so two theses written in the same millisecond cannot swap between pages.

        ``as_of`` carries the visibility rule into the same statement (#529): a
        thesis is visible only when both its ``as_of`` and its ``created_at``
        are at or before the cut, and that ``WHERE`` has to precede ``LIMIT``.
        Filtering a full read in Python instead would make a page over a cut
        cost the whole table again — the regression #514 removed.
        """

        sql = "SELECT * FROM thesis"
        params: list[object] = []
        clauses: list[str] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if as_of is not None:
            stamp = as_of_stamp(as_of)
            clauses.append("as_of <= ?")
            params.append(stamp)
            clauses.append("created_at <= ?")
            params.append(stamp)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_thesis(row) for row in rows]

    def _row_to_thesis(self, row: Any) -> Thesis:
        key_id = row["key_id"]
        thesis_id = row["id"]

        def unseal(column: str) -> str:
            return self._unseal_field(key_id, "thesis", thesis_id, column, row[column])

        return Thesis(
            id=thesis_id,
            entity_id=row["entity_id"],
            persona_id=row["persona_id"],
            horizon=row["horizon"],
            statement=unseal("statement"),
            assumptions=json.loads(unseal("assumptions")),
            catalysts=json.loads(unseal("catalysts")),
            risks=json.loads(unseal("risks")),
            falsifiers=json.loads(unseal("falsifiers")),
            status=ThesisStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            as_of=datetime.fromisoformat(row["as_of"]),
        )

    # ------------------------------------------------------------------
    # Predictions and outcomes
    # ------------------------------------------------------------------
    def insert_prediction(
        self, prediction: Prediction, *, commit: bool = True
    ) -> None:
        key_id = self._sealer.active_key_id if self._sealer is not None else None
        self._conn.execute(
            """
            INSERT INTO prediction
            (id, thesis_id, target, horizon, probability, quantiles, model_version,
             features_hash, created_at, as_of, outcome_id, key_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                prediction.id,
                prediction.thesis_id,
                self._seal_field("prediction", prediction.id, "target", prediction.target),
                prediction.horizon,
                prediction.probability,
                json.dumps(prediction.quantiles, sort_keys=True),
                prediction.model_version,
                prediction.features_hash,
                prediction.created_at.isoformat(),
                prediction.as_of.isoformat(),
                prediction.outcome_id,
                key_id,
            ),
        )
        if commit:
            self._conn.commit()

    def get_prediction(self, prediction_id: str) -> Optional[Prediction]:
        row = self._conn.execute(
            "SELECT * FROM prediction WHERE id = ?", (prediction_id,)
        ).fetchone()
        return self._row_to_prediction(row) if row else None

    def list_predictions(
        self,
        thesis_id: Optional[str] = None,
        open_only: bool = False,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        as_of: Optional[datetime] = None,
    ) -> list[Prediction]:
        """Read predictions newest first, optionally as-of and as one page.

        ``as_of`` is applied in SQL rather than after the read: a caller that
        pages cannot filter a page after the fact without losing rows that fell
        on a later page (#492). ``limit``/``offset`` page in the store, and the
        ``, id`` tiebreaker keeps the order total across equal timestamps.
        """

        sql = "SELECT * FROM prediction"
        clauses: list[str] = []
        params: list[object] = []
        if thesis_id is not None:
            clauses.append("thesis_id = ?")
            params.append(thesis_id)
        if open_only:
            clauses.append("outcome_id IS NULL")
        if as_of is not None:
            clauses.append("as_of <= ?")
            # Stored ``as_of`` text is UTC. A caller's own offset has to be
            # normalized first: ``+08:00`` compared as text sorts after a later
            # UTC instant, so a future row reads as past (#492 review B1).
            params.append(as_of_stamp(as_of))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_prediction(row) for row in rows]

    def attach_outcome(
        self, prediction_id: str, outcome_id: str, *, commit: bool = True
    ) -> None:
        """Attach an outcome. This is the only mutation allowed on a prediction."""

        self._conn.execute(
            "UPDATE prediction SET outcome_id = ? WHERE id = ?", (outcome_id, prediction_id)
        )
        if commit:
            self._conn.commit()

    def insert_outcome(
        self, outcome: Outcome, *, commit: bool = True
    ) -> None:
        key_id = self._sealer.active_key_id if self._sealer is not None else None
        self._conn.execute(
            """
            INSERT INTO outcome
            (id, prediction_id, realized_value, realized_at, source, score, key_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outcome.id,
                outcome.prediction_id,
                self._seal_field(
                    "outcome",
                    outcome.id,
                    "realized_value",
                    json.dumps(outcome.realized_value, sort_keys=True),
                ),
                outcome.realized_at.isoformat(),
                outcome.source,
                outcome.score,
                key_id,
            ),
        )
        if commit:
            self._conn.commit()

    def get_outcome(self, outcome_id: str) -> Optional[Outcome]:
        row = self._conn.execute("SELECT * FROM outcome WHERE id = ?", (outcome_id,)).fetchone()
        return self._row_to_outcome(row) if row else None

    def list_outcomes(self) -> list[Outcome]:
        rows = self._conn.execute(
            "SELECT * FROM outcome ORDER BY realized_at DESC"
        ).fetchall()
        return [self._row_to_outcome(row) for row in rows]

    def settled_predictions(self) -> list[tuple[Prediction, Outcome]]:
        rows = self._conn.execute(
            "SELECT * FROM prediction WHERE outcome_id IS NOT NULL ORDER BY as_of DESC"
        ).fetchall()
        pairs: list[tuple[Prediction, Outcome]] = []
        for row in rows:
            prediction = self._row_to_prediction(row)
            if prediction.outcome_id is None:
                continue
            outcome = self.get_outcome(prediction.outcome_id)
            if outcome is not None:
                pairs.append((prediction, outcome))
        return pairs

    # ------------------------------------------------------------------
    # Calibrator versions
    # ------------------------------------------------------------------
    def insert_calibration_version(self, version) -> bool:
        """Append one calibrator version; False when its digest already exists.

        The table is append-only and keyed by the deterministic digest, so the
        same sample window inserts once and a changed window adds a row instead
        of mutating one. A failure raises before the previous version is touched.
        """

        with self.locked():
            cursor = self._conn.execute(
                """
                INSERT INTO calibration_version
                (digest, as_of, window_start, window_days, samples,
                 prediction_ids, half_life_days, min_effective,
                 effective_samples, a, b, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (digest) DO NOTHING
                """,
                (
                    version.digest,
                    version.as_of.isoformat(),
                    version.window_start.isoformat(),
                    int(version.window_days),
                    int(version.samples),
                    json.dumps(list(version.prediction_ids)),
                    float(version.half_life_days),
                    float(version.min_effective),
                    float(version.effective_samples),
                    float(version.a),
                    float(version.b),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def _row_to_prediction(self, row: Any) -> Prediction:
        return Prediction(
            id=row["id"],
            thesis_id=row["thesis_id"],
            target=self._unseal_field(
                row["key_id"], "prediction", row["id"], "target", row["target"]
            ),
            horizon=row["horizon"],
            probability=row["probability"],
            quantiles=json.loads(row["quantiles"]),
            model_version=row["model_version"],
            features_hash=row["features_hash"],
            created_at=datetime.fromisoformat(row["created_at"]),
            as_of=datetime.fromisoformat(row["as_of"]),
            outcome_id=row["outcome_id"],
        )

    def _row_to_outcome(self, row: Any) -> Outcome:
        return Outcome(
            id=row["id"],
            prediction_id=row["prediction_id"],
            realized_value=json.loads(
                self._unseal_field(
                    row["key_id"], "outcome", row["id"], "realized_value", row["realized_value"]
                )
            ),
            realized_at=datetime.fromisoformat(row["realized_at"]),
            source=row["source"],
            score=row["score"],
        )

    # ------------------------------------------------------------------
    # Personas and reviews
    # ------------------------------------------------------------------
    def insert_persona(self, persona: Persona) -> None:
        self._conn.execute(
            """
            INSERT INTO persona
            (id, name, profile, weights, rules, version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                persona.id,
                persona.name,
                json.dumps(persona.profile, sort_keys=True),
                json.dumps(persona.weights, sort_keys=True),
                json.dumps(persona.rules, sort_keys=True),
                persona.version,
                persona.created_at.isoformat(),
            ),
        )
        self._conn.commit()

    def get_persona(self, persona_id: str) -> Optional[Persona]:
        row = self._conn.execute("SELECT * FROM persona WHERE id = ?", (persona_id,)).fetchone()
        return self._row_to_persona(row) if row else None

    def list_personas(
        self, limit: Optional[int] = None, offset: int = 0
    ) -> list[Persona]:
        """Read personas newest first, one page at a time when asked (#492)."""

        sql = "SELECT * FROM persona ORDER BY created_at DESC, id"
        params: list[object] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_persona(row) for row in rows]

    def insert_review(self, review: Review) -> None:
        self._conn.execute(
            """
            INSERT INTO review
            (id, prediction_id, attribution, calibration, lessons, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                review.id,
                review.prediction_id,
                json.dumps(review.attribution, sort_keys=True),
                review.calibration,
                review.lessons,
                review.created_at.isoformat(),
            ),
        )
        self._conn.commit()

    def list_reviews(self, prediction_id: Optional[str] = None) -> list[Review]:
        if prediction_id is None:
            rows = self._conn.execute("SELECT * FROM review ORDER BY created_at DESC").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM review WHERE prediction_id = ? ORDER BY created_at DESC",
                (prediction_id,),
            ).fetchall()
        return [self._row_to_review(row) for row in rows]

    @staticmethod
    def _row_to_persona(row: Any) -> Persona:
        return Persona(
            id=row["id"],
            name=row["name"],
            profile=json.loads(row["profile"]),
            weights=json.loads(row["weights"]),
            rules=json.loads(row["rules"]),
            version=row["version"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _row_to_review(row: Any) -> Review:
        return Review(
            id=row["id"],
            prediction_id=row["prediction_id"],
            attribution=json.loads(row["attribution"]),
            calibration=row["calibration"],
            lessons=row["lessons"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )


for _method_name, _method in list(vars(JanusStore).items()):
    if (
        callable(_method)
        and not _method_name.startswith("_")
        and _method_name != "locked"
    ):
        setattr(JanusStore, _method_name, _synchronized(_method))
