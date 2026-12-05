"""One-off scrub for credentials persisted in pre-fix dead-letter rows.

``ingestion_dead_letter.error`` was stored verbatim before #195; #195 masks at
the write point but cannot rewrite rows already on disk. This module is the
one-off hygiene pass over those rows, plus the dry-run report and restore drill
that make it reviewable.

The masking rules are **not** declared here: they come from
:mod:`janus.logging`, which is the single source of truth. The dry-run report
attributes every rewrite to the rule name that matched, and a test asserts the
attributed set equals ``janus.logging.redaction_rule_names()``.

A scrub is hygiene, not cure. It cannot clean an export or backup taken before
it ran; the only real remediation for an exposed credential is rotation. That is
why ``apply`` refuses to run without rotation evidence in the archived report,
and why the Operator, not the developer, runs it against a real store.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..logging import redaction_rule_names, scrub_with_rules
from .maintenance import backup, integrity_check
from .store import JanusStore

POLICY_VERSION = 1
PREVIEW_CHARS = 160
_DRILL_ROTATION = ("drill", "1970-01-01T00:00:00Z", "drill-scratch-store")


@dataclass(frozen=True)
class RotationRecord:
    """Proof that a matched credential was rotated, not just masked."""

    rotated_by: str
    rotated_at: str
    reference: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rotated_by": self.rotated_by,
            "rotated_at": self.rotated_at,
            "reference": self.reference,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "RotationRecord":
        if not isinstance(payload, dict):
            raise ValueError("rotation evidence must be an object")
        try:
            record = cls(
                rotated_by=str(payload["rotated_by"]),
                rotated_at=str(payload["rotated_at"]),
                reference=str(payload["reference"]),
            )
        except KeyError as exc:
            raise ValueError(f"rotation evidence is missing {exc.args[0]}") from exc
        if not record.rotated_by or not record.rotated_at or not record.reference:
            raise ValueError("rotation evidence needs rotated_by, rotated_at and reference")
        return record


@dataclass(frozen=True)
class DeadLetterHit:
    """One row the scrub would rewrite."""

    id: int
    source: str
    entity_id: str
    rules: tuple[str, ...]
    masked: str
    content_sha256: str

    @property
    def preview(self) -> str:
        if len(self.masked) <= PREVIEW_CHARS:
            return self.masked
        return self.masked[: PREVIEW_CHARS - 3] + "..."

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "entity_id": self.entity_id,
            "matched_rules": list(self.rules),
            "preview": self.preview,
            "content_sha256": self.content_sha256,
        }


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ScrubReport:
    """Deterministic view of what a scrub would (or did) rewrite."""

    policy: int
    rule_set: tuple[str, ...]
    hits: tuple[DeadLetterHit, ...]
    rows_inspected: int
    rotation: Optional[RotationRecord] = None

    @property
    def rows_to_rewrite(self) -> int:
        return len(self.hits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "rows_inspected": self.rows_inspected,
            "rows_to_rewrite": self.rows_to_rewrite,
            "rule_set": list(self.rule_set),
            "rotation": self.rotation.to_dict() if self.rotation else None,
            "locations": [hit.to_dict() for hit in self.hits],
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "ScrubReport":
        if not isinstance(payload, dict):
            raise ValueError("report must be a JSON object")
        rotation = payload.get("rotation")
        hits = []
        for row in payload.get("locations") or []:
            hits.append(
                DeadLetterHit(
                    id=int(row["id"]),
                    source=str(row["source"]),
                    entity_id=str(row["entity_id"]),
                    rules=tuple(str(name) for name in row.get("matched_rules") or ()),
                    # The archived report carries a truncated preview on purpose;
                    # apply re-derives the full masked text from the store. The
                    # digest is what lets the drift guard notice a same-id row
                    # whose content changed.
                    masked=str(row.get("preview") or ""),
                    content_sha256=str(row["content_sha256"]),
                )
            )
        if "rows_inspected" not in payload:
            raise ValueError(
                "archived report has no rows_inspected: it cannot distinguish "
                "an inspected-clean store from a silent zero; re-run the dry-run"
            )
        inspected = int(payload["rows_inspected"])
        if inspected < len(hits):
            raise ValueError(
                f"archived report inspected {inspected} rows but lists {len(hits)} hits"
            )
        return cls(
            policy=int(payload.get("policy", POLICY_VERSION)),
            rule_set=tuple(str(name) for name in payload.get("rule_set") or ()),
            hits=tuple(hits),
            rows_inspected=inspected,
            rotation=RotationRecord.from_dict(rotation) if rotation else None,
        )


def dry_run(
    store: JanusStore,
    *,
    rotation: Optional[RotationRecord] = None,
) -> ScrubReport:
    """Report every row the scrub would rewrite; never writes anything."""

    rows = store.connection.execute(
        "SELECT id, source, entity_id, error FROM ingestion_dead_letter ORDER BY id"
    ).fetchall()
    hits = []
    for row in rows:
        error = str(row["error"])
        masked, rules = scrub_with_rules(error)
        if masked == error:
            continue
        hits.append(
            DeadLetterHit(
                id=int(row["id"]),
                source=str(row["source"]),
                entity_id=str(row["entity_id"]),
                rules=rules,
                masked=masked,
                content_sha256=_digest(masked),
            )
        )
    return ScrubReport(
        policy=POLICY_VERSION,
        rule_set=redaction_rule_names(),
        hits=tuple(hits),
        rows_inspected=len(rows),
        rotation=rotation,
    )


@dataclass(frozen=True)
class ScrubApplyResult:
    """What an apply actually did, not what it planned."""

    report: ScrubReport
    rows_rewritten: int
    backup: str

    def to_dict(self) -> dict[str, Any]:
        rotation = self.report.rotation
        return {
            "rows_inspected": self.report.rows_inspected,
            "rows_rewritten": self.rows_rewritten,
            "backup": self.backup,
            "rotation": rotation.to_dict() if rotation else None,
        }


def _fingerprint(report: ScrubReport) -> list[tuple[int, str]]:
    """Guard on identity *and* masked content, not just the row id."""

    return [(hit.id, hit.content_sha256) for hit in report.hits]


def _ids(report: ScrubReport) -> list[int]:
    return [hit.id for hit in report.hits]


def _drift_message(
    archived: ScrubReport, current: ScrubReport, headline: str
) -> str:
    archived_map = {hit.id: hit.content_sha256 for hit in archived.hits}
    current_map = {hit.id: hit.content_sha256 for hit in current.hits}
    changed = sorted(
        row_id
        for row_id in set(archived_map) & set(current_map)
        if archived_map[row_id] != current_map[row_id]
    )
    added = sorted(set(current_map) - set(archived_map))
    removed = sorted(set(archived_map) - set(current_map))
    parts = [headline + ":"]
    if changed:
        parts.append(
            f"content changed since the report for row(s) {changed}"
        )
    if added:
        parts.append(f"row(s) {added} appeared after the report")
    if removed:
        parts.append(f"row(s) {removed} disappeared after the report")
    parts.append("nothing was rewritten; re-run the dry-run and review it")
    return "; ".join(parts)


def _rollback_quietly(store: JanusStore) -> None:
    try:
        store.connection.rollback()
    except sqlite3.Error:
        pass


def _locked_refusal(exc: sqlite3.OperationalError) -> Optional[ValueError]:
    text = str(exc).lower()
    if "locked" not in text and "busy" not in text:
        return None
    return ValueError(
        "could not acquire the store for the scrub: "
        f"{exc}. The service may be up; stop it or retry."
    )


def apply_scrub(
    store: JanusStore,
    *,
    report: ScrubReport,
    rotation: Optional[RotationRecord],
    backup_path: Path,
) -> ScrubApplyResult:
    """Rewrite the reported rows, after a sound backup, in one transaction.

    Refusals, in order: no rotation evidence; the store already drifted from
    the archived report; the backup target fails ``integrity_check``; another
    process holds the store (no exclusive transaction); the ids or their masked
    content changed inside the lock; the UPDATEs matched fewer rows than
    planned. Nothing is written on any refusal.
    """

    if rotation is None:
        raise ValueError(
            "rotation evidence is required before apply: the archived dry-run "
            "report must name who rotated, when, and the rotation reference"
        )
    # Checked before backup(): backup() on a connection that still has an open
    # write transaction blocks instead of failing (a zero-byte target plus a
    # live journal), and committing silently would hide the caller's bug.
    if store.connection.in_transaction:
        raise ValueError(
            "refusing to start the scrub with an open transaction on the store; "
            "the caller must not leave one behind"
        )
    try:
        fresh = dry_run(store, rotation=rotation)
        if _fingerprint(fresh) != _fingerprint(report):
            raise ValueError(
                _drift_message(
                    report, fresh, "store does not match the archived dry-run report"
                )
            )

        target = backup(store, Path(backup_path))
        soundness = integrity_check(target)
        if not soundness.ok:
            detail = "; ".join(soundness.integrity)
            try:
                Path(target).unlink()
            except OSError:
                pass
            raise ValueError(
                f"backup at {target} failed integrity_check ({detail}); "
                "refusing to apply without a usable rollback artefact"
            )

        with store.locked():
            connection = store.connection
            # store.locked() is a thread lock; another *process* can still
            # write between the dry-run and the UPDATEs. Take an exclusive
            # SQLite transaction so those writes fail closed instead.
            connection.execute("BEGIN EXCLUSIVE")
            inside = dry_run(store, rotation=rotation)
            if _fingerprint(inside) != _fingerprint(report):
                raise ValueError(
                    _drift_message(
                        report, inside, "store changed while the backup was written"
                    )
                )
            written = 0
            for hit in inside.hits:
                cursor = connection.execute(
                    "UPDATE ingestion_dead_letter SET error = ? WHERE id = ?",
                    (hit.masked, hit.id),
                )
                written += cursor.rowcount if cursor.rowcount is not None else 0
            if written != len(inside.hits):
                raise ValueError(
                    f"planned {len(inside.hits)} rewrites but {written} rows "
                    "matched inside the lock; rolled back"
                )
            connection.commit()
    except sqlite3.OperationalError as exc:
        _rollback_quietly(store)
        refusal = _locked_refusal(exc)
        if refusal is not None:
            raise refusal from exc
        raise
    except Exception:
        _rollback_quietly(store)
        raise
    return ScrubApplyResult(
        report=inside, rows_rewritten=written, backup=str(target)
    )


@dataclass(frozen=True)
class DrillResult:
    """Outcome of the restore drill: seed, scrub, restore, compare."""

    rows_seeded: int
    rows_rewritten: int
    backup: str
    restored: str
    row_count_match: bool
    rows_compared: int
    sample_id: int
    byte_identical: bool
    secrets_removed: bool
    report: dict[str, Any]

    @property
    def ok(self) -> bool:
        return (
            self.row_count_match
            and self.byte_identical
            and self.secrets_removed
            and self.rows_rewritten == self.rows_seeded
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "rows_seeded": self.rows_seeded,
            "rows_rewritten": self.rows_rewritten,
            "backup": self.backup,
            "restored": self.restored,
            "row_count_match": self.row_count_match,
            "rows_compared": self.rows_compared,
            "sample_id": self.sample_id,
            "byte_identical": self.byte_identical,
            "secrets_removed": self.secrets_removed,
            "report": self.report,
        }


def _drill_rows() -> list[tuple[str, str, str]]:
    """One synthetic pre-fix row per masking rule; secrets are built at runtime."""

    sk = "sk-" + "test" * 4
    bearer = "tok_" + "y" * 12
    return [
        ("pem", "ACME", "-----BEGIN RSA PRIVATE KEY-----\nMIIE" + sk + "\n-----END RSA PRIVATE KEY-----"),
        ("url", "ACME", "GET https://user:" + sk + "@provider.example/api failed"),
        ("bearer", "ACME", "provider rejected Authorization: Bearer " + bearer),
        ("quoted", "ACME", 'payload {"note": "api_key=\\"' + sk + '\\""} rejected'),
        ("assign", "ACME", "boom api_key=" + sk + " at retry 2"),
        ("shape", "ACME", "unexpected token " + sk + " in response"),
    ]


def run_drill(workdir: Path) -> DrillResult:
    """Exercise the runbook on a scratch store; never touches a real database.

    Seed pre-fix rows, dry-run, apply (which writes the backup), restore that
    same backup into a second scratch file, and compare the restored rows with
    the pre-scrub snapshot byte for byte.
    """

    directory = Path(workdir)
    directory.mkdir(parents=True, exist_ok=True)
    scratch = directory / "drill-scratch.db"
    backup_path = directory / "drill-pre-scrub.bak"
    restored_path = directory / "drill-restored.db"
    for path in (scratch, backup_path, restored_path):
        if path.exists():
            path.unlink()

    store = JanusStore(scratch)
    seeded = _drill_rows()
    for source, entity_id, error in seeded:
        store.connection.execute(
            "INSERT INTO ingestion_dead_letter (run_id, source, entity_id, error, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("drill-run", source, entity_id, error, "2026-01-01T00:00:00Z"),
        )
    store.connection.commit()
    before = [
        (int(row["id"]), str(row["source"]), str(row["entity_id"]), str(row["error"]))
        for row in store.connection.execute(
            "SELECT id, source, entity_id, error FROM ingestion_dead_letter ORDER BY id"
        ).fetchall()
    ]

    rotation = RotationRecord(*_DRILL_ROTATION)
    report = dry_run(store, rotation=rotation)
    applied = apply_scrub(
        store, report=report, rotation=rotation, backup_path=backup_path
    )

    after = [
        str(row["error"])
        for row in store.connection.execute(
            "SELECT error FROM ingestion_dead_letter ORDER BY id"
        ).fetchall()
    ]
    secrets_removed = all(
        secret not in text
        for secret in ("sk-" + "test" * 4, "tok_" + "y" * 12)
        for text in after
    )

    source_connection = sqlite3.connect(backup_path)
    restored_connection = sqlite3.connect(restored_path)
    try:
        with source_connection:
            source_connection.backup(restored_connection)
        restored = [
            (
                int(row[0]),
                str(row[1]),
                str(row[2]),
                str(row[3]),
            )
            for row in restored_connection.execute(
                "SELECT id, source, entity_id, error FROM ingestion_dead_letter ORDER BY id"
            ).fetchall()
        ]
    finally:
        source_connection.close()
        restored_connection.close()

    row_count_match = len(restored) == len(before)
    byte_identical = restored == before
    store.connection.close()
    return DrillResult(
        rows_seeded=len(before),
        rows_rewritten=applied.rows_rewritten,
        backup=str(backup_path),
        restored=str(restored_path),
        row_count_match=row_count_match,
        rows_compared=len(restored),
        sample_id=before[0][0] if before else 0,
        byte_identical=byte_identical,
        secrets_removed=secrets_removed,
        report=report.to_dict(),
    )


def write_report(report: ScrubReport, path: Path) -> Path:
    """Write a deterministic JSON report; no timestamps, sorted keys."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return target


def load_report(path: Path) -> ScrubReport:
    return ScrubReport.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
