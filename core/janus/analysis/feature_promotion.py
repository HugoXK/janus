"""Append-only feature promotion decisions over drift verdicts (#929).

A promotion reads only what the feature store already materialized at or before
the caller's ``as_of``, reuses :func:`janus.analysis.drift.evaluate` unchanged,
and records a ``promoted`` row only when the gate passes. A breached verdict is
refused even with ``--apply``; a replay at the same key is idempotent when the
policy and drift fingerprints match and a conflict otherwise.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from ..memory.models import utcnow
from ..memory.store import JanusStore
from .drift import (
    DriftDataError,
    DriftPolicy,
    DriftRow,
    SloReport,
    drift_hash as _report_hash,
    evaluate as _evaluate_drift,
    iso_z,
)
from .feature_catalog import FeatureCatalog
from .feature_store import _normalize_as_of

PROMOTION_HASH_FIELDS = (
    "id",
    "feature",
    "version",
    "decision",
    "as_of",
    "policy_path",
    "policy_sha256",
    "drift_hash",
    "recorded_at",
)
_RECORD_COLUMNS = (
    *PROMOTION_HASH_FIELDS,
    "record_hash",
)


class PromotionError(ValueError):
    """Base class for promotion refusals."""


class PromotionConflict(PromotionError):
    """The same ``(feature, version, as_of)`` already holds a different verdict."""


@dataclass(frozen=True)
class PromotionVerdict:
    feature: str
    version: str
    as_of: datetime
    report: SloReport
    policy_path: str
    policy_sha256: str
    drift_hash: str
    breached: bool
    decision: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "version": self.version,
            "as_of": _normalize_as_of(self.as_of),
            "decision": self.decision,
            "breached": self.breached,
            "policy_path": self.policy_path,
            "policy_sha256": self.policy_sha256,
            "drift_hash": self.drift_hash,
            "report": self.report.to_dict(),
        }


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def record_hash(record: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of every field except ``record_hash``."""

    payload = {field: record[field] for field in PROMOTION_HASH_FIELDS}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _parse_value(feature: str, version: str, entity_id: str, as_of: str, raw: Any) -> float:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise DriftDataError(
            f"invalid input — non-numeric value for {feature} {version} "
            f"entity {entity_id} at {as_of}"
        ) from exc
    if isinstance(parsed, bool) or not isinstance(parsed, (int, float)):
        raise DriftDataError(
            f"invalid input — non-numeric value for {feature} {version} "
            f"entity {entity_id} at {as_of}"
        )
    try:
        value = float(parsed)
    except (OverflowError, ValueError) as exc:
        raise DriftDataError(
            f"invalid input — non-finite value for {feature} {version} "
            f"entity {entity_id} at {as_of}"
        ) from exc
    if not math.isfinite(value):
        raise DriftDataError(
            f"invalid input — non-finite value for {feature} {version} "
            f"entity {entity_id} at {as_of}"
        )
    return value


def _parse_stamp(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise ValueError("stored as_of must be timezone-aware")
    return stamp.astimezone(timezone.utc)


class FeaturePromotion:
    """Read the store for one promotion verdict and append the decision row."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def evaluate(
        self,
        feature: str,
        version: str,
        policy: DriftPolicy,
        *,
        as_of: datetime,
        policy_path: str = "",
        policy_sha256: str = "",
    ) -> PromotionVerdict:
        """Evaluate the cut-visible materialized rows of one feature version."""

        if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
            raise PromotionError("as_of must be timezone-aware")
        clock = as_of.astimezone(timezone.utc)
        # The catalog is the feature/version registry: an unknown, future or
        # deprecated entry is a domain refusal before any value is read.
        FeatureCatalog(self.store).show(feature, clock, version=version)
        rows = self._rows(feature, version, clock)
        report = _evaluate_drift(rows, policy, as_of=clock)
        breached = report.breached
        return PromotionVerdict(
            feature=feature,
            version=version,
            as_of=clock,
            report=report,
            policy_path=policy_path,
            policy_sha256=policy_sha256,
            drift_hash=_report_hash(report),
            breached=breached,
            decision="blocked" if breached else "would_promote",
        )

    def record(
        self,
        verdict: PromotionVerdict,
        *,
        recorded_at: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Append one ``promoted`` row, or return the existing identical row."""

        # Do not trust the caller-supplied convenience fields on the verdict:
        # re-derive the gate from the report itself and verify the fingerprint
        # before a row can be appended.
        if verdict.breached or verdict.report.breached:
            raise PromotionError("refusing to record a breached promotion")
        if _report_hash(verdict.report) != verdict.drift_hash:
            raise PromotionError(
                "refusing to record a promotion whose drift_hash does not "
                "match its report"
            )
        if verdict.decision != "would_promote":
            raise PromotionError(
                "refusing to record a promotion whose decision is not "
                "would_promote"
            )
        stamp = (
            _normalize_as_of(recorded_at)
            if recorded_at is not None
            else _normalize_as_of(utcnow())
        )
        # Canonical full-precision UTC text: the stored/unique/hashed key must
        # name the exact instant evaluate() used, including microseconds.
        as_of_text = _normalize_as_of(verdict.as_of)
        with self.store.locked():
            connection = self.store.connection
            # Join a transaction the caller already holds; only take the write
            # lock and commit/rollback when this call owns the transaction.
            owns_transaction = not connection.in_transaction
            try:
                if getattr(connection, "paramstyle", "qmark") == "format":
                    # Postgres: serialize id allocation inside this transaction.
                    connection.execute(
                        "LOCK TABLE feature_promotion IN EXCLUSIVE MODE"
                    )
                elif owns_transaction:
                    # SQLite: take the write lock before reading MAX(id).
                    connection.execute("BEGIN IMMEDIATE")
                existing = self._by_key(verdict.feature, verdict.version, as_of_text)
                if existing is not None:
                    if (
                        existing["policy_sha256"] == verdict.policy_sha256
                        and existing["drift_hash"] == verdict.drift_hash
                    ):
                        if owns_transaction:
                            connection.commit()
                        return existing
                    raise PromotionConflict(
                        f"promotion conflict — {verdict.feature} {verdict.version} "
                        f"at {as_of_text} already recorded with "
                        f"policy_sha256={existing['policy_sha256']} "
                        f"drift_hash={existing['drift_hash']}; incoming "
                        f"policy_sha256={verdict.policy_sha256} "
                        f"drift_hash={verdict.drift_hash}"
                    )
                # Allocate the surrogate id under the write lock so `id` can be
                # part of the sealed payload: record_hash covers every column
                # of the row except record_hash itself.
                last = connection.execute(
                    "SELECT COALESCE(MAX(id), 0) AS max_id FROM feature_promotion"
                ).fetchone()
                next_id = int(last["max_id"]) + 1
                payload: dict[str, Any] = {
                    "id": next_id,
                    "feature": verdict.feature,
                    "version": verdict.version,
                    "decision": "promoted",
                    "as_of": as_of_text,
                    "policy_path": verdict.policy_path,
                    "policy_sha256": verdict.policy_sha256,
                    "drift_hash": verdict.drift_hash,
                    "recorded_at": stamp,
                }
                payload["record_hash"] = record_hash(payload)
                connection.execute(
                    """
                    INSERT INTO feature_promotion
                    (id, feature, version, decision, as_of, policy_path,
                     policy_sha256, drift_hash, recorded_at, record_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["id"],
                        payload["feature"],
                        payload["version"],
                        payload["decision"],
                        payload["as_of"],
                        payload["policy_path"],
                        payload["policy_sha256"],
                        payload["drift_hash"],
                        payload["recorded_at"],
                        payload["record_hash"],
                    ),
                )
                stored = self._by_key(verdict.feature, verdict.version, as_of_text)
                if stored is None:
                    raise PromotionError(
                        "promotion row was inserted but could not be read back"
                    )
                if owns_transaction:
                    connection.commit()
                return stored
            except BaseException:
                if owns_transaction:
                    connection.rollback()
                raise

    def list_promotions(
        self, *, feature: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Recorded rows ordered by ``(as_of, feature, version)``."""

        sql = (
            "SELECT id, feature, version, decision, as_of, policy_path, "
            "policy_sha256, drift_hash, recorded_at, record_hash "
            "FROM feature_promotion"
        )
        params: list[Any] = []
        if feature is not None:
            sql += " WHERE feature = ?"
            params.append(feature)
        sql += " ORDER BY as_of ASC, feature ASC, version ASC, id ASC"
        with self.store.locked():
            rows = self.store.connection.execute(sql, params).fetchall()
        return [{column: row[column] for column in _RECORD_COLUMNS} for row in rows]

    def _rows(
        self, feature: str, version: str, clock: datetime
    ) -> list[DriftRow]:
        cut = _normalize_as_of(clock)
        with self.store.locked():
            stored = self.store.connection.execute(
                """
                SELECT entity_id, as_of, value
                FROM feature_value
                WHERE name = ? AND version = ? AND as_of <= ?
                ORDER BY as_of ASC, entity_id ASC
                """,
                (feature, version, cut),
            ).fetchall()
        if not stored:
            raise DriftDataError(
                f"insufficient data — no materialized rows for {feature} {version} "
                f"at or before {iso_z(clock)}"
            )
        rows: list[DriftRow] = []
        for row in stored:
            raw_stamp = row["as_of"]
            try:
                stamp = _parse_stamp(raw_stamp)
            except (TypeError, ValueError) as exc:
                raise DriftDataError(
                    f"invalid input — bad as_of for {feature} {version} "
                    f"entity {row['entity_id']}: {raw_stamp!r}"
                ) from exc
            rows.append(
                DriftRow(
                    feature=feature,
                    version=version,
                    entity_id=row["entity_id"],
                    as_of=stamp,
                    value=_parse_value(
                        feature, version, row["entity_id"], raw_stamp, row["value"]
                    ),
                )
            )
        return rows

    def _by_key(
        self, feature: str, version: str, as_of: str
    ) -> Optional[dict[str, Any]]:
        row = self.store.connection.execute(
            "SELECT id, feature, version, decision, as_of, policy_path, "
            "policy_sha256, drift_hash, recorded_at, record_hash "
            "FROM feature_promotion WHERE feature = ? AND version = ? AND as_of = ?",
            (feature, version, as_of),
        ).fetchone()
        if row is None:
            return None
        return {column: row[column] for column in _RECORD_COLUMNS}
