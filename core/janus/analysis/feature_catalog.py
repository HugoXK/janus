"""Feature catalog: description, owner, lineage, freshness SLO, deprecation (#125).

The catalog is metadata about a feature set, not a second copy of the values.
Values stay in ``feature_value`` (point-in-time, keyed by ``(entity_id, as_of,
name, version)``); the catalog answers "what is this feature, who owns it, what
does it derive from, how fresh must it be, and when does it stop being valid".

Two rules shape the whole module:

* the read clock is the caller's ``as_of``, and a row is only visible once its
  ``recorded_at`` has passed it -- a later registration never leaks backwards;
* deprecation is a one-way state change on the row (``deprecated_at`` from
  ``NULL`` to a timestamp), never a resurrection, and it takes effect at its own
  timestamp.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from ..memory.models import utcnow
from ..memory.store import JanusStore
from .feature_store import _normalize_as_of

_ENTRY_FIELDS = (
    "name",
    "version",
    "description",
    "owner",
    "lineage",
    "freshness_slo_seconds",
    "deprecated_at",
    "recorded_at",
)


class CatalogError(ValueError):
    """Base class for catalog refusals.

    They all inherit ``ValueError`` so a caller that already treats a bad
    argument as a ``ValueError`` fails closed on the catalog too, while the CLI
    can still tell an input mistake (exit 2) from a domain state (exit 3) by
    subclass.
    """


class CatalogInputError(CatalogError):
    """A field is missing, empty, of the wrong type, or not timezone-aware."""

    code = "feature_input_invalid"


class UnknownFeature(CatalogError):
    """No row for this name is visible at the requested clock."""

    code = "feature_unknown"


class UnknownVersion(CatalogError):
    """The name is visible, but not the requested version."""

    code = "feature_version_unknown"


class DeprecatedFeature(CatalogError):
    """The row is deprecated at or before the requested clock."""

    code = "feature_deprecated"


class StaleFeature(CatalogError):
    """``require_fresh`` was asked for and the feature is older than its SLO."""

    code = "feature_stale"


class CatalogConflict(CatalogError):
    """A field changed without the current digest, so the write is not silent."""

    def __init__(
        self,
        message: str,
        *,
        changed_fields: Iterable[str] = (),
        existing_digest: str = "",
        incoming_digest: str = "",
    ) -> None:
        super().__init__(message)
        self.changed_fields = list(changed_fields)
        self.existing_digest = existing_digest
        self.incoming_digest = incoming_digest


class CatalogDigestMismatch(CatalogError):
    """``expect_digest`` does not match the stored row."""

    def __init__(self, message: str, *, expected: str = "", actual: str = "") -> None:
        super().__init__(message)
        self.expected = expected
        self.actual = actual


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _digest(record: Any) -> str:
    return hashlib.sha256(_canonical(record).encode("utf-8")).hexdigest()


def _stamp(value: datetime, label: str) -> str:
    """Normalise a point in time, keeping the shared catalog error type."""

    try:
        return _normalize_as_of(value)
    except ValueError as exc:  # a naive stamp is ambiguous, never coerced
        raise CatalogInputError(f"{label} must be timezone-aware") from exc
    except (AttributeError, TypeError) as exc:  # not a datetime at all
        raise CatalogInputError(f"{label} must be a datetime, got {type(value).__name__}") from exc


class FeatureCatalog:
    """Read and write the catalog side of the feature store."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ write

    def record(
        self,
        name: str,
        version: str,
        *,
        description: str,
        owner: str,
        lineage: Iterable[Mapping[str, Any]],
        freshness_slo_seconds: int,
        deprecated_at: Optional[datetime] = None,
        expect_digest: Optional[str] = None,
        recorded_at: Optional[datetime] = None,
    ) -> str:
        """Insert or update one ``(name, version)`` row and return its digest.

        Same fields twice is a no-op, not a second row. A different field with
        no ``expect_digest`` raises ``CatalogConflict``; with the current digest
        it is applied, which is how a description or an SLO gets revised.
        """

        if not isinstance(name, str) or not name.strip():
            raise CatalogInputError("name must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            raise CatalogInputError("version must be a non-empty string")
        if not isinstance(description, str) or not description.strip():
            raise CatalogInputError("description must be a non-empty string")
        if not isinstance(owner, str) or not owner.strip():
            raise CatalogInputError("owner must be a non-empty string")
        name = name.strip()
        version = version.strip()
        entries = self._lineage(lineage)
        slo = self._slo(freshness_slo_seconds)
        explicit_stamp = recorded_at is not None
        stamp = _stamp(
            recorded_at if recorded_at is not None else utcnow(), "recorded_at"
        )
        deprecation = (
            None if deprecated_at is None else _stamp(deprecated_at, "deprecated_at")
        )

        record: dict[str, Any] = {
            "name": name,
            "version": version,
            "description": description,
            "owner": owner,
            "lineage": entries,
            "freshness_slo_seconds": slo,
            "deprecated_at": deprecation,
            "recorded_at": stamp,
        }
        digest = _digest(record)

        with self.store.locked():
            with self.store.connection:
                existing = self._row(name, version)
                if existing is None:
                    # B3: a new row is visible at no clock if it is recorded at
                    # or after its own deprecation stamp -- ``catalog()`` needs
                    # ``recorded_at <= as_of < deprecated_at``.
                    if deprecation is not None and stamp >= deprecation:
                        raise CatalogInputError(
                            f"deprecated_at: {name} {version} cannot be deprecated at "
                            f"{deprecation}, which is not after recorded_at {stamp}"
                        )
                    self.store.connection.execute(
                        """
                        INSERT INTO feature_catalog
                        (name, version, description, owner, lineage, freshness_slo_s,
                         deprecated_at, recorded_at, record_digest)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            name,
                            version,
                            description,
                            owner,
                            _canonical(entries),
                            slo,
                            deprecation,
                            stamp,
                            digest,
                        ),
                    )
                    return digest

                stored = self._decode(existing)

                # N2: an unchanged row is a no-op whatever the caller's stamp,
                # so a retry with the default ``utcnow()`` does not conflict.
                content_fields = [field for field in _ENTRY_FIELDS if field != "recorded_at"]
                if all(stored.get(field) == record.get(field) for field in content_fields):
                    return existing["record_digest"]

                # B1: the read clock is ``recorded_at``, so an update must never
                # move it backwards -- that would leak a later registration into
                # an earlier view.
                if stamp < existing["recorded_at"]:
                    raise CatalogInputError(
                        f"recorded_at: {name} {version} was recorded at "
                        f"{existing['recorded_at']} and cannot move backwards to {stamp}"
                    )

                # B2: deprecation is one-way. A deprecated row cannot be
                # revived, and its stamp is final -- moving it later would
                # resurrect the feature between the two stamps.
                if existing["deprecated_at"] is not None:
                    if deprecation is None:
                        raise CatalogInputError(
                            f"deprecated_at: {name} {version} was deprecated at "
                            f"{existing['deprecated_at']} and cannot be revived"
                        )
                    if deprecation != existing["deprecated_at"]:
                        raise CatalogInputError(
                            f"deprecated_at: {name} {version} is already deprecated at "
                            f"{existing['deprecated_at']} and that stamp is final "
                            f"(refusing {deprecation})"
                        )

                # B3: the two clocks frame the window a row is visible in, so
                # they must not cross. An update whose stamp lands at or after
                # the (final) deprecation stamp would hide a row that was
                # already published -- and B1 and B2 above would then refuse
                # both ways back, leaving only direct SQL as a recovery. An
                # implicit ``utcnow()`` on the documented edit path therefore
                # keeps the stored read clock instead of moving it forward.
                if deprecation is not None and stamp >= deprecation:
                    if explicit_stamp:
                        raise CatalogInputError(
                            f"recorded_at: {name} {version} cannot move to {stamp}, "
                            f"which is not before its deprecation stamp {deprecation}"
                        )
                    stamp = existing["recorded_at"]
                    record["recorded_at"] = stamp
                    digest = _digest(record)
                # The substituted clock has to clear the same bar: a row whose
                # stored ``recorded_at`` is already at or after the deprecation
                # stamp this update sets would be crossed on write, and the two
                # guards above would then lock it out of every repair.
                if deprecation is not None and stamp >= deprecation:
                    raise CatalogInputError(
                        f"deprecated_at: {name} {version} cannot be deprecated at "
                        f"{deprecation}, which is not after recorded_at {stamp}"
                    )

                changed = [
                    field
                    for field in _ENTRY_FIELDS
                    if stored.get(field) != record.get(field)
                ]
                if expect_digest is None:
                    raise CatalogConflict(
                        f"{name} {version}: {json.dumps(changed)} would change; "
                        f"existing_digest={existing['record_digest']} "
                        f"incoming_digest={digest} changed_fields={json.dumps(changed)}",
                        changed_fields=changed,
                        existing_digest=existing["record_digest"],
                        incoming_digest=digest,
                    )
                if expect_digest != existing["record_digest"]:
                    raise CatalogDigestMismatch(
                        f"{name} {version}: expect_digest={expect_digest} "
                        f"but the stored digest is {existing['record_digest']}",
                        expected=expect_digest,
                        actual=existing["record_digest"],
                    )
                self.store.connection.execute(
                    """
                    UPDATE feature_catalog
                    SET description = ?, owner = ?, lineage = ?, freshness_slo_s = ?,
                        deprecated_at = ?, recorded_at = ?, record_digest = ?
                    WHERE name = ? AND version = ?
                    """,
                    (
                        description,
                        owner,
                        _canonical(entries),
                        slo,
                        deprecation,
                        stamp,
                        digest,
                        name,
                        version,
                    ),
                )
        return digest

    # ------------------------------------------------------------------- read

    def catalog(self, as_of: datetime) -> dict[str, Any]:
        """Every entry visible at ``as_of``, sorted by ``(name, version)``."""

        clock = _stamp(as_of, "as_of")
        with self.store.locked():
            rows = self.store.connection.execute(
                """
                SELECT name, version, description, owner, lineage, freshness_slo_s,
                       deprecated_at, recorded_at, record_digest
                FROM feature_catalog
                WHERE recorded_at <= ?
                  AND (deprecated_at IS NULL OR deprecated_at > ?)
                ORDER BY name ASC, version ASC
                """,
                (clock, clock),
            ).fetchall()
            hidden = self.store.connection.execute(
                "SELECT COUNT(*) FROM feature_catalog WHERE recorded_at > ?",
                (clock,),
            ).fetchone()[0]
            computed = self._last_computed(clock)

        entries = [self._entry(row, clock, computed) for row in rows]
        return {
            "as_of": clock,
            "entries": entries,
            "hidden": hidden,
            "catalog_hash": _digest(entries),
        }

    def show(
        self,
        name: str,
        as_of: datetime,
        *,
        version: str = "v1",
        require_fresh: bool = False,
    ) -> dict[str, Any]:
        """One entry, or a typed refusal that says which of the four cases it is."""

        clock = _stamp(as_of, "as_of")
        with self.store.locked():
            row = self._row(name, version)
            computed = self._last_computed(clock)
            known = [
                found["version"]
                for found in self.store.connection.execute(
                    "SELECT version FROM feature_catalog WHERE name = ? "
                    "AND recorded_at <= ? ORDER BY version ASC",
                    (name, clock),
                ).fetchall()
            ]

        if row is None:
            if known:
                raise UnknownVersion(
                    f"{name}: version {version} does not exist at {clock}; "
                    f"versions_known={known}"
                )
            raise UnknownFeature(f"{name}: no catalog entry version {version} at {clock}")
        if row["recorded_at"] > clock:
            raise UnknownFeature(
                f"{name}: version {version} was recorded at {row['recorded_at']}, "
                f"after the read clock {clock}"
            )
        if row["deprecated_at"] is not None and row["deprecated_at"] <= clock:
            raise DeprecatedFeature(
                f"{name} {version}: deprecated_at={row['deprecated_at']} as_of={clock}"
            )

        entry = self._entry(row, clock, computed)
        if require_fresh and entry["stale"]:
            raise StaleFeature(
                f"{name} {version}: last_computed_at={entry['last_computed_at']} "
                f"age_seconds={entry['age_seconds']} "
                f"slo_seconds={entry['freshness_slo_seconds']}"
            )
        return entry

    # ---------------------------------------------------------------- helpers

    def _row(self, name: str, version: str) -> Optional[Any]:
        """The raw row for ``(name, version)`` regardless of the read clock."""

        with self.store.locked():
            return self.store.connection.execute(
                """
                SELECT name, version, description, owner, lineage, freshness_slo_s,
                       deprecated_at, recorded_at, record_digest
                FROM feature_catalog WHERE name = ? AND version = ?
                """,
                (name, version),
            ).fetchone()

    def _last_computed(self, clock: str) -> dict[tuple[str, str], Optional[str]]:
        """One grouped read for the latest materialization per ``(name, version)``.

        The catalog-level SLO asks "has this feature been computed anywhere
        recently", so the answer is the maximum ``computed_at`` across entities
        at or before the clock. Doing it per entry would be an N+1 over the
        feature table for every catalog page.
        """

        rows = self.store.connection.execute(
            """
            SELECT name, version, MAX(computed_at) AS computed_at
            FROM feature_value
            WHERE as_of <= ? AND computed_at <= ?
            GROUP BY name, version
            """,
            (clock, clock),
        ).fetchall()
        return {(row["name"], row["version"]): row["computed_at"] for row in rows}

    def _entry(
        self,
        row: Any,
        clock: str,
        computed: Mapping[tuple[str, str], Optional[str]],
    ) -> dict[str, Any]:
        last_computed = computed.get((row["name"], row["version"]))
        age_seconds: Optional[int] = None
        if last_computed is not None:
            age_seconds = int(
                (
                    datetime.fromisoformat(clock)
                    - datetime.fromisoformat(last_computed)
                ).total_seconds()
            )
            # ``computed_at`` is filtered by the clock, so age cannot be negative.
        entry = self._decode(row)
        entry["last_computed_at"] = last_computed
        entry["age_seconds"] = age_seconds
        if last_computed is None:
            # Never materialized: stale by definition, with no age to report.
            entry["stale"] = True
        else:
            entry["stale"] = age_seconds is not None and (
                age_seconds > entry["freshness_slo_seconds"]
            )
        return entry

    def _decode(self, row: Any) -> dict[str, Any]:
        return {
            "name": row["name"],
            "version": row["version"],
            "description": row["description"],
            "owner": row["owner"],
            "lineage": json.loads(row["lineage"]),
            "freshness_slo_seconds": row["freshness_slo_s"],
            "deprecated_at": row["deprecated_at"],
            "recorded_at": row["recorded_at"],
        }

    def _lineage(self, lineage: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if isinstance(lineage, (str, bytes, Mapping)) or not isinstance(lineage, Iterable):
            raise CatalogInputError("lineage: must be a list of source objects")
        entries = list(lineage)
        if not entries:
            raise CatalogInputError("lineage: at least one source is required")
        checked: list[dict[str, Any]] = []
        for index, item in enumerate(entries):
            if not isinstance(item, Mapping):
                raise CatalogInputError(f"lineage[{index}]: must be an object")
            source = item.get("source")
            if not isinstance(source, str) or not source.strip():
                raise CatalogInputError(f"lineage[{index}].source: must be a non-empty string")
            checked.append(dict(item))
        return checked

    def _slo(self, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise CatalogInputError("freshness_slo_seconds: must be an integer")
        if value <= 0:
            raise CatalogInputError("freshness_slo_seconds: must be positive")
        return value
